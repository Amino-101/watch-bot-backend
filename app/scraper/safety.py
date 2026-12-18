"""Server-side request forgery guard for everything WatchBot fetches from the web.

Source URLs are typed by users and article URLs come from scraped pages and the AI's web search,
so any of them could point at the machine itself, the local network or a cloud metadata service
(169.254.169.254). Every request, including each redirect hop, is checked before it is sent:
only http(s), and only hosts that resolve to public addresses.

Known limit: a host can resolve differently between this check and the connection (DNS rebinding).
Closing that needs connecting to the checked address itself; for a tool reading public blogs, this
check stops the realistic cases.
"""

import asyncio
import ipaddress
import socket

import httpx


class BlockedUrlError(httpx.TransportError):
    """Raised by the request hook; an httpx error, so callers treat it like an unreachable site."""


def _public(address: str) -> bool:
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


async def check_url(url: httpx.URL) -> None:
    if url.scheme not in ("http", "https"):
        raise BlockedUrlError("Only http and https URLs can be read")
    host = url.host
    if not host:
        raise BlockedUrlError("The URL has no host")
    try:
        addresses = {host} if _is_ip(host) else await _resolve(host, url.port or (443 if url.scheme == "https" else 80))
    except socket.gaierror:
        return  # unknown host: the request itself fails with a clear error
    blocked = [a for a in addresses if not _public(a)]
    if blocked:
        raise BlockedUrlError(f"{host} points to a private or local address ({blocked[0]}); WatchBot only reads public websites")


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return False
    return True


async def _resolve(host: str, port: int) -> set[str]:
    infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return {info[4][0] for info in infos}


async def guard_request(request: httpx.Request) -> None:
    """httpx request event hook (runs for the first request and every redirect)."""
    await check_url(request.url)
