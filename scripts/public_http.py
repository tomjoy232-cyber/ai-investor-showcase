"""Bounded HTTPS fetching for configured public research feeds."""

from __future__ import annotations

import http.client
import ipaddress
import socket
import ssl
import urllib.parse
from collections.abc import Mapping


MAX_FEED_BYTES = 1_000_000
MAX_REDIRECTS = 3


class PublicHTTPError(RuntimeError):
    """Raised when a configured public request crosses a safety boundary."""


def safe_public_https_url(value: object) -> str:
    """Return a normalized public-link candidate, or an empty string if unsafe.

    This parser-only helper is suitable for rendering links. Network callers
    must additionally use ``fetch_public_https_bytes``, which resolves and pins
    a public address for every redirect hop.
    """

    raw = str(value or "").strip()
    if not raw or any(ord(character) < 32 for character in raw):
        return ""
    try:
        parsed = urllib.parse.urlsplit(raw)
        port = parsed.port
    except ValueError:
        return ""
    if (
        parsed.scheme.lower() != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
        return ""
    try:
        host = parsed.hostname.encode("idna").decode("ascii")
    except UnicodeError:
        return ""
    if host.lower() == "localhost" or host.lower().endswith(".localhost"):
        return ""
    try:
        literal_address = ipaddress.ip_address(host)
    except ValueError:
        literal_address = None
    if literal_address is not None and not literal_address.is_global:
        return ""
    display_host = f"[{host}]" if ":" in host else host
    netloc = display_host if port in (None, 443) else f"{display_host}:{port}"
    return urllib.parse.urlunsplit(
        ("https", netloc, parsed.path or "/", parsed.query, "")
    )


def _public_addresses(host: str, port: int) -> list[str]:
    try:
        records = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as error:
        raise PublicHTTPError(f"Public feed host could not be resolved: {host}") from error
    addresses: list[str] = []
    for record in records:
        address = record[4][0]
        try:
            parsed = ipaddress.ip_address(address)
        except ValueError as error:
            raise PublicHTTPError("Public feed resolved to an invalid address") from error
        if not parsed.is_global:
            raise PublicHTTPError(
                f"Public feed resolved to a non-public address: {parsed.compressed}"
            )
        if parsed.compressed not in addresses:
            addresses.append(parsed.compressed)
    if not addresses:
        raise PublicHTTPError(f"Public feed host has no usable address: {host}")
    return addresses


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPS connection that verifies the hostname but connects to a checked IP."""

    def __init__(
        self,
        host: str,
        port: int,
        connect_address: str,
        *,
        timeout: float,
    ) -> None:
        super().__init__(host, port, timeout=timeout, context=ssl.create_default_context())
        self._connect_address = connect_address

    def connect(self) -> None:
        self.sock = self._create_connection(
            (self._connect_address, self.port),
            self.timeout,
            self.source_address,
        )
        self.sock = self._context.wrap_socket(self.sock, server_hostname=self.host)


def _read_bounded(response: http.client.HTTPResponse, max_bytes: int) -> bytes:
    raw_length = response.getheader("Content-Length")
    if raw_length:
        try:
            content_length = int(raw_length)
        except ValueError as error:
            raise PublicHTTPError("Public feed returned an invalid Content-Length") from error
        if content_length < 0 or content_length > max_bytes:
            raise PublicHTTPError(
                f"Public feed exceeds the {max_bytes}-byte response limit"
            )
    payload = response.read(max_bytes + 1)
    if len(payload) > max_bytes:
        raise PublicHTTPError(
            f"Public feed exceeds the {max_bytes}-byte response limit"
        )
    return payload


def fetch_public_https_bytes(
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    timeout: float = 12,
    max_bytes: int = MAX_FEED_BYTES,
    max_redirects: int = MAX_REDIRECTS,
) -> bytes:
    """Fetch a bounded public HTTPS resource with per-hop address pinning."""

    if max_bytes <= 0 or max_redirects < 0:
        raise ValueError("Public HTTPS limits must be non-negative")
    current = safe_public_https_url(url)
    if not current:
        raise PublicHTTPError("Public feed URL must be absolute HTTPS without credentials")

    for redirect_count in range(max_redirects + 1):
        parsed = urllib.parse.urlsplit(current)
        host = parsed.hostname or ""
        port = parsed.port or 443
        addresses = _public_addresses(host, port)
        request_target = urllib.parse.urlunsplit(
            ("", "", parsed.path or "/", parsed.query, "")
        )
        host_header = f"[{host}]" if ":" in host else host
        if port != 443:
            host_header = f"{host_header}:{port}"
        request_headers = dict(headers or {})
        request_headers.pop("Host", None)
        request_headers["Host"] = host_header
        next_url = ""
        last_error: BaseException | None = None

        for address in addresses:
            connection = _PinnedHTTPSConnection(
                host, port, address, timeout=timeout
            )
            try:
                connection.request("GET", request_target, headers=request_headers)
                response = connection.getresponse()
                if response.status in {301, 302, 303, 307, 308}:
                    location = response.getheader("Location")
                    if not location:
                        raise PublicHTTPError("Public feed redirect is missing Location")
                    candidate = safe_public_https_url(
                        urllib.parse.urljoin(current, location)
                    )
                    if not candidate:
                        raise PublicHTTPError(
                            "Public feed redirect must remain absolute public HTTPS"
                        )
                    next_url = candidate
                    break
                if not 200 <= response.status < 300:
                    raise PublicHTTPError(
                        f"Public feed returned HTTP {response.status}"
                    )
                return _read_bounded(response, max_bytes)
            except (OSError, ssl.SSLError, http.client.HTTPException) as error:
                last_error = error
            finally:
                connection.close()

        if next_url:
            if redirect_count >= max_redirects:
                raise PublicHTTPError("Public feed exceeded the redirect limit")
            current = next_url
            continue
        if last_error is not None:
            raise PublicHTTPError("Public feed HTTPS request failed") from last_error
        raise PublicHTTPError("Public feed request failed without a response")

    raise PublicHTTPError("Public feed exceeded the redirect limit")
