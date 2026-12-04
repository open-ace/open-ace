"""Shared DNS resolver stub for SSRF tests (#3523 regressions; shared via #3525)."""

import socket


def make_resolver(*addresses):
    """Return a ``socket.getaddrinfo``-compatible resolver for the given addresses."""

    def resolve(host, port, type=socket.SOCK_STREAM):
        return [
            (
                socket.AF_INET6 if ":" in address else socket.AF_INET,
                socket.SOCK_STREAM,
                6,
                "",
                (address, port),
            )
            for address in addresses
        ]

    return resolve
