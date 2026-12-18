"""Refuse HTTP(S) connections to non-public addresses (SSRF protection).

The check runs where connections are made, not on the URL string, so it covers
DNS names that resolve to internal hosts, redirects (every hop opens a new
connection) and DNS rebinding: the name is resolved once, every resulting
address is checked, and the connection is then pinned to a checked address.

Requests sent through an HTTP proxy connect to the proxy, so only the proxy's
own address is checked in that case.
"""

import ipaddress
import socket
from typing import Any, List, Union

from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool

from ._exceptions import BlockedAddressError

_NAT64 = ipaddress.ip_network("64:ff9b::/96")

IPAddress = Union[ipaddress.IPv4Address, ipaddress.IPv6Address]


def is_blocked_address(address: Union[str, IPAddress]) -> bool:
    """True unless the address is a public, globally routable unicast address."""
    ip = (
        address
        if isinstance(address, (ipaddress.IPv4Address, ipaddress.IPv6Address))
        else ipaddress.ip_address(str(address).split("%", 1)[0])
    )
    if isinstance(ip, ipaddress.IPv6Address):
        # These forms carry an IPv4 address that a gateway or the OS will reach.
        if ip.ipv4_mapped is not None:
            return is_blocked_address(ip.ipv4_mapped)
        if ip in _NAT64:
            return is_blocked_address(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF))
        if ip.sixtofour is not None:
            return is_blocked_address(ip.sixtofour)
        if ip.teredo is not None:
            return True
    return (not ip.is_global) or ip.is_multicast


def _blocked(host: str, address: str) -> BlockedAddressError:
    return BlockedAddressError(
        f"Access to non-public network address is blocked: {host} ({address})"
    )


class _GuardMixin:
    def _new_conn(self) -> socket.socket:
        host = getattr(self, "_dns_host", None)
        port = getattr(self, "port", None)
        if host and port:
            try:
                infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
            except socket.gaierror:
                infos = []  # let the normal connection path report the failure
            addresses: List[str] = [str(info[4][0]) for info in infos]
            for address in addresses:
                if is_blocked_address(address):
                    raise _blocked(host, address)
            if addresses:
                # Connect to an address that was just checked, not to a second
                # lookup that could answer differently (DNS rebinding).
                self._dns_host = addresses[0]
                try:
                    sock = super()._new_conn()  # type: ignore[misc]
                finally:
                    self._dns_host = host
            else:
                sock = super()._new_conn()  # type: ignore[misc]
        else:
            sock = super()._new_conn()  # type: ignore[misc]

        # Defence in depth: verify where the socket actually connected.
        try:
            peer = str(sock.getpeername()[0])
        except OSError:
            return sock
        if is_blocked_address(peer):
            sock.close()
            raise _blocked(str(host), peer)
        return sock


class _GuardedHTTPConnection(_GuardMixin, HTTPConnection):
    pass


class _GuardedHTTPSConnection(_GuardMixin, HTTPSConnection):
    pass


class _GuardedHTTPConnectionPool(HTTPConnectionPool):
    ConnectionCls = _GuardedHTTPConnection


class _GuardedHTTPSConnectionPool(HTTPSConnectionPool):
    ConnectionCls = _GuardedHTTPSConnection


_POOL_CLASSES = {
    "http": _GuardedHTTPConnectionPool,
    "https": _GuardedHTTPSConnectionPool,
}


class PublicAddressAdapter(HTTPAdapter):
    """requests adapter that only connects to public network addresses."""

    def init_poolmanager(self, *args: Any, **kwargs: Any) -> None:
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = _POOL_CLASSES

    def proxy_manager_for(self, proxy: str, **proxy_kwargs: Any) -> Any:
        manager = super().proxy_manager_for(proxy, **proxy_kwargs)
        manager.pool_classes_by_scheme = _POOL_CLASSES
        return manager


def find_blocked_address_error(exc: BaseException) -> Union[BlockedAddressError, None]:
    """Find a BlockedAddressError that requests/urllib3 wrapped in another error."""
    seen: set = set()
    stack: List[Any] = [exc]
    while stack:
        current = stack.pop()
        if not isinstance(current, BaseException) or id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, BlockedAddressError):
            return current
        stack.extend(
            [current.__cause__, current.__context__, getattr(current, "reason", None)]
        )
        stack.extend(getattr(current, "args", ()))
    return None
