"""Durable, transactional read model for completed BTG mainnet observations."""
import json
import re
from datetime import datetime
import hashlib
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path


_MAX_SQLITE_INTEGER = 2**63 - 1


class Store:
    def __init__(self, path, *, read_only=False):
        self.path = Path(path).resolve().as_uri() + '?mode=ro' if read_only else str(path)
        self.read_only = read_only

    def _connect(self):
        db = sqlite3.connect(self.path, uri=self.read_only)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        return db

    def initialize(self):
        with closing(self._connect()) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS snapshots (
                    id TEXT PRIMARY KEY, started_at TEXT NOT NULL,
                    finished_at TEXT NOT NULL, status TEXT NOT NULL,
                    coverage TEXT NOT NULL, total INTEGER NOT NULL,
                    breakdowns TEXT NOT NULL, fingerprint TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS attempts (
                    id TEXT PRIMARY KEY, started_at TEXT NOT NULL,
                    finished_at TEXT NOT NULL, status TEXT NOT NULL,
                    coverage TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS state (
                    key TEXT PRIMARY KEY, value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS nodes (
                    address TEXT NOT NULL, port INTEGER NOT NULL,
                    transport TEXT NOT NULL, protocol_version INTEGER,
                    user_agent TEXT, services TEXT, height INTEGER,
                    country TEXT, asn TEXT,
                    PRIMARY KEY (transport, address, port)
                );
            """)

    def bind_profile(self, profile):
        """Bind a fresh store once; refuse cross-profile and unprofiled existing data."""
        if not isinstance(profile, str) or not (profile == 'mainnet' or re.fullmatch(r'fixture:[0-9a-f]{8}', profile)):
            raise ValueError('invalid measurement profile')
        with closing(self._connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            bound = db.execute("SELECT value FROM state WHERE key = 'profile'").fetchone()
            if bound:
                if bound[0] != profile:
                    raise ValueError('measurement profile mismatch')
                return
            if db.execute('SELECT 1 FROM snapshots LIMIT 1').fetchone() or db.execute('SELECT 1 FROM attempts LIMIT 1').fetchone():
                raise ValueError('cannot bind an existing unprofiled store')
            db.execute("INSERT INTO state VALUES ('profile', ?)", (profile,))

    @staticmethod
    def _metadata(snapshot):
        result = {key: snapshot[key] for key in
                  ('id', 'started_at', 'finished_at', 'status', 'coverage')}
        if result['status'] not in ('complete', 'partial', 'failed'):
            raise ValueError('invalid attempt status')
        if not all(isinstance(result[key], str) and result[key] for key in
                   ('id', 'started_at', 'finished_at')):
            raise ValueError('snapshot ID and timestamps must be nonempty strings')
        for key in ('started_at', 'finished_at'):
            value = result[key]
            if not re.fullmatch(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z', value):
                raise ValueError('timestamps must be UTC ISO 8601 with Z and at most six fractional digits')
            try:
                parsed = datetime.fromisoformat(value[:-1])
            except ValueError as error:
                raise ValueError('invalid UTC timestamp') from error
            result[key] = parsed.isoformat(timespec='microseconds') + 'Z'
        if result['finished_at'] < result['started_at']:
            raise ValueError('finished_at precedes started_at')
        if not isinstance(result['coverage'], dict):
            raise ValueError('coverage must be an object')
        # Validate JSON up front; reject nonstandard NaN values.
        json.dumps(result, allow_nan=False)
        return result

    @staticmethod
    def _advance_attempt(db, meta):
        old = db.execute("SELECT value FROM state WHERE key = 'last_attempt'").fetchone()
        previous = json.loads(old[0]) if old else None
        if previous is None or (meta['finished_at'], meta['id']) > (previous['finished_at'], previous['id']):
            db.execute("INSERT OR REPLACE INTO state VALUES ('last_attempt', ?)",
                       (json.dumps(meta, allow_nan=False, sort_keys=True),))

    def record_attempt(self, snapshot):
        meta = self._metadata(snapshot)
        if meta['status'] == 'complete':
            raise ValueError('complete attempts must be published')
        coverage = json.dumps(meta['coverage'], allow_nan=False, sort_keys=True)
        with closing(self._connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute('SELECT 1 FROM snapshots WHERE id = ?', (meta['id'],)).fetchone():
                raise ValueError('snapshot ID already completed')
            existing = db.execute('SELECT * FROM attempts WHERE id = ?', (meta['id'],)).fetchone()
            values = (meta['id'], meta['started_at'], meta['finished_at'], meta['status'], coverage)
            if existing and tuple(existing) != values:
                raise ValueError('attempt ID already recorded with different contents')
            if not existing:
                db.execute('INSERT INTO attempts VALUES (?, ?, ?, ?, ?)', values)
            self._advance_attempt(db, meta)

    def publish(self, snapshot, endpoints):
        meta = self._metadata(snapshot)
        if meta['status'] != 'complete':
            raise ValueError('only complete snapshots can be published')
        rows = []
        counts = {name: Counter() for name in ('transport', 'country', 'asn')}
        for node in endpoints:
            transport, address, port = node['transport'], node['address'], node['port']
            if transport not in ('ipv4', 'ipv6', 'tor', 'i2p'):
                raise ValueError('invalid transport')
            if not isinstance(address, str) or not address or not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
                raise ValueError('invalid endpoint')
            services = node.get('services')
            if services is not None and (not isinstance(services, int) or isinstance(services, bool) or not 0 <= services < 2**64):
                raise ValueError('invalid services')
            country = node.get('country') or None
            asn = node.get('asn')
            asn = str(asn) if asn is not None and asn != '' else None
            rows.append((address, port, transport, node.get('protocol_version'),
                         node.get('user_agent'), str(services) if services is not None else None,
                         node.get('height'), country, asn))
            counts['transport'][transport] += 1
            counts['country'][country] += 1
            counts['asn'][asn] += 1
        breakdowns = {key: [{'key': k, 'count': v} for k, v in sorted(value.items(), key=lambda pair: (pair[0] is None, str(pair[0])))] for key, value in counts.items()}
        coverage = json.dumps(meta['coverage'], allow_nan=False, sort_keys=True)
        aggregate = json.dumps(breakdowns, sort_keys=True)
        fingerprint = hashlib.sha256(json.dumps(sorted(rows, key=lambda r: (r[2], r[0], r[1])), allow_nan=False, ensure_ascii=True).encode()).hexdigest()
        with closing(self._connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            # A retry must describe the identical completed run, including endpoint data.
            previous = db.execute('SELECT * FROM snapshots WHERE id = ?', (meta['id'],)).fetchone()
            if previous:
                prior = dict(previous)
                if (prior['started_at'], prior['finished_at'], prior['status'], prior['coverage'], prior['total'], prior['breakdowns'], prior['fingerprint']) != (meta['started_at'], meta['finished_at'], meta['status'], coverage, len(rows), aggregate, fingerprint):
                    raise ValueError('snapshot ID already published with different contents')
                # Existing historical IDs are immutable; do not roll current state back.
                return
            if db.execute('SELECT 1 FROM attempts WHERE id = ?', (meta['id'],)).fetchone():
                raise ValueError('attempt ID already recorded')
            db.execute('INSERT INTO snapshots VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                       (meta['id'], meta['started_at'], meta['finished_at'], meta['status'], coverage, len(rows), aggregate, fingerprint))
            current = db.execute("SELECT s.finished_at, s.id FROM snapshots s JOIN state t ON s.id = t.value WHERE t.key = 'current'").fetchone()
            if current is None or (meta['finished_at'], meta['id']) > (current['finished_at'], current['id']):
                db.execute('DELETE FROM nodes')
                db.executemany('INSERT INTO nodes VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)', rows)
                db.execute("INSERT OR REPLACE INTO state VALUES ('current', ?)", (meta['id'],))
            else:
                # Validate uniqueness even when the endpoint view is not replaced.
                if len({(r[2], r[0], r[1]) for r in rows}) != len(rows):
                    raise ValueError('duplicate endpoint')
            self._advance_attempt(db, meta)

    @staticmethod
    def _snapshot(row):
        if row is None:
            return None
        result = dict(row)
        result.pop('fingerprint', None)
        result['coverage'] = json.loads(result['coverage'])
        result['breakdowns'] = json.loads(result['breakdowns']) if result['breakdowns'] is not None else None
        return result

    def latest(self):
        with closing(self._connect()) as db:
            # Begin a read transaction so metadata and attempt state are coherent.
            db.execute('BEGIN')
            current = db.execute("SELECT value FROM state WHERE key = 'current'").fetchone()
            snapshot = self._snapshot(db.execute('SELECT * FROM snapshots WHERE id = ?', (current[0],)).fetchone()) if current else None
            attempt = db.execute("SELECT value FROM state WHERE key = 'last_attempt'").fetchone()
            return {'snapshot': snapshot, 'last_attempt': json.loads(attempt[0]) if attempt else None,
                    'total': snapshot['total'] if snapshot else 0,
                    'breakdowns': snapshot['breakdowns'] if snapshot else {}}

    def current_nodes(self, search=None, transport=None, country=None, asn=None, limit=50, offset=0):
        if not isinstance(limit, int) or not isinstance(offset, int) or not 1 <= limit <= 1000 or not 0 <= offset <= _MAX_SQLITE_INTEGER:
            raise ValueError('invalid pagination')
        clauses, args = [], []
        if search:
            clauses.append("(instr(lower(address), lower(?)) > 0 OR instr(lower(coalesce(user_agent, '')), lower(?)) > 0)")
            args.extend((search, search))
        for key, value in (('transport', transport), ('country', country), ('asn', asn)):
            if value is not None:
                clauses.append(f"coalesce({key}, 'Unknown') = ?")
                args.append(str(value))
        where = ' WHERE ' + ' AND '.join(clauses) if clauses else ''
        with closing(self._connect()) as db:
            db.execute('BEGIN')
            current = db.execute("SELECT value FROM state WHERE key = 'current'").fetchone()
            total = db.execute('SELECT count(*) FROM nodes' + where, args).fetchone()[0]
            rows = db.execute('SELECT * FROM nodes' + where + ' ORDER BY transport, address, port LIMIT ? OFFSET ?', (*args, limit, offset)).fetchall()
            items = [dict(row) for row in rows]
            for item in items:
                if item['services'] is not None:
                    item['services'] = int(item['services'])
            return {'snapshot_id': current[0] if current else None, 'total': total, 'items': items}

    def history(self, limit=100, offset=0):
        if not isinstance(limit, int) or not isinstance(offset, int) or not 1 <= limit <= 1000 or not 0 <= offset <= _MAX_SQLITE_INTEGER:
            raise ValueError('invalid pagination')
        with closing(self._connect()) as db:
            return [self._snapshot(row) for row in db.execute(
                '''SELECT id, started_at, finished_at, status, coverage, total, breakdowns FROM snapshots UNION ALL SELECT id, started_at, finished_at, status, coverage, NULL, NULL FROM attempts ORDER BY finished_at DESC, id DESC LIMIT ? OFFSET ?''', (limit, offset))]
