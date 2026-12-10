import socket
import unittest
from unittest.mock import patch

from btgnodes.endpoints import Endpoint, can_probe, resolve_seed


class EndpointPolicyTests(unittest.TestCase):
    def test_mapped_addresses_share_the_ipv4_key(self):
        direct = Endpoint.parse("8.8.8.8", 18338)
        mapped = Endpoint.parse("::ffff:8.8.8.8", 18338)
        self.assertEqual(direct, mapped)
        self.assertEqual(mapped.transport, "ipv4")
        self.assertTrue(can_probe(mapped))
        self.assertNotEqual(direct, Endpoint.parse("8.8.8.8", 8338))

    def test_special_use_and_transition_destinations_are_blocked(self):
        for address in (
            "0.0.0.0", "10.0.0.1", "100.64.0.1", "127.0.0.1", "169.254.169.254",
            "192.0.0.9", "192.0.2.1", "192.88.99.1", "192.168.1.1", "198.18.0.1",
            "224.0.0.1", "255.255.255.255", "::", "::1", "::ffff:169.254.169.254",
            "64:ff9b::a9fe:a9fe", "2001::1", "2001:db8::1", "2002:a9fe:a9fe::1",
            "3fff::1", "fc00::1", "fe80::1", "ff02::1",
        ):
            with self.subTest(address=address):
                self.assertFalse(can_probe(Endpoint.parse(address, 8338)))
        self.assertTrue(can_probe(Endpoint.parse("2606:4700::1111", 8338)))

    def test_fixture_exception_requires_an_exact_loopback_endpoint(self):
        fixture = Endpoint.parse("::1", 18901)
        private = Endpoint.parse("10.0.0.1", 18901)
        exceptions = {fixture, private}
        self.assertTrue(can_probe(fixture, loopback_fixtures=exceptions))
        self.assertFalse(can_probe(Endpoint.parse("::1", 18902), loopback_fixtures=exceptions))
        self.assertFalse(can_probe(private, loopback_fixtures=exceptions))

    def test_invalid_ports_and_ipv6_scopes_are_rejected(self):
        for port in (0, -1, 65536, "8338", True):
            with self.subTest(port=port), self.assertRaises(ValueError):
                Endpoint.parse("8.8.8.8", port)
        with self.assertRaises(ValueError):
            Endpoint.parse("fe80::1%5", 8338)

    def test_seed_resolution_filters_and_deduplicates_numeric_addresses(self):
        with patch("socket.getaddrinfo", return_value=[
            (socket.AF_INET, 1, 6, "", ("8.8.8.8", 8338)),
            (socket.AF_INET, 1, 6, "", ("127.0.0.1", 8338)),
            (socket.AF_INET6, 1, 6, "", ("::ffff:8.8.8.8", 8338, 0, 0)),
            (socket.AF_INET6, 1, 6, "", ("2606:4700::1111", 8338, 0, 0)),
            (socket.AF_INET6, 1, 6, "", ("2606:4700::2222", 8338, 0, 5)),
        ]):
            self.assertEqual(resolve_seed("seed.example", 8338), (
                Endpoint.parse("8.8.8.8", 8338), Endpoint.parse("2606:4700::1111", 8338),
            ))
