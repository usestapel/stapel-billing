"""Refuses every connection of the test process that is not local.

Patches Python's sockets, which ``requests``, ``urllib3`` and the provider SDK
use. A database driver that opens its own sockets in C is not seen.
"""
from __future__ import annotations

import ipaddress
import socket

#: What was refused, for the test that tried it (see ``conftest.py``).
attempts: list[str] = []


class NetworkBlocked(OSError):
    """An outgoing request in a test."""


def _is_local(host) -> bool:
    if host in (None, "", b"", "localhost", b"localhost"):
        return True
    host = host.decode() if isinstance(host, bytes) else str(host)
    try:
        address = ipaddress.ip_address(host.split("%")[0])
    except ValueError:
        return False
    return address.is_loopback or address.is_unspecified


def _refuse(host, port) -> None:
    attempts.append(f"{host}:{port}")
    raise NetworkBlocked(f"tests may not reach {host}:{port}")


def install() -> None:
    if getattr(socket, "_stapel_network_guard", False):
        return
    socket._stapel_network_guard = True
    getaddrinfo = socket.getaddrinfo

    def guarded_getaddrinfo(host, port, *args, **kwargs):
        if not _is_local(host):
            _refuse(host, port)
        return getaddrinfo(host, port, *args, **kwargs)

    def guarded(name):
        real = getattr(socket.socket, name)

        def call(self, address, *args):
            if self.family in (socket.AF_INET, socket.AF_INET6) and not _is_local(address[0]):
                _refuse(address[0], address[1])
            return real(self, address, *args)

        return call

    socket.getaddrinfo = guarded_getaddrinfo
    socket.socket.connect = guarded("connect")
    socket.socket.connect_ex = guarded("connect_ex")
