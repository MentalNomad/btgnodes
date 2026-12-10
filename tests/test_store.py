import sqlite3
from concurrent.futures import ThreadPoolExecutor
import tempfile
import unittest
from pathlib import Path

from btgnodes.store import Store


def snapshot(ident, status='complete'):
    return {'id': ident, 'started_at': ident + 'T00:00:00Z',
            'finished_at': ident + 'T01:00:00Z', 'status': status,
            'coverage': {'transports': ['ipv4'], 'vantage': 'test'}}


def node(address='1.1.1.1', **changes):
    return dict({'address': address, 'port': 8338, 'transport': 'ipv4',
                 'protocol_version': 70016, 'user_agent': '/test/',
                 'services': 2**64 - 1, 'height': 0, 'country': None, 'asn': None}, **changes)


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'nodes.sqlite'
        self.store = Store(self.path)
        self.store.initialize()

    def test_publish_retry_restart_and_replacement(self):
        first, second = snapshot('2026-01-01'), snapshot('2026-01-02')
        self.store.publish(first, [node()])
        self.store.publish(first, [node()])
        self.assertEqual(len(self.store.history()), 1)
        with self.assertRaises(ValueError):
            self.store.publish(first, [node(user_agent='different')])
        self.store.publish(second, [node('8.8.8.8', country='US', asn=42)])
        self.store.publish(first, [node()])
        reopened = Store(self.path)
        self.assertEqual(reopened.latest()['snapshot']['id'], second['id'])
        self.assertEqual(reopened.current_nodes()['items'][0]['address'], '8.8.8.8')
        self.assertEqual(reopened.current_nodes()['items'][0]['services'], 2**64 - 1)
        self.assertEqual(len(reopened.history()), 2)

    def test_transaction_rolls_back_duplicate_endpoint(self):
        self.store.publish(snapshot('2026-01-01'), [node()])
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.publish(snapshot('2026-01-02'), [node(), node()])
        self.assertEqual(self.store.latest()['snapshot']['id'], '2026-01-01')
        self.assertEqual(self.store.current_nodes()['total'], 1)
        self.assertEqual(len(self.store.history()), 1)

    def test_failure_gap_empty_and_unknown(self):
        self.store.publish(snapshot('2026-01-01'), [node(), node('8.8.8.8', country='US', asn=42)])
        latest = self.store.latest()
        self.assertEqual(latest['breakdowns']['country'], [{'key': 'US', 'count': 1}, {'key': None, 'count': 1}])
        self.assertEqual(self.store.current_nodes(country='Unknown')['total'], 1)
        self.assertEqual(self.store.current_nodes(asn='42')['total'], 1)
        self.assertEqual(self.store.current_nodes(search='TEST', limit=1, offset=1)['total'], 2)
        self.store.record_attempt(snapshot('2026-01-02', 'partial'))
        self.store.record_attempt(snapshot('2026-01-03', 'failed'))
        self.assertEqual(self.store.latest()['total'], 2)
        self.assertEqual(self.store.latest()['last_attempt']['status'], 'failed')
        self.assertEqual([h['status'] for h in self.store.history()], ['failed', 'partial', 'complete'])
        self.assertIsNone(self.store.history()[0]['total'])
        self.store.publish(snapshot('2026-01-04'), [])
        self.assertEqual(self.store.latest()['total'], 0)
        self.assertEqual(self.store.current_nodes()['items'], [])
        self.assertEqual(self.store.latest()['snapshot']['status'], 'complete')

    def test_ordering_and_attempt_retry(self):
        self.store.publish(snapshot('2026-01-03'), [node('8.8.8.8')])
        self.store.record_attempt(snapshot('2026-01-04', 'failed'))
        self.store.publish(snapshot('2026-01-01'), [node()])
        self.store.record_attempt(snapshot('2026-01-02', 'partial'))
        self.store.record_attempt(snapshot('2026-01-02', 'partial'))
        self.assertEqual(self.store.latest()['snapshot']['id'], '2026-01-03')
        self.assertEqual(self.store.latest()['last_attempt']['id'], '2026-01-04')
        self.assertEqual(self.store.current_nodes()['items'][0]['address'], '8.8.8.8')
        self.assertEqual([h['id'] for h in self.store.history()], ['2026-01-04', '2026-01-03', '2026-01-02', '2026-01-01'])
        with self.assertRaises(ValueError):
            self.store.record_attempt(snapshot('2026-01-02', 'failed'))
        with self.assertRaises(ValueError):
            self.store.publish(snapshot('2026-01-02'), [])

    def test_timestamp_validation_and_fraction_order(self):
        one = snapshot('2026-01-01')
        two = dict(one, id='two', finished_at='2026-01-01T01:00:00.000001Z')
        self.store.publish(two, [node('8.8.8.8')])
        self.store.publish(one, [node()])
        self.assertEqual(self.store.latest()['snapshot']['id'], 'two')
        for value in ('2026-01-01T01:00:00+00:00', '2026-01-01T01:00:00.0000001Z', '2026-02-30T00:00:00Z', '2025-01-01T00:00:00Z'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.store.publish(dict(one, id=value, finished_at=value), [])

    def test_concurrent_retry_is_serialized(self):
        def publish(_):
            Store(self.path).publish(snapshot('2026-01-01'), [node()])
        with ThreadPoolExecutor(max_workers=4) as executor:
            list(executor.map(publish, range(8)))
        self.assertEqual(len(self.store.history()), 1)
        self.assertEqual(self.store.current_nodes()['total'], 1)

    def test_profile_binding(self):
        self.store.bind_profile('fixture:e2486e45')
        self.store.bind_profile('fixture:e2486e45')
        with self.assertRaises(ValueError):
            self.store.bind_profile('mainnet')
        other = Store(Path(self.temp.name) / 'old.sqlite')
        other.initialize()
        other.publish(snapshot('2026-01-01'), [])
        with self.assertRaises(ValueError):
            other.bind_profile('mainnet')


if __name__ == '__main__':
    unittest.main()
