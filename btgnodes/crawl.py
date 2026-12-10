"""Run bounded BTGnodes observation windows and publish their results."""

import argparse
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import datetime, timezone
from ipaddress import ip_address
import json
import socket
from time import monotonic, sleep

from gevent import Timeout, get_hub

from .endpoints import Endpoint, can_probe, resolve_seed
from .probe import MAINNET_MAGIC, MAX_ADDRESS_AGE_SECONDS, MAX_CANDIDATES_PER_PEER, WireError, probe
from .store import Store


_PORTS_PER_IP = 4
_MAX_SEEDS = 16
_SEED_TIMEOUT = 8


def _utc():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _sort_key(endpoint):
    return endpoint.ip.version, int(endpoint.ip), endpoint.port


def _verify(endpoint, magic, fixtures, discovery_timeout):
    try:
        return probe(endpoint, magic=magic, loopback_fixtures=fixtures,
                     discovery_timeout=discovery_timeout), None
    except TimeoutError:
        return None, "timeout"
    except ConnectionRefusedError:
        return None, "refused"
    except WireError:
        return None, "invalid_or_incomplete_handshake"
    except OSError:
        return None, "transport_error"


def _seed_endpoints(name):
    # A system resolver call can block. A bounded gevent pool caps outstanding
    # calls and the deadline also covers a wait for a free pool slot.
    with Timeout(_SEED_TIMEOUT, TimeoutError("seed resolution timed out")):
        return get_hub().threadpool.spawn(resolve_seed, name, 8338).get()


def observe(store, seeds, bootstrap, *, workers=12, budget=256, ipv6=True,
            discovery_timeout=6, fixtures=frozenset(), magic=MAINNET_MAGIC, enrich=None,
            interval=600):
    """Observe one window. Budget limits unique attempts and queued candidates."""
    store.bind_profile(f"fixture:{magic.hex()}" if fixtures else "mainnet")
    started_at = _utc()
    attempt_time = monotonic()
    queue = deque()
    seen = set()
    ports = Counter()
    reached = []
    errors = Counter()
    discovery = Counter()
    capped = False
    port_limit_skipped = 0
    formats = set()
    negotiated = 0
    enabled = ["ipv4", "ipv6"] if ipv6 else ["ipv4"]
    permitted = fixtures.__contains__ if fixtures else can_probe

    def add_candidates(endpoints):
        nonlocal capped, port_limit_skipped
        for endpoint in sorted(endpoints, key=_sort_key):
            if endpoint in seen or endpoint.transport not in enabled or not permitted(endpoint):
                continue
            if ports[endpoint.ip] >= _PORTS_PER_IP:
                port_limit_skipped += 1
                continue
            if len(seen) >= budget:
                capped = True
                continue
            seen.add(endpoint)
            ports[endpoint.ip] += 1
            queue.append(endpoint)

    add_candidates(bootstrap)
    for name in seeds:
        try:
            eligible = [ep for ep in _seed_endpoints(name) if ep.transport in enabled]
            if eligible:
                add_candidates(eligible)
            else:
                errors["seed_no_eligible_endpoints"] += 1
        except TimeoutError:
            errors["seed_resolution_timeout"] += 1
        except socket.gaierror:
            errors["seed_resolution_error"] += 1

    transport_attempts = Counter()
    transport_reached = Counter()
    with ThreadPoolExecutor(max_workers=workers) as pool:
        while queue:
            batch = [queue.popleft() for _ in range(min(workers, len(queue)))]
            pending = [(endpoint, pool.submit(_verify, endpoint, magic, fixtures, discovery_timeout))
                       for endpoint in batch]
            for endpoint, future in pending:
                transport_attempts[endpoint.transport] += 1
                peer, error = future.result()
                if error:
                    errors[error] += 1
                    continue
                transport_reached[endpoint.transport] += 1
                discovery[peer.discovery_outcome] += 1
                formats.update(peer.address_messages)
                negotiated += peer.peer_sent_addrv2
                country, asn = enrich(endpoint.address) if enrich else (None, None)
                reached.append({"address": endpoint.address, "port": endpoint.port,
                                "transport": endpoint.transport, "protocol_version": peer.protocol_version,
                                "user_agent": peer.user_agent, "services": peer.services, "height": peer.height,
                                "country": country, "asn": asn})
                add_candidates(peer.candidates)

    coverage = {"network": "fixture" if fixtures else "mainnet", "enabled_transports": enabled,
                "unmeasured_transports": [name for name in ("ipv4", "ipv6", "tor", "i2p") if name not in enabled],
                "attempted": dict(transport_attempts), "verified": dict(transport_reached),
                "failures": dict(errors), "address_messages": sorted(formats), "discovery_outcomes": dict(discovery),
                "addrv2_negotiated": negotiated, "budget_limited": capped,
                "port_limit_skipped": port_limit_skipped, "max_address_age_seconds": MAX_ADDRESS_AGE_SECONDS,
                "max_candidates_per_peer": MAX_CANDIDATES_PER_PEER,
                "expected_interval_seconds": interval,
                "elapsed_seconds": round(monotonic() - attempt_time, 2)}
    missing_seed = any(reason.startswith("seed_") for reason in errors)
    status = "partial" if capped or missing_seed else "complete"
    definitive_empty = bool(seen) and errors["refused"] == sum(transport_attempts.values())
    if not reached and not definitive_empty:
        status = "failed"
        coverage["reason"] = "no BTG handshakes" if seen else "no eligible bootstrap endpoints"
    snapshot = {"id": started_at, "started_at": started_at, "finished_at": _utc(),
                "status": status, "coverage": coverage}
    if status == "complete":
        store.publish(snapshot, reached)
    else:
        store.record_attempt(snapshot)
    return snapshot


def _endpoint(value):
    address, sep, port = value.rpartition(":")
    if address.startswith("[") and address.endswith("]"):
        address = address[1:-1]
    if not sep:
        raise argparse.ArgumentTypeError("use IP:port or [IPv6]:port")
    try:
        return Endpoint(ip_address(address), int(port))
    except ValueError as error:
        raise argparse.ArgumentTypeError(str(error)) from error


def _database(stack, path, kind):
    if not path:
        return None
    import maxminddb

    reader = stack.enter_context(maxminddb.open_database(path))
    database_type = reader.metadata().database_type
    if not (database_type.endswith(f"-{kind}") or database_type.startswith(f"{kind} (compat=")):
        raise ValueError(f"expected a {kind} MMDB")
    return reader


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", help="SQLite snapshot path")
    parser.add_argument("--seed", action="append", default=[], help="vetted BTG DNS seed hostname")
    parser.add_argument("--endpoint", action="append", type=_endpoint, default=[], help="known BTG endpoint")
    parser.add_argument("--fixture", action="append", type=_endpoint, default=[], help="owned loopback endpoint")
    parser.add_argument("--fixture-magic", default="fabfb5da", help="four wire magic bytes in hex")
    parser.add_argument("--country-db", help="local MaxMind country MMDB")
    parser.add_argument("--asn-db", help="local MaxMind ASN MMDB")
    parser.add_argument("--ipv4-only", action="store_true")
    parser.add_argument("--workers", type=int, default=12)
    parser.add_argument("--budget", type=int, default=256)
    parser.add_argument("--discovery-timeout", type=int, default=6)
    parser.add_argument("--interval", type=int, default=600, help="seconds between observation windows")
    parser.add_argument("--duration-hours", type=float, default=0, help="bounded run length, or zero for one window")
    args = parser.parse_args(argv)
    fixtures = frozenset(args.fixture)
    if fixtures:
        if args.seed or args.endpoint or any(not endpoint.ip.is_loopback for endpoint in fixtures):
            parser.error("fixture mode accepts only explicitly listed loopback endpoints")
    elif not (args.seed or args.endpoint):
        parser.error("provide a vetted BTG seed or endpoint")
    if any(not can_probe(endpoint) for endpoint in args.endpoint):
        parser.error("explicit production endpoints must pass the direct-IP policy")
    if len(args.seed) > _MAX_SEEDS or not 1 <= args.workers <= 24 or not 1 <= args.budget <= 4096:
        parser.error("limits are 16 DNS seeds, 24 workers and 4,096 candidate endpoints")
    if not 1 <= args.discovery_timeout <= 30 or not 1 <= args.interval <= 86400 or not 0 <= args.duration_hours <= 168:
        parser.error("invalid discovery timeout, interval or duration")
    if fixtures:
        try:
            magic = bytes.fromhex(args.fixture_magic)
        except ValueError:
            parser.error("invalid fixture magic")
        if len(magic) != 4:
            parser.error("fixture magic must be four bytes")
    else:
        magic = MAINNET_MAGIC

    store = Store(args.database)
    store.initialize()
    with ExitStack() as stack:
        country_db = _database(stack, args.country_db, "Country")
        asn_db = _database(stack, args.asn_db, "ASN")

        def lookup(address):
            country = ((country_db.get(address) or {}).get("country") or {}) if country_db else {}
            asn = (asn_db.get(address) or {}) if asn_db else {}
            code = country.get("iso_code")
            return (code if code not in ("ZZ", "XX", "--") else None,
                    asn.get("autonomous_system_number") or None)

        end = monotonic() + args.duration_hours * 3600
        while True:
            window_start = monotonic()
            result = observe(store, args.seed, fixtures or args.endpoint, workers=args.workers,
                             budget=args.budget, ipv6=not args.ipv4_only, fixtures=fixtures, magic=magic,
                             discovery_timeout=args.discovery_timeout, enrich=lookup, interval=args.interval)
            print(json.dumps(result, sort_keys=True), flush=True)
            if not args.duration_hours:
                return 0 if result["status"] == "complete" else 1
            sleep(max(0, min(end, window_start + args.interval) - monotonic()))
            if monotonic() >= end:
                return 0 if result["status"] == "complete" else 1


if __name__ == "__main__":
    raise SystemExit(main())
