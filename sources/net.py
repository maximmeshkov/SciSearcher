"""Bounded GET requests to public HTTP(S) destinations."""

from __future__ import annotations

import gzip
import http.client
import ipaddress
import random
import socket
import ssl
import threading
import time
import zlib
from io import BytesIO
from urllib.parse import quote, urljoin, urlsplit

from .types import SourceUnavailable


class TemporaryFetchError(ValueError):
    """A request may succeed if tried again."""


def retry_metadata(request, *args, **kwargs):
    try:
        return request(*args, **kwargs)
    except TemporaryFetchError:
        time.sleep(2)
    try:
        return request(*args, **kwargs)
    except TemporaryFetchError as error:
        raise SourceUnavailable(str(error)) from error


_TLS = ssl.create_default_context()
_REDIRECTS = {301, 302, 303, 307, 308}

# Some providers only serve full pages to browser-like clients and slow down
# rapid requesters; the identity and minimum spacing are configured per host.
_CHROME_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")

_CLIENT_PROFILES: dict[str, tuple[str, float, float]] = {
    "ieeexplore.ieee.org": (_CHROME_UA, 120.0, 300.0),
    "ieeexploreapi.ieee.org": (_CHROME_UA, 120.0, 300.0),
    "xplorestaging.ieee.org": (_CHROME_UA, 120.0, 300.0),
    "sci-hub.ru": (_CHROME_UA, 8.0, 15.0),
    "sci-hub.se": (_CHROME_UA, 8.0, 15.0),
    "sci-hub.st": (_CHROME_UA, 8.0, 15.0),
    "sci-hub.la": (_CHROME_UA, 8.0, 15.0),
}

_profile_lock = threading.Lock()
_last_request_start: dict[str, float] = {}


def _client_profile(host: str):
    """Reserve a request slot for a profiled host and return its user agent."""
    profile = _CLIENT_PROFILES.get(host)
    if not profile:
        return None, 0.0
    user_agent, minimum, maximum = profile
    with _profile_lock:
        last_start = _last_request_start.get(host)
        delay = (0.0 if last_start is None
                 else max(0.0, random.uniform(minimum, maximum) - (time.monotonic() - last_start)))
        _last_request_start[host] = time.monotonic() + delay
    return user_agent, delay


def _public_address(address: str) -> bool:
    ip = ipaddress.ip_address(address)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast and not ip.is_reserved


def _open_public(host: str, port: int):
    """Connect to a DNS result that was checked, preserving the original TLS name."""
    answers = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    if not answers or any(not _public_address(answer[4][0]) for answer in answers):
        raise ValueError(f"Адрес {host} не является публичным")
    last_error = None
    for family, socktype, protocol, _, address in answers:
        client = socket.socket(family, socktype, protocol)
        try:
            client.settimeout(10)
            client.connect(address)
            return client
        except OSError as error:
            client.close()
            last_error = error
    raise OSError(f"Не удалось подключиться к {host}") from last_error


def get_bytes(url: str, limit: int, *, accept: str = "*/*", api_key: str = "") -> bytes:
    """Read a public HTTP(S) response with bounded size and redirect checks."""
    if limit < 1:
        raise ValueError("Ограничение размера должно быть положительным")
    session_cookies: dict[str, dict[str, str]] = {}
    for _ in range(6):
        if not url or any(ord(char) <= 32 or ord(char) == 127 for char in url):
            raise ValueError("Некорректный URL")
        parts = urlsplit(url)
        if (
            parts.scheme not in {"http", "https"} or not parts.hostname
            or parts.username is not None or parts.password is not None
            or "%" in parts.hostname
        ):
            raise ValueError("Для загрузки нужен публичный HTTP(S) URL без учётных данных")
        host = parts.hostname.encode("idna").decode("ascii")
        secure = parts.scheme == "https"
        if api_key:
            if not secure:
                raise ValueError("Ключ API можно передавать только по HTTPS.")
            if not api_key.isascii() or any(ord(c) < 33 or ord(c) == 127 for c in api_key):
                raise ValueError("Недопустимые символы в ключе API.")
        port = 443 if secure else 80
        if parts.port not in (None, port):
            raise ValueError("Разрешены стандартные порты HTTP и HTTPS")

        user_agent, delay = _client_profile(host)
        if delay > 0:
            time.sleep(delay)
        connection = http.client.HTTPConnection(host, port, timeout=10)
        raw_socket = None
        try:
            raw_socket = _open_public(host, port)
            connection.sock = _TLS.wrap_socket(raw_socket, server_hostname=host) if secure else raw_socket
            target = parts.path or "/"
            if parts.query:
                target += "?" + parts.query
            target = quote(target, safe="/%:+?=&!$'()*,;@[]~")
            headers = {
                "Accept": accept, "Accept-Encoding": "identity",
                "User-Agent": user_agent or "SciSearcher/1.0 (+https://github.com/maximmeshkov/SciSearcher)",
                "Connection": "close",
            }
            if session_cookies.get(host):
                headers["Cookie"] = "; ".join(f"{name}={value}" for name, value in session_cookies[host].items())
            if user_agent:
                # Profiled hosts (IEEE, Sci-Hub) see the navigation headers a browser
                # sends; unprofiled API hosts stay plain.
                headers["Accept-Language"] = "en-US,en;q=0.9"
                headers["Upgrade-Insecure-Requests"] = "1"
                headers["Sec-Fetch-Dest"] = "document"
                headers["Sec-Fetch-Mode"] = "navigate"
                headers["Sec-Fetch-Site"] = "none"
            if api_key:
                headers["x-api-key"] = api_key
            connection.request("GET", target, headers=headers)
            with connection.getresponse() as response:
                try:
                    cookie_headers = list(response.getheaders())
                except Exception:
                    cookie_headers = []
                for name, value in cookie_headers:
                    if isinstance(name, str) and name.lower() == "set-cookie":
                        pair = value.split(";")[0]
                        if "=" in pair:
                            cookie_name, cookie_value = pair.split("=", 1)
                            session_cookies.setdefault(host, {})[cookie_name.strip()] = cookie_value.strip()
                if response.status in _REDIRECTS:
                    location = response.getheader("Location")
                    if not location:
                        raise ValueError(f"{host}: перенаправление без адреса")
                    next_url = urljoin(url, location)
                    if secure and urlsplit(next_url).scheme != "https":
                        raise ValueError(f"{host}: перенаправление с HTTPS на HTTP")
                    next_parts = urlsplit(next_url)
                    if (next_parts.scheme, next_parts.hostname, next_parts.port or 443) != (parts.scheme, parts.hostname, port):
                        api_key = ""
                    url = next_url
                    continue
                if response.status != 200:
                    failure = TemporaryFetchError if response.status in (502, 503, 504) else ValueError
                    raise failure(f"{host}: HTTP {response.status}")
                length = response.getheader("Content-Length")
                if length and length.isdecimal() and int(length) > limit:
                    raise ValueError(f"{host}: ответ превышает {limit} байт")
                encoding = response.getheader("Content-Encoding", "identity").strip().lower()
                if encoding not in {"identity", "gzip"}:
                    raise ValueError(f"{host}: неподдерживаемый Content-Encoding")

                body = bytearray()
                deadline = time.monotonic() + 45
                while len(body) <= limit:
                    if time.monotonic() > deadline:
                        raise TimeoutError(f"{host}: превышено время чтения ответа")
                    block = response.read1(min(65536, limit + 1 - len(body)))
                    if not block:
                        break
                    body.extend(block)
                if len(body) > limit:
                    raise ValueError(f"{host}: ответ превышает {limit} байт")
                if encoding == "gzip":
                    try:
                        with gzip.GzipFile(fileobj=BytesIO(body)) as stream:
                            decoded = stream.read(limit + 1)
                    except (gzip.BadGzipFile, EOFError, zlib.error):
                        raise ValueError(f"{host}: повреждённый gzip-ответ") from None
                    if len(decoded) > limit:
                        raise ValueError(f"{host}: распакованный ответ превышает {limit} байт")
                    return decoded
                return bytes(body)
        except (OSError, http.client.HTTPException) as error:
            failure = TemporaryFetchError if isinstance(error, TimeoutError) else ValueError
            raise failure(f"{host}: {type(error).__name__} при получении ответа") from error
        finally:
            connection.close()
            if raw_socket is not None:
                raw_socket.close()
    raise ValueError("Слишком много перенаправлений")
