"""Canonical addresses and destination policy for the direct-IP crawler."""

from dataclasses import dataclass
from ipaddress import IPv4Address, IPv6Address, ip_address, ip_network
import socket


# Reject special-purpose protocol and anycast blocks even where ipaddress
# marks specific assignments global. IPv6 permits only unicast in 2000::/3.
_EXCLUDED = tuple(map(ip_network, (
    "192.0.0.0/24", "192.31.196.0/24", "192.52.193.0/24",
    "192.88.99.0/24", "192.175.48.0/24",
    "2001::/23", "2001:db8::/32", "2002::/16", "2620:4f:8000::/48", "3fff::/20",
)))
_GLOBAL_UNICAST = ip_network("2000::/3")


@dataclass(frozen=True)
class Endpoint:
    ip: IPv4Address | IPv6Address
    port: int

    def __post_init__(self):
        if type(self.port) is not int or not 1 <= self.port <= 65535:
            raise ValueError("invalid endpoint port")
        if not isinstance(self.ip, (IPv4Address, IPv6Address)):
            raise ValueError("endpoint requires a parsed IP address")
        if isinstance(self.ip, IPv6Address):
            if self.ip.scope_id is not None:
                raise ValueError("scoped IPv6 addresses are unsupported")
            if self.ip.ipv4_mapped is not None:
                object.__setattr__(self, "ip", self.ip.ipv4_mapped)

    @classmethod
    def parse(cls, address: str, port: int):
        return cls(ip_address(address), port)

    @property
    def transport(self):
        return "ipv4" if self.ip.version == 4 else "ipv6"

    @property
    def address(self):
        return str(self.ip)


def can_probe(endpoint: Endpoint, *, loopback_fixtures=frozenset()) -> bool:
    ip = endpoint.ip
    if ip.is_loopback:
        return endpoint in loopback_fixtures
    if not ip.is_global or ip.is_multicast or ip.is_reserved:
        return False
    if isinstance(ip, IPv6Address) and ip not in _GLOBAL_UNICAST:
        return False
    return not any(ip in network for network in _EXCLUDED)


def resolve_seed(host: str, port: int) -> tuple[Endpoint, ...]:
    """Resolve a configured seed once. Workers dial vetted numeric results."""
    records = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
    found = set()
    for family, _, _, _, sockaddr in records:
        if family not in (socket.AF_INET, socket.AF_INET6):
            continue
        if family == socket.AF_INET6 and sockaddr[3] != 0:
            continue
        endpoint = Endpoint.parse(sockaddr[0], sockaddr[1])
        if can_probe(endpoint):
            found.add(endpoint)
    return tuple(sorted(found, key=lambda ep: (ep.ip.version, int(ep.ip), ep.port)))
