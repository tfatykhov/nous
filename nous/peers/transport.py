"""One fresh, DNS-pinned HTTPS connection per exchange, including every retry."""

import asyncio
import ipaddress
import json
import re
import socket
from urllib.parse import urlsplit

import httpx

LIMIT = 16 * 1024
NETWORKS = tuple(
    ipaddress.ip_network(net)
    for net in (
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "100.64.0.0/10",
        "fd7a:115c:a1e0::/48",
    )
)


class Refused(ValueError):
    """Only fixed, locally written messages may go back to the dashboard."""


class Offline(Exception):
    pass


def private(address):
    ip = ipaddress.ip_address(address)
    return any(ip in network for network in NETWORKS)


def origin(value):
    try:
        url = urlsplit(value)
        host = url.hostname
        if (
            not host
            or not value.isascii()
            or not value.isprintable()
            or url.scheme != "https"
            or url.path not in {"", "/"}
            or any(c in value for c in "@#?%\\")
            or url.port == 0
            or url.netloc.endswith(":")
            or len(host) > 253
        ):
            raise ValueError
        if ":" in host or re.fullmatch("[0-9.]+", host):
            if not private(host):
                raise ValueError
            host = f"[{host}]" if ":" in host else host
        elif not all(re.fullmatch(r"[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?", part) for part in host.split(".")):
            raise ValueError
        return "https://" + host + (f":{url.port}" if url.port and url.port != 443 else "")
    except ValueError:
        raise Refused("Enter a private HTTPS address without a path, query or sign-in details.") from None


async def check(address):
    url = urlsplit(origin(address))
    try:
        async with asyncio.timeout(5):
            rows = await asyncio.get_running_loop().getaddrinfo(url.hostname, url.port or 443, type=socket.SOCK_STREAM)
    except OSError:
        raise Refused("Could not resolve this private address.") from None
    if not rows or not all(private(addr[0]) for *_, addr in rows):
        raise Refused("All addresses must be on a private LAN or Tailscale.")
    return url, rows[0][-1][0]


async def post(address, operation, connection, credential, payload):
    raw = json.dumps(payload, ensure_ascii=False).encode()
    if len(raw) > LIMIT:
        raise Refused("Message too large.")
    try:
        # Connect to the verified numeric address. Keep the original TLS name and HTTP authority.
        async with asyncio.timeout(8):
            url, ip = await check(address)
            endpoint = httpx.URL(url.geturl()).copy_with(host=ip, path="/peer/v1")
            headers = {
                "Host": url.netloc,
                "Authorization": "Bearer " + credential,
                "Content-Type": "application/json",
                "Accept-Encoding": "identity",
                "X-Nous-Connection": str(connection),
                "X-Nous-Operation": operation,
            }
            async with (
                httpx.AsyncClient(trust_env=False, follow_redirects=False) as client,
                client.stream(
                    "POST", endpoint, content=raw, headers=headers, extensions={"sni_hostname": url.hostname}
                ) as resp,
            ):
                if resp.status_code != 200:
                    return resp.status_code, {}
                data = bytearray()
                async for block in resp.aiter_raw(chunk_size=4096):
                    data.extend(block)
                    if len(data) > LIMIT:
                        raise Offline
                result = json.loads(data)
                if not isinstance(result, dict):
                    raise Offline
                return 200, result
    except (httpx.HTTPError, OSError, ValueError, RecursionError):
        raise Offline from None
