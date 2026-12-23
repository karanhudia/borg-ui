"""Which client sent a request, behind the proxies in `TRUSTED_PROXIES`.

One trust boundary for every forwarded header: `TrustedProxyHeadersMiddleware`
runs first, remembers the address the connection really came from (the
transport peer) and, only when that peer is a trusted proxy, takes the client
address and scheme from `X-Forwarded-For` / `X-Forwarded-Proto` the way the
proxies append them: the first untrusted hop from the right. The server runs
with its own proxy-header handling switched off (see `gunicorn_worker`), so
this is the only place that rewrites `request.client`.
"""

from __future__ import annotations

import ipaddress
from typing import Iterable, Optional

from app.config import settings

TRANSPORT_PEER_KEY = "transport_peer"
_SCHEMES = {"http", "https", "ws", "wss"}


def _ip(value: str):
    try:
        return ipaddress.ip_address(value)
    except ValueError:
        return None


def is_trusted_proxy(host: Optional[str], trusted: Optional[Iterable[str]] = None):
    """Whether `host` is listed in `TRUSTED_PROXIES` (an address, a network
    such as `10.0.0.0/8`, or a literal such as a unix socket name)."""
    if not host:
        return False
    entries = settings.trusted_proxies if trusted is None else list(trusted)
    address = _ip(host)
    for entry in entries:
        if address is not None and "/" in entry:
            try:
                if address in ipaddress.ip_network(entry, strict=False):
                    return True
            except ValueError:
                pass
        elif address is not None and _ip(entry) is not None:
            if address == _ip(entry):
                return True
        elif host == entry:
            return True
    return False


def _hop_address(hop: str) -> Optional[str]:
    """The address of one `X-Forwarded-For` entry (`1.2.3.4`, `1.2.3.4:80`,
    `2001:db8::1`, `[2001:db8::1]:80`); None when it is not an address."""
    hop = hop.strip()
    if hop.startswith("["):
        end = hop.find("]")
        candidate = hop[1:end] if end > 0 else ""
    elif hop.count(":") == 1:
        candidate = hop.split(":", 1)[0]
    else:
        candidate = hop
    address = _ip(candidate)
    return str(address) if address is not None else None


def forwarded_client(
    peer: Optional[str],
    forwarded_for: Iterable[str],
    trusted: Optional[Iterable[str]] = None,
) -> Optional[str]:
    """The client address for a request from `peer` carrying these
    `X-Forwarded-For` values, or the peer itself.

    Only a trusted peer's header counts. It is read from the right, the end
    the trusted proxies wrote: the first hop that is not a trusted proxy is
    the client. Entries left of it came from the client and are never used,
    and a malformed hop ends the walk at the last trusted address."""
    trusted = settings.trusted_proxies if trusted is None else list(trusted)
    if not is_trusted_proxy(peer, trusted):
        return peer
    hops = [hop for value in forwarded_for for hop in value.split(",") if hop.strip()]
    client = peer
    for hop in reversed(hops):
        address = _hop_address(hop)
        if address is None:
            return client
        client = address
        if not is_trusted_proxy(address, trusted):
            return address
    return client


def transport_peer(request) -> Optional[str]:
    """The address the connection came from, before any forwarded header."""
    peer = getattr(request.state, TRANSPORT_PEER_KEY, None)
    if peer is not None:
        return peer or None
    return request.client.host if request.client and request.client.host else None


def request_from_trusted_proxy(request) -> bool:
    return is_trusted_proxy(transport_peer(request))


class TrustedProxyHeadersMiddleware:
    """Sets the client address and scheme from the forwarded headers of a
    trusted proxy, and keeps the transport peer in `request.state`."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            return await self.app(scope, receive, send)

        client = scope.get("client")
        peer = client[0] if client else None
        scope.setdefault("state", {})[TRANSPORT_PEER_KEY] = peer or ""

        if is_trusted_proxy(peer):
            forwarded_for = []
            forwarded_proto = None
            for name, value in scope.get("headers") or []:
                if name == b"x-forwarded-for":
                    forwarded_for.append(value.decode("latin1"))
                elif name == b"x-forwarded-proto" and forwarded_proto is None:
                    forwarded_proto = value.decode("latin1")

            if forwarded_proto is not None:
                proto = forwarded_proto.split(",")[-1].strip().lower()
                if proto in _SCHEMES:
                    if scope["type"] == "websocket":
                        proto = proto.replace("http", "ws")
                    scope["scheme"] = proto

            address = forwarded_client(peer, forwarded_for)
            if address and address != peer:
                scope["client"] = (address, 0)

        return await self.app(scope, receive, send)
