"""A tiny proxy that only lets the sandbox browser reach the public internet.

Every connection Chromium makes (pages, redirects, images, popups) goes through
here. We look up the address ourselves and refuse private ones, so a link can't
be used to read localhost or devices on the home or office network.

It speaks SOCKS5, a simple protocol where the browser says "connect me to this
host and port" and then sends its normal traffic. Spec: RFC 1928.
"""
from __future__ import annotations

import asyncio
import ipaddress
import socket

CONNECT_TIMEOUT_S = 10
IPV4, HOSTNAME, IPV6 = 1, 3, 4  # SOCKS5 address types
OK, NOT_ALLOWED, UNREACHABLE = 0, 2, 4  # SOCKS5 replies


def is_public(address: str) -> bool:
    ip = ipaddress.ip_address(address)
    # ::ffff:127.0.0.1 is just 127.0.0.1 written as IPv6.
    ip = getattr(ip, "ipv4_mapped", None) or ip
    return ip.is_global and not ip.is_multicast


async def public_addresses(host: str, port: int) -> list[str]:
    """Look up a host. If any of its addresses is private, refuse all of them."""
    found = await asyncio.get_running_loop().getaddrinfo(
        host, port, type=socket.SOCK_STREAM
    )
    addresses = [info[4][0] for info in found]
    if not all(is_public(address) for address in addresses):
        raise PermissionError(f"{host} is not a public address")
    return addresses


async def _read_target(reader: asyncio.StreamReader) -> tuple[str, int]:
    """Read which host and port the browser wants."""
    _version, _command, _reserved, kind = await reader.readexactly(4)
    if kind == HOSTNAME:
        length = (await reader.readexactly(1))[0]
        host = (await reader.readexactly(length)).decode()
    else:
        raw = await reader.readexactly(4 if kind == IPV4 else 16)
        host = str(ipaddress.ip_address(raw))
    return host, int.from_bytes(await reader.readexactly(2), "big")


async def _connect(host: str, port: int):
    """Connect to the exact address we checked, so it can't change in between."""
    error: OSError = OSError(f"could not reach {host}")
    for address in await public_addresses(host, port):
        try:
            return await asyncio.open_connection(address, port)
        except OSError as exc:
            error = exc
    raise error


async def _copy(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
    except OSError:
        pass  # one side hung up
    finally:
        writer.close()


async def _handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    def reply(code: int) -> None:
        writer.write(bytes([5, code, 0, IPV4]) + bytes(6))

    try:
        # Greeting: the browser lists login methods and we pick 0, "no login".
        _version, count = await reader.readexactly(2)
        await reader.readexactly(count)
        writer.write(bytes([5, 0]))

        host, port = await _read_target(reader)
        try:
            site_reader, site_writer = await asyncio.wait_for(
                _connect(host, port), CONNECT_TIMEOUT_S
            )
        except PermissionError:
            reply(NOT_ALLOWED)
            return
        except (OSError, asyncio.TimeoutError):
            reply(UNREACHABLE)
            return

        reply(OK)
        await asyncio.gather(_copy(reader, site_writer), _copy(site_reader, writer))
    except (OSError, asyncio.IncompleteReadError):
        pass  # the browser hung up early
    finally:
        writer.close()


async def start_proxy() -> asyncio.Server:
    """Start on a free port that only this computer can reach."""
    return await asyncio.start_server(_handle, "127.0.0.1", 0)
