"""Network capture helpers for POST /scrape and POST /v1/scrape.

Buyers can ask the renderer to keep matching background fetch/XHR responses.
Patterns are full-URL globs. Private and internal targets are rejected.
Captured output never includes request headers, cookies, or credentials.
"""

from __future__ import annotations

import ipaddress
import json
import re
from collections.abc import Iterable
from typing import Any
from urllib.parse import urlsplit, urlunsplit

MAX_NETWORK_PATTERNS = 10
MAX_PATTERN_LENGTH = 2048
MAX_MATCHED_RESPONSES = 20
MAX_BODY_BYTES = 2 * 1024 * 1024
MAX_TOTAL_BYTES = 8 * 1024 * 1024

_BLOCKED_HOSTS = {
    "localhost",
    "localhost.localdomain",
    "ip6-localhost",
    "ip6-loopback",
    "metadata",
    "metadata.google.internal",
    "metadata.goog",
    "kubernetes",
    "kubernetes.default",
    "kubernetes.default.svc",
}
_BLOCKED_SUFFIXES = (
    ".localhost",
    ".local",
    ".internal",
    ".intranet",
    ".lan",
    ".home",
    ".corp",
    ".localdomain",
)
_BINARY_TYPE_PREFIXES = (
    "image/",
    "audio/",
    "video/",
    "font/",
    "multipart/",
)
_BINARY_TYPES = {
    "application/octet-stream",
    "application/pdf",
    "application/zip",
    "application/gzip",
    "application/wasm",
    "application/x-protobuf",
    "application/protobuf",
}


class NetworkPatternError(ValueError):
    """A network capture URL pattern failed validation."""


def validate_network_patterns(urls: Any) -> list[str]:
    """Return a cleaned list of 1 to 10 public http(s) glob patterns."""
    if not isinstance(urls, list):
        raise NetworkPatternError("network.urls must be an array of URL glob patterns")
    if not urls:
        raise NetworkPatternError("network.urls must contain 1 to 10 URL glob patterns")
    if len(urls) > MAX_NETWORK_PATTERNS:
        raise NetworkPatternError("network.urls must contain 1 to 10 URL glob patterns")

    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in urls:
        pattern = _validate_one_pattern(raw)
        if pattern not in seen:
            cleaned.append(pattern)
            seen.add(pattern)
    return cleaned


def _validate_one_pattern(raw: Any) -> str:
    if not isinstance(raw, str):
        raise NetworkPatternError("each network URL pattern must be a string")
    pattern = raw.strip()
    if not pattern:
        raise NetworkPatternError("network URL patterns must not be empty")
    if len(pattern) > MAX_PATTERN_LENGTH:
        raise NetworkPatternError(
            f"network URL patterns must be at most {MAX_PATTERN_LENGTH} characters"
        )
    if any(ch.isspace() for ch in pattern):
        raise NetworkPatternError("network URL patterns must not contain whitespace")
    if "://" not in pattern:
        raise NetworkPatternError("network URL patterns must be full http or https URLs")

    scheme, rest = pattern.split("://", 1)
    scheme = scheme.lower()
    if scheme not in {"http", "https"}:
        raise NetworkPatternError("network URL patterns must use http or https")
    if not rest or rest.startswith("/"):
        raise NetworkPatternError("network URL patterns must include a host")

    hostport, path = _split_host_and_path(rest)
    if "@" in hostport:
        raise NetworkPatternError("network URL patterns must not include credentials")
    host, port = _split_host_port(hostport)
    if not host:
        raise NetworkPatternError("network URL patterns must include a host")
    if "*" in host or "?" in host:
        raise NetworkPatternError("network URL patterns must use a concrete public host")
    if port is not None and (not port.isdigit() or not (1 <= int(port) <= 65535)):
        raise NetworkPatternError("network URL patterns must use a valid port")
    if host_is_blocked(host):
        raise NetworkPatternError(
            "network URL patterns must not target private or internal hosts"
        )
    if path and not path.startswith(("/", "?", "#")):
        raise NetworkPatternError("network URL patterns must be full http or https URLs")
    return f"{scheme}://{hostport.lower()}{path}"


def _split_host_and_path(rest: str) -> tuple[str, str]:
    for index, char in enumerate(rest):
        if char in "/?#":
            return rest[:index], rest[index:]
    return rest, ""


def _split_host_port(hostport: str) -> tuple[str, str | None]:
    if hostport.startswith("["):
        end = hostport.find("]")
        if end == -1:
            raise NetworkPatternError("network URL patterns must include a valid host")
        host = hostport[1:end]
        remainder = hostport[end + 1 :]
        if remainder.startswith(":"):
            return host, remainder[1:]
        if remainder:
            raise NetworkPatternError("network URL patterns must include a valid host")
        return host, None
    if hostport.count(":") == 1:
        host, port = hostport.rsplit(":", 1)
        return host, port
    return hostport, None


def host_is_blocked(host: str) -> bool:
    """True when a hostname or IP is private, loopback, or otherwise internal."""
    if not host:
        return True
    candidate = host.strip().strip("[]").rstrip(".").lower()
    if not candidate:
        return True
    if candidate in _BLOCKED_HOSTS:
        return True
    if any(candidate.endswith(suffix) for suffix in _BLOCKED_SUFFIXES):
        return True
    if candidate.endswith((".svc", ".svc.cluster.local")):
        return True

    ip = _parse_ip(candidate)
    if ip is not None:
        return _ip_is_blocked(ip)

    # Decimal or hex IPv4 literals such as 2130706433 or 0x7f000001.
    if candidate.isdigit() or candidate.startswith("0x"):
        try:
            value = int(candidate, 0)
            return _ip_is_blocked(ipaddress.IPv4Address(value))
        except (ValueError, ipaddress.AddressValueError):
            return True
    return False


def _parse_ip(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        return None


def _ip_is_blocked(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return bool(
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
        or (isinstance(ip, ipaddress.IPv4Address) and ip in ipaddress.ip_network("100.64.0.0/10"))
        or (isinstance(ip, ipaddress.IPv4Address) and ip in ipaddress.ip_network("192.0.0.0/24"))
        or (isinstance(ip, ipaddress.IPv4Address) and ip in ipaddress.ip_network("198.18.0.0/15"))
    )


def url_matches_pattern(url: str, pattern: str) -> bool:
    """Match a response URL against one glob. Host comparison is case-insensitive."""
    try:
        normalised_url = _normalise_url_for_match(url)
        normalised_pattern = _normalise_pattern_for_match(pattern)
    except ValueError:
        return False
    regex = _glob_to_regex(normalised_pattern)
    return regex.fullmatch(normalised_url) is not None


def url_matches_any(url: str, patterns: Iterable[str]) -> bool:
    return any(url_matches_pattern(url, pattern) for pattern in patterns)


def _normalise_url_for_match(url: str) -> str:
    parts = urlsplit(url)
    if parts.scheme.lower() not in {"http", "https"} or not parts.hostname:
        raise ValueError("not an http url")
    host = parts.hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    netloc = host
    if parts.port:
        netloc = f"{host}:{parts.port}"
    path = parts.path or "/"
    query = parts.query
    rebuilt = urlunsplit((parts.scheme.lower(), netloc, path, query, ""))
    return rebuilt


def _normalise_pattern_for_match(pattern: str) -> str:
    scheme, rest = pattern.split("://", 1)
    hostport, path = _split_host_and_path(rest)
    host, port = _split_host_port(hostport)
    host = host.lower()
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    rebuilt = host if port is None else f"{host}:{port}"
    if not path:
        path = "/"
    elif path.startswith("?"):
        path = "/" + path
    return f"{scheme.lower()}://{rebuilt}{path}"


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    pieces = []
    for index, part in enumerate(pattern.split("*")):
        if index:
            pieces.append(".*")
        pieces.append(re.escape(part))
    return re.compile("^" + "".join(pieces) + "$")


def content_type_is_binary(content_type: str | None) -> bool:
    if not content_type:
        return False
    mime = content_type.split(";", 1)[0].strip().lower()
    if mime in _BINARY_TYPES:
        return True
    return any(mime.startswith(prefix) for prefix in _BINARY_TYPE_PREFIXES)


def assemble_captured_response(
    *,
    url: str,
    method: str,
    status: int,
    content_type: str | None,
    body: bytes,
    remaining_total: int,
) -> tuple[dict[str, Any] | None, int, bool]:
    """Build one safe capture entry.

    Returns (entry or None if skipped for the total cap, bytes counted, truncated).
    Bodies over 2 MiB are omitted and mark the capture truncated.
    """
    truncated = False
    entry: dict[str, Any] = {
        "url": url,
        "method": method,
        "status": status,
        "contentType": content_type,
    }
    if content_type is None:
        entry.pop("contentType")

    if len(body) > MAX_BODY_BYTES:
        return entry, 0, True
    if len(body) > remaining_total:
        return None, 0, True

    if content_type_is_binary(content_type) or not _looks_like_text(body):
        return entry, len(body), False

    text = body.decode("utf-8")
    parsed = _parse_json(text, content_type)
    if parsed is not _NO_JSON:
        entry["json"] = parsed
    else:
        entry["body"] = text
    return entry, len(body), truncated


_NO_JSON = object()


def _parse_json(text: str, content_type: str | None) -> Any:
    mime = (content_type or "").split(";", 1)[0].strip().lower()
    looks_json = mime.endswith(("json", "+json")) or text[:1] in "{["
    if not looks_json:
        return _NO_JSON
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return _NO_JSON


def _looks_like_text(body: bytes) -> bool:
    if b"\x00" in body:
        return False
    try:
        body.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


class NetworkCollector:
    """Collect matching Playwright responses under the documented caps."""

    def __init__(self, patterns: list[str]):
        self.patterns = list(patterns)
        self._pending: list[Any] = []
        self.truncated = False

    def on_response(self, response: Any) -> None:
        url = getattr(response, "url", "") or ""
        if not url_matches_any(url, self.patterns):
            return
        if host_is_blocked(urlsplit(url).hostname or ""):
            return
        if len(self._pending) >= MAX_MATCHED_RESPONSES:
            self.truncated = True
            return
        self._pending.append(response)

    async def finish(self) -> dict[str, Any]:
        responses: list[dict[str, Any]] = []
        total = 0
        for response in self._pending:
            if len(responses) >= MAX_MATCHED_RESPONSES:
                self.truncated = True
                break
            try:
                body = await response.body()
            except Exception:  # noqa: BLE001 - a failed body read must not drop the scrape
                body = b""
            request = getattr(response, "request", None)
            method = getattr(request, "method", None) or "GET"
            headers = getattr(response, "headers", {}) or {}
            content_type = headers.get("content-type") or headers.get("Content-Type")
            entry, counted, truncated = assemble_captured_response(
                url=response.url,
                method=method,
                status=int(response.status),
                content_type=content_type,
                body=body or b"",
                remaining_total=MAX_TOTAL_BYTES - total,
            )
            if truncated:
                self.truncated = True
            if entry is None:
                break
            responses.append(entry)
            total += counted
        return {"responses": responses, "truncated": self.truncated}
