"""Secure URL validation, SSRF protection, and source platform identification."""

from __future__ import annotations

import ipaddress
import socket
from urllib.parse import urlsplit

import httpx

MAX_URL_LENGTH = 2048

PLATFORM_HOSTS: dict[str, set[str]] = {
    "youtube": {
        "youtube.com",
        "www.youtube.com",
        "m.youtube.com",
        "music.youtube.com",
        "youtu.be",
        "www.youtu.be",
        "youtube-nocookie.com",
        "www.youtube-nocookie.com",
    },
    "instagram": {
        "instagram.com",
        "www.instagram.com",
        "instagr.am",
        "www.instagr.am",
    },
    "facebook": {
        "facebook.com",
        "www.facebook.com",
        "m.facebook.com",
        "web.facebook.com",
        "fb.watch",
        "www.fb.watch",
        "fb.com",
        "www.fb.com",
    },
    "x": {
        "x.com",
        "www.x.com",
        "mobile.x.com",
        "twitter.com",
        "www.twitter.com",
        "mobile.twitter.com",
    },
}

PLATFORM_LABELS: dict[str, str] = {
    "youtube": "YouTube",
    "instagram": "Instagram",
    "facebook": "Facebook",
    "x": "X (Twitter)",
    "direct": "Direct Video URL",
}

_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")


class URLValidationError(ValueError):
    """Raised when a submitted URL fails validation or security checks."""


def _is_disallowed_ip(ip_str: str) -> bool:
    """Return True if the IP is private, loopback, link-local, or otherwise unsafe."""
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return True

    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped

    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    ):
        return True

    if isinstance(ip, ipaddress.IPv4Address) and ip in _CGNAT_NET:
        return True

    if isinstance(ip, ipaddress.IPv6Address) and ip.is_site_local:
        return True

    return False


def identify_platform(hostname: str) -> str | None:
    """Return canonical platform key for known hosts, or None if not a known platform."""
    host = hostname.lower().rstrip(".")
    for platform, hosts in PLATFORM_HOSTS.items():
        if host in hosts:
            return platform
    return None


def validate_public_url(raw_url: str, *, allow_dns_failure: bool = False) -> tuple[str, str | None]:
    """Validate that a URL is safe, public HTTP(S) and return (normalized_url, platform_or_none)."""
    if not isinstance(raw_url, str):
        raise URLValidationError("Please enter a valid URL.")

    url = raw_url.strip()
    if not url:
        raise URLValidationError("Please enter a video URL.")

    if len(url) > MAX_URL_LENGTH:
        raise URLValidationError("The URL is too long.")

    parsed = urlsplit(url)
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"}:
        raise URLValidationError("Only http and https URLs are supported.")

    if parsed.username or parsed.password:
        raise URLValidationError("URLs containing embedded credentials are not allowed.")

    hostname = parsed.hostname
    if not hostname:
        raise URLValidationError("Please enter a valid URL with a hostname.")

    host_lower = hostname.lower().rstrip(".")
    if host_lower in {"localhost", "localhost.localdomain"} or host_lower.endswith((".local", ".internal")):
        raise URLValidationError("Local or internal URLs are not allowed.")

    port = parsed.port or (443 if scheme == "https" else 80)

    # Reject literal disallowed IPs immediately before DNS resolution.
    try:
        ipaddress.ip_address(host_lower)
        is_ip_literal = True
    except ValueError:
        is_ip_literal = False

    if is_ip_literal:
        if _is_disallowed_ip(host_lower):
            raise URLValidationError("Private or local network IP addresses are not allowed.")
    else:
        try:
            addr_info = socket.getaddrinfo(host_lower, port, type=socket.SOCK_STREAM)
        except socket.gaierror as exc:
            if not allow_dns_failure:
                raise URLValidationError("Could not resolve the URL host. Please check the URL and try again.") from exc
        else:
            ips = {item[4][0].split("%")[0] for item in addr_info if item[4]}
            if not ips:
                raise URLValidationError("Could not resolve a public address for this host.")
            for ip_str in ips:
                if _is_disallowed_ip(ip_str):
                    raise URLValidationError("Private or internal network addresses are not allowed.")

    return url, identify_platform(host_lower)


async def fetch_following_safe_redirects(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    max_redirects: int = 5,
) -> tuple[httpx.Response, str]:
    """Perform an HTTP request while validating every redirect target against SSRF rules."""
    current_url = url
    for _ in range(max_redirects + 1):
        validate_public_url(current_url)
        response = await client.request(
            method,
            current_url,
            headers=headers,
            follow_redirects=False,
        )
        if response.is_redirect and "location" in response.headers:
            location = response.headers["location"]
            next_url = str(httpx.URL(current_url).join(location))
            await response.aclose()
            current_url = next_url
            continue
        return response, current_url

    raise URLValidationError("Too many redirects while checking the video URL.")
