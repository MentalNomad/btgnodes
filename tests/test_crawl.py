from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
import socket
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from btgnodes.crawl import main, observe
from btgnodes.endpoints import Endpoint
from btgnodes.probe import ProbeResult
from btgnodes.store import Store


def peer(*candidates):
    return ProbeResult(70016, "/Bitcoin Gold:test/", 1, 0, False,
                       frozenset(candidates), frozenset({"addr"}), "received")


class CrawlTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.store = Store(Path(temporary.name) / "snapshots.sqlite")
        self.store.initialize()

    def test_recursion_probes_each_allowed_endpoint_once(self):
        first = Endpoint.parse("8.8.8.8", 8338)
        second = Endpoint.parse("2606:4700::1111", 18411)
        mapped_first = Endpoint.parse("::ffff:8.8.8.8", 8338)
        private = Endpoint.parse("192.168.1.1", 8338)
        with patch("btgnodes.crawl.probe", side_effect=[peer(second, mapped_first, private), peer()]) as probe:
            result = observe(self.store, (), [first], workers=1, enrich=lambda ip: (None, 12345))
        self.assertEqual(result["status"], "complete")
        self.assertEqual(result["coverage"]["verified"], {"ipv4": 1, "ipv6": 1})
        self.assertEqual([call.args[0] for call in probe.call_args_list], [first, second])
        latest = self.store.latest()
        self.assertEqual(latest["total"], 2)
        self.assertEqual(latest["breakdowns"]["country"], [{"key": None, "count": 2}])

    def test_budget_and_failure_preserve_latest_complete_snapshot(self):
        seed = Endpoint.parse("8.8.8.8", 8338)
        second = Endpoint.parse("9.9.9.9", 8338)
        with patch("btgnodes.crawl.probe", side_effect=[peer(), peer(second), TimeoutError()]):
            complete = observe(self.store, (), [seed], workers=1)
            partial = observe(self.store, (), [seed], workers=1, budget=1)
            failed = observe(self.store, (), [seed], workers=1)
        self.assertEqual(partial["status"], "partial")
        self.assertTrue(partial["coverage"]["budget_limited"])
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["coverage"]["failures"], {"timeout": 1})
        latest = self.store.latest()
        self.assertEqual(latest["snapshot"]["id"], complete["id"])
        self.assertEqual(latest["last_attempt"]["id"], failed["id"])

    def test_fixture_never_probes_discovered_public_addresses(self):
        fixture = Endpoint.parse("127.0.0.1", 28338)
        public = Endpoint.parse("8.8.8.8", 8338)
        with patch("btgnodes.crawl.probe", return_value=peer(public)) as probe:
            result = observe(self.store, (), [fixture], workers=1, fixtures={fixture},
                             magic=bytes.fromhex("fabfb5da"))
            self.assertEqual(result["status"], "complete")
            self.assertEqual(result["coverage"]["network"], "fixture")
            self.assertEqual(probe.call_count, 1)
            with self.assertRaises(ValueError):
                observe(self.store, (), [public], workers=1)
            self.assertEqual(probe.call_count, 1)

    def test_seed_failures_create_partial_window_even_after_a_successful_probe(self):
        target = Endpoint.parse("8.8.8.8", 8338)
        with patch("btgnodes.crawl._seed_endpoints", side_effect=[TimeoutError(), socket.gaierror(), [target]]):
            with patch("btgnodes.crawl.probe", return_value=peer()):
                result = observe(self.store, ("slow", "broken", "healthy"), [], workers=1)
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["coverage"]["failures"], {"seed_resolution_timeout": 1, "seed_resolution_error": 1})
        self.assertEqual(result["coverage"]["discovery_outcomes"], {"received": 1})
        self.assertIsNone(self.store.latest()["snapshot"])

    def test_definitive_connection_refusal_can_produce_an_empty_snapshot(self):
        target = Endpoint.parse("8.8.8.8", 8338)
        with patch("btgnodes.crawl.probe", side_effect=ConnectionRefusedError()):
            result = observe(self.store, (), [target], workers=1)
        self.assertEqual(result["status"], "complete")
        self.assertEqual(self.store.latest()["total"], 0)
        self.assertEqual(self.store.latest()["snapshot"]["id"], result["id"])

    def test_per_ip_port_sampling_does_not_exhaust_the_global_budget(self):
        endpoints = [Endpoint.parse("8.8.8.8", port) for port in range(8338, 8343)]
        with patch("btgnodes.crawl.probe", return_value=peer()) as probe:
            result = observe(self.store, (), endpoints, workers=1, budget=10)
        self.assertEqual(probe.call_count, 4)
        self.assertEqual(result["coverage"]["port_limit_skipped"], 1)
        self.assertEqual(result["status"], "complete")

    def test_cli_does_not_start_another_window_after_its_deadline(self):
        with (
            patch("btgnodes.crawl.observe", return_value={"status": "complete"}) as observe_window,
            patch("btgnodes.crawl.monotonic", side_effect=(0, 0, 1, 3)),
            patch("btgnodes.crawl.sleep") as sleep,
            redirect_stdout(StringIO()),
        ):
            result = main([self.store.path, "--endpoint", "8.8.8.8:8338",
                           "--duration-hours", "0.0005", "--interval", "600"])
        self.assertEqual(result, 0)
        self.assertEqual(observe_window.call_count, 1)
        self.assertAlmostEqual(sleep.call_args.args[0], 0.8)
