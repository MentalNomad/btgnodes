from collections import deque
from hashlib import sha256
import socket
import struct
from time import time
import unittest
from unittest.mock import patch

from btgnodes.endpoints import Endpoint
from btgnodes.probe import MAINNET_MAGIC, TESTNET_MAGIC, WireError, probe


FIXTURE = Endpoint.parse("127.0.0.1", 17838)


def frame(command, payload=b"", magic=MAINNET_MAGIC):
    checksum = sha256(sha256(payload).digest()).digest()[:4]
    return magic + command.ljust(12, b"\0") + struct.pack("<I", len(payload)) + checksum + payload


def version(protocol=70016):
    agent = b"/Bitcoin Gold:test/"
    return struct.pack("<iQq", protocol, 2**63, 0) + bytes(60) + bytes([len(agent)]) + agent + bytes(5)


class ScriptedSocket:
    def __init__(self, fragments):
        self.fragments = deque(fragments)
        self.commands = []
        self.destination = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def connect(self, destination):
        self.destination = destination

    def settimeout(self, timeout):
        pass

    def sendall(self, data):
        self.commands.append(data[4:16].rstrip(b"\0"))

    def recv(self, size):
        if not self.fragments:
            return b""
        if self.fragments[0] is TimeoutError:
            raise TimeoutError("scripted timeout")
        data = self.fragments.popleft()
        if len(data) > size:
            self.fragments.appendleft(data[size:])
        return data[:size]


class ProbeTests(unittest.TestCase):
    def probe_script(self, *packets):
        scripted = ScriptedSocket(packets)
        with patch.object(socket, "socket", return_value=scripted):
            result = probe(FIXTURE, loopback_fixtures={FIXTURE})
        self.assertEqual(scripted.destination, (FIXTURE.address, FIXTURE.port))
        return result, scripted.commands

    def test_fragmented_legacy_handshake_and_singleton_reply(self):
        handshake = frame(b"version", version(70016)) + frame(b"verack")
        address = struct.pack("<I", int(time())) + bytes(18) + b"\xff\xff\x08\x08\x08\x08" + struct.pack(">H", 18338)
        result, commands = self.probe_script(handshake[:3], handshake[3:37], handshake[37:],
                                             frame(b"addr", b"\x01" + address))
        self.assertEqual(result.protocol_version, 70016)
        self.assertEqual(result.services, 2**63)
        self.assertEqual(result.candidates, {Endpoint.parse("8.8.8.8", 18338)})
        self.assertEqual(result.address_messages, {"addr"})
        self.assertEqual(commands, [b"version", b"verack", b"getaddr"])

    def test_addrv2_unknown_transport_and_invalid_port(self):
        prefix = struct.pack("<I", int(time())) + b"\x00"
        unknown = prefix + b"\x63\x02\xaa\xbb\x20\x92"
        ipv4 = prefix + b"\x01\x04\x08\x08\x08\x08\x20\x92"
        bad_port = prefix + b"\x01\x04\x08\x08\x08\x09\x00\x00"
        result, commands = self.probe_script(
            frame(b"version", version()), frame(b"sendaddrv2"), frame(b"verack"),
            frame(b"addrv2", b"\x03" + unknown + ipv4 + bad_port),
        )
        self.assertTrue(result.peer_sent_addrv2)
        self.assertEqual(result.candidates, {Endpoint.parse("8.8.8.8", 8338)})
        self.assertEqual(result.address_messages, {"addrv2"})
        self.assertEqual(commands, [b"version", b"sendaddrv2", b"verack", b"getaddr"])

    def test_discovery_limits_candidates_to_recent_routable_addresses(self):
        now = int(time())
        def entry(octet, timestamp):
            return struct.pack("<I", timestamp) + bytes(18) + b"\xff\xff\x08\x08\x08" + bytes([octet]) + b"\x20\x92"
        current = [entry(octet, now - octet) for octet in range(1, 30)]
        stale = entry(30, now - 4 * 86400)
        future = entry(31, now + 3600)
        result, _ = self.probe_script(frame(b"version", version()), frame(b"verack"),
                                      frame(b"addr", b"\x1f" + b"".join(current) + stale + future))
        self.assertEqual(result.candidates, {Endpoint.parse(f"8.8.8.{n}", 8338) for n in range(1, 25)})

    def test_handshake_rejects_incomplete_wrong_network_and_malformed_packets(self):
        wrong_magic = bytes.fromhex("f9beb4d9")
        for packets in (
            [frame(b"version", version())],
            [frame(b"version", version(), TESTNET_MAGIC)],
            [frame(b"version", version(), wrong_magic)],
            [frame(b"version", version())[:-1] + b"\xff"],
            [frame(b"version", version() + bytes(2))],
            [frame(b"version", version()), frame(b"verack", b"\x00")],
            [MAINNET_MAGIC + b"version".ljust(12, b"\0") + struct.pack("<I", 10**9) + bytes(4)],
        ):
            with self.subTest(packets=packets), self.assertRaises(WireError):
                self.probe_script(*packets)

    def test_handshake_timeout_is_not_reachable(self):
        with self.assertRaises(TimeoutError):
            self.probe_script(frame(b"version", version()), TimeoutError)

    def test_handshake_survives_bad_discovery_but_no_candidates_escape(self):
        malformed = frame(b"addr", b"\xfd\x01\x00")
        result, _ = self.probe_script(frame(b"version", version()), frame(b"verack"), malformed)
        self.assertEqual(result.protocol_version, 70016)
        self.assertFalse(result.candidates)
        self.assertFalse(result.address_messages)
        self.assertEqual(result.discovery_outcome, "invalid_message")

    def test_blocked_destination_never_creates_socket(self):
        with patch.object(socket, "socket") as create:
            with self.assertRaises(ValueError):
                probe(Endpoint.parse("::ffff:127.0.0.1", 8338))
            create.assert_not_called()
