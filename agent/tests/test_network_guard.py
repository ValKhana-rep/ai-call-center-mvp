"""The event loop may create its private pair; IP connections remain blocked."""

import socket

import pytest

from tests.conftest import NetworkBlockedError


def test_socketpair_works_but_ip_and_dns_are_blocked() -> None:
    left, right = socket.socketpair()
    try:
        left.sendall(b"x")
        assert right.recv(1) == b"x"
    finally:
        left.close()
        right.close()
    with socket.socket() as sock, pytest.raises(NetworkBlockedError):
        sock.connect(("127.0.0.1", 9))
    with pytest.raises(NetworkBlockedError):
        socket.getaddrinfo("example.invalid", 443)
