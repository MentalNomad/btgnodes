"""BTG discovery and reachability using the pinned Bitnodes wire codec."""

from dataclasses import dataclass
from io import BytesIO
from ipaddress import ip_address
import socket
import struct
from time import monotonic, time

from upstream.bitnodes import protocol

from .endpoints import Endpoint, can_probe


MAINNET_MAGIC = bytes.fromhex("e1476d44")
TESTNET_MAGIC = bytes.fromhex("e2486e45")
MAX_ADDRESS_AGE_SECONDS = 3 * 24 * 3600
MAX_CANDIDATES_PER_PEER = 24
_ADDRESS_COMMANDS = (b"addr", b"addrv2")
_FRAME_LIMIT = 64
# CompactSize count plus 1,000 maximum-width BIP155 records.
_PAYLOAD_LIMIT = 3 + 1000 * (4 + 9 + 1 + 3 + 512 + 2)


class WireError(ValueError):
    """A peer sent an invalid or unexpected BTG P2P message."""


class _Serializer(protocol.Serializer):
    def deserialize_int(self, data):
        first = data.read(1)
        if not first:
            raise WireError("missing CompactSize")
        marker = first[0]
        if marker < 253:
            return marker
        width, minimum = {253: (2, 253), 254: (4, 65536), 255: (8, 4294967296)}[marker]
        encoded = data.read(width)
        value = int.from_bytes(encoded, "little")
        if len(encoded) != width or value < minimum:
            raise WireError("invalid CompactSize")
        return value

    def deserialize_string(self, data):
        # Version payloads contain the user agent followed by height and optional relay.
        length = self.deserialize_int(data)
        if length > 256 or len(data.getbuffer()) - data.tell() - length not in (4, 5):
            raise WireError("invalid version user agent length")
        return length, data.read(length)

    def deserialize_network_address(self, data, has_timestamp=False, version=None):
        if not has_timestamp:
            return super().deserialize_network_address(data, has_timestamp, version)
        timestamp = protocol.unpack("<I", data.read(4))
        if version == 2:
            self.deserialize_int(data)  # Advertised services are not verification evidence.
            network = protocol.unpack("<B", data.read(1))
            length = self.deserialize_int(data)
            expected = protocol.NETWORK_LENGTHS.get(network)
            if length > 512 or (expected is not None and length != expected):
                raise WireError("invalid addrv2 record length")
        else:
            data.read(8)  # Advertised services.
            network, length = protocol.NETWORK_IPV6, 16
        raw_address = data.read(length)
        port = protocol.unpack(">H", data.read(2))
        address = None
        if network in (protocol.NETWORK_IPV4, protocol.NETWORK_IPV6):
            address = ip_address(raw_address)
        return {"address": address, "port": port, "timestamp": timestamp}


@dataclass(frozen=True)
class ProbeResult:
    protocol_version: int
    user_agent: str
    services: int
    height: int
    peer_sent_addrv2: bool
    candidates: frozenset[Endpoint]
    address_messages: frozenset[str]
    discovery_outcome: str


def _remaining(deadline):
    seconds = deadline - monotonic()
    if seconds <= 0:
        raise TimeoutError("BTG message deadline reached")
    return seconds


def _read_exact(sock, size, deadline):
    data = bytearray()
    while len(data) < size:
        sock.settimeout(_remaining(deadline))
        part = sock.recv(size - len(data))
        if not part:
            raise EOFError("peer closed connection")
        data.extend(part)
    return bytes(data)


def _send(sock, codec, command, deadline, **fields):
    sock.settimeout(_remaining(deadline))
    sock.sendall(codec.serialize_msg(command=command, **fields))


def _frame(sock, codec, deadline):
    raw_header = _read_exact(sock, protocol.HEADER_LEN, deadline)
    header = codec.deserialize_header(raw_header)
    command = header["command"]
    length = header["length"]
    if not command or not command.isalnum() or raw_header[4:16] != command.ljust(12, b"\0"):
        raise WireError("invalid message command")
    if length > _PAYLOAD_LIMIT:
        raise WireError("oversized BTG message")
    payload = _read_exact(sock, length, deadline)
    if protocol.sha256(protocol.sha256(payload))[:4] != header["checksum"]:
        raise WireError("invalid message checksum")
    return command, payload


def _handshake(sock, codec, endpoint, deadline):
    _send(sock, codec, b"version", deadline,
          to_addr=(endpoint.address, endpoint.port), from_addr=("0.0.0.0", 0))
    version = None
    peer_sent_addrv2 = False
    for _ in range(_FRAME_LIMIT):
        command, payload = _frame(sock, codec, deadline)
        if command == b"version":
            if version is not None:
                raise WireError("duplicate version")
            version = codec.deserialize_version_payload(payload)
        elif command == b"sendaddrv2":
            if payload or version is None or version["version"] < 70016 or peer_sent_addrv2:
                raise WireError("invalid sendaddrv2")
            peer_sent_addrv2 = True
        elif command == b"verack":
            if payload or version is None:
                raise WireError("invalid verack")
            # BTG Core 0.17.3 reports 70016 but does not implement BIP155.
            if peer_sent_addrv2:
                _send(sock, codec, b"sendaddrv2", deadline)
            _send(sock, codec, b"verack", deadline)
            return version, peer_sent_addrv2
    raise WireError("BTG handshake message limit reached")


def _discover(sock, codec, deadline, sent_addrv2, loopback_fixtures):
    candidates, messages = {}, set()
    observed_at = int(time())
    outcome = "message_limit"
    try:
        _send(sock, codec, b"getaddr", deadline)
        for _ in range(_FRAME_LIMIT):
            command, payload = _frame(sock, codec, deadline)
            if command == b"ping" and len(payload) == 8:
                _send(sock, codec, b"pong", deadline, nonce=struct.unpack("<Q", payload)[0])
            if command not in _ADDRESS_COMMANDS or (command == b"addrv2" and not sent_addrv2):
                continue
            addresses = BytesIO(payload)
            count = codec.deserialize_int(addresses)
            if count > 1000:
                raise WireError("address count exceeds protocol limit")
            if command == b"addr" and len(payload) - addresses.tell() != count * 30:
                raise WireError("invalid legacy addr size")
            parsed = [codec.deserialize_network_address(
                addresses, has_timestamp=True, version=2 if command == b"addrv2" else None,
            ) for _ in range(count)]
            if addresses.read(1):
                raise WireError("trailing data in address message")
            messages.add(command.decode("ascii"))
            for entry in parsed:
                age = observed_at - entry["timestamp"]
                if entry["address"] is None or not entry["port"] or not -600 <= age <= MAX_ADDRESS_AGE_SECONDS:
                    continue
                endpoint = Endpoint(entry["address"], entry["port"])
                if can_probe(endpoint, loopback_fixtures=loopback_fixtures):
                    candidates[endpoint] = max(entry["timestamp"], candidates.get(endpoint, 0))
            if count > 1:
                outcome = "received"
                break
    except TimeoutError:
        outcome = "received" if messages else "no_reply"
    except EOFError:
        outcome = "received" if messages else "peer_closed"
    except (WireError, protocol.ProtocolError):
        outcome = "invalid_message"
    except OSError:
        outcome = "transport_error"
    newest = sorted(candidates, key=lambda ep: (-candidates[ep], ep.ip.version, int(ep.ip), ep.port))
    # A completed handshake remains evidence even if peer discovery fails.
    return frozenset(newest[:MAX_CANDIDATES_PER_PEER]), frozenset(messages), outcome


def probe(endpoint, *, magic=MAINNET_MAGIC, loopback_fixtures=frozenset(),
          connect_timeout=4.0, handshake_timeout=5.0, discovery_timeout=2.0):
    """Dial a permitted numeric endpoint and require a full BTG handshake."""
    if not can_probe(endpoint, loopback_fixtures=loopback_fixtures):
        raise ValueError("destination is outside crawler policy")
    codec = _Serializer(magic_number=magic, protocol_version=70016, user_agent="/BTGnodes:0.1/",
                        from_services=0, to_services=0, height=0, relay=False)
    family = socket.AF_INET if endpoint.transport == "ipv4" else socket.AF_INET6
    with socket.socket(family, socket.SOCK_STREAM) as sock:
        sock.settimeout(connect_timeout)
        sock.connect((endpoint.address, endpoint.port))
        try:
            version, peer_sent_addrv2 = _handshake(
                sock, codec, endpoint, monotonic() + handshake_timeout,
            )
        except (EOFError, UnicodeError, protocol.ProtocolError) as error:
            raise WireError(str(error)) from error
        candidates, messages, outcome = _discover(sock, codec, monotonic() + discovery_timeout,
                                                  peer_sent_addrv2, loopback_fixtures)
    return ProbeResult(version["version"], version["user_agent"], version["services"],
                       version["height"], peer_sent_addrv2, candidates, messages, outcome)
