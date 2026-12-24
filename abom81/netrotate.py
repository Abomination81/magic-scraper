"""
Free IP diversity — rotate the source address across an IPv6 /64.
=================================================================
A host with a routed IPv6 /64 owns ~1.8e19 source addresses. Binding a different
one per request makes every request look like a different IP to the target — a
free alternative to paid residential proxies for IPv6-reachable sites, and a real
lever against IP-reputation gates that isn't a datacenter IPv4.

Off by default (set ABOM81_IPV6_ROTATE=1). On first use it SELF-TESTS: detect the
host's global /64, try to bind + connect from a random address in it, and only
enable rotation if that actually works — otherwise it disables itself and returns
None (callers go direct). So a host without a usable /64 degrades cleanly.

Zero deps (stdlib socket/ipaddress).
"""

from __future__ import annotations

import ipaddress
import os
import socket

_STATE = {"checked": False, "enabled": False, "prefix": None}


def _enabled_by_config() -> bool:
    if os.getenv("ABOM81_IPV6_ROTATE", "").lower() in ("1", "true", "yes"):
        return True
    from abom81.config import settings
    return str(settings.proxies.get("ipv6_rotate", "")).lower() in ("1", "true", "yes")


def _detect_global_v6() -> str | None:
    """The host's own global IPv6 address (via a UDP connect, no packets sent)."""
    try:
        s = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
        s.connect(("2001:4860:4860::8888", 53))   # Google DNS; connect() just picks a route
        addr = s.getsockname()[0]
        s.close()
        ip = ipaddress.IPv6Address(addr.split("%")[0])
        if ip.is_global:
            return str(ip)
    except Exception:
        pass
    return None


def _prefix64(addr: str) -> ipaddress.IPv6Network:
    return ipaddress.IPv6Network(addr + "/64", strict=False)


def _random_in(prefix: ipaddress.IPv6Network) -> str:
    import random
    host = random.getrandbits(64)
    return str(ipaddress.IPv6Address(int(prefix.network_address) + host))


def _self_test() -> bool:
    """Detect a /64 and confirm we can actually bind+connect a random address in it."""
    glob = _detect_global_v6()
    if not glob:
        return False
    prefix = _prefix64(glob)
    _STATE["prefix"] = prefix
    for _ in range(3):
        cand = _random_in(prefix)
        try:
            s = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
            s.settimeout(4)
            s.bind((cand, 0))
            s.connect(("2001:4860:4860::8888", 443))  # a real reachable host
            s.close()
            return True
        except Exception:
            continue
    return False


def source_address() -> str | None:
    """
    A fresh random source address from the host's IPv6 /64, or None when rotation
    is off / unsupported. Safe: self-tests once and disables on failure.
    """
    if not _STATE["checked"]:
        _STATE["checked"] = True
        _STATE["enabled"] = _enabled_by_config() and _self_test()
    if not _STATE["enabled"] or not _STATE["prefix"]:
        return None
    return _random_in(_STATE["prefix"])


def status() -> dict:
    return {"config_enabled": _enabled_by_config(),
            "active": bool(_STATE["enabled"]),
            "prefix": str(_STATE["prefix"]) if _STATE["prefix"] else None,
            "checked": _STATE["checked"]}
