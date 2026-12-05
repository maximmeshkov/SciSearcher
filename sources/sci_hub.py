"""Sci-Hub DOI resolver: a PDF copy by DOI when the primary sources have none."""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import random
import re
import time
from urllib.parse import urljoin, urlsplit

from .browser import website
from .common import METADATA_LIMIT, normalize_doi, web_url
from .net import TemporaryFetchError, _TLS, _client_profile, _open_public


SPEC = website("sci_hub", "Sci-Hub", "Открывает DOI выбранной статьи на сайте. Адрес можно изменить.",
               template="https://sci-hub.ru/{query}", lookup="doi", customizable=True)

# Official mirrors share one database; a captcha on the first mirror is retried on the next.
_BASES = ("https://sci-hub.ru", "https://sci-hub.se", "https://sci-hub.st", "https://sci-hub.la",
          "https://sci-hub.box", "https://sci-hub.red", "https://sci-hub.su")

# The article page renders the file as `href = "/download/..."` (spaces around =) and also
# exposes it in a citation_pdf_url meta tag; both point at the same stored copy.
_PDF_EMBED = re.compile(r"""<(?:embed|iframe)[^>]+src=["']([^"']+\.pdf)["']""", re.IGNORECASE)
_PDF_REF = re.compile(r"""["']([^"']*?/(?:download|storage)/[^"']+\.pdf)["']""", re.IGNORECASE)
_CHALLENGE = re.compile(r"/captcha/challenge/(\d+)")


class _Session:
    """A cookie-carrying client for one mirror, paced and identified like a browser."""

    def __init__(self, host):
        self.host = host
        self.cookies = {}

    def request(self, method, path, body=None):
        user_agent, delay = _client_profile(self.host)
        if delay > 0:
            time.sleep(delay)
        raw_socket = _open_public(self.host, 443)
        connection = http.client.HTTPConnection(self.host, 443, timeout=20)
        try:
            connection.sock = _TLS.wrap_socket(raw_socket, server_hostname=self.host)
            headers = {
                "User-Agent": user_agent or "SciSearcher/1.0 (+https://github.com/maximmeshkov/SciSearcher)",
                "Accept-Language": "en-US,en;q=0.9",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
                "Referer": f"https://{self.host}/",
                "Upgrade-Insecure-Requests": "1",
                "Sec-Fetch-Dest": "document",
                "Sec-Fetch-Mode": "navigate",
                "Sec-Fetch-Site": "none",
                "Connection": "close",
            }
            if self.cookies:
                headers["Cookie"] = "; ".join(f"{name}={value}" for name, value in self.cookies.items())
            data = None
            if body is not None:
                data = json.dumps(body).encode()
                headers["Content-Type"] = "application/json"
            connection.request(method, path, headers=headers, body=data)
            with connection.getresponse() as response:
                payload = response.read(METADATA_LIMIT + 1)
                for name, value in response.getheaders():
                    if name.lower() == "set-cookie":
                        pair = value.split(";")[0]
                        if "=" in pair:
                            cookie_name, cookie_value = pair.split("=", 1)
                            self.cookies[cookie_name.strip()] = cookie_value.strip()
                return response.status, payload
        finally:
            connection.close()
            raw_socket.close()


def _solve_altcha(session, challenge_id):
    """Solve the mirror's proof-of-work captcha and submit it; True when accepted."""
    status, raw = session.request("GET", f"/captcha/challenge/{challenge_id}")
    if status != 200:
        return False
    try:
        spec = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return False
    salt, target = spec.get("salt"), spec.get("challenge")
    if not salt or not target:
        return False
    limit = int(spec.get("maxNumber", 200_000))
    for number in range(limit + 1):
        if hashlib.sha256((salt + str(number)).encode()).hexdigest() == target:
            break
    else:
        return False
    payload = base64.b64encode(json.dumps({
        "algorithm": spec.get("algorithm", "SHA-256"),
        "challenge": target, "number": number, "salt": salt,
        "signature": spec.get("signature", ""), "took": 1,
    }).encode()).decode()
    status, raw = session.request("POST", f"/captcha/solution/{challenge_id}", {"captcha": payload})
    if status != 200:
        return False
    try:
        return bool(json.loads(raw).get("success"))
    except (ValueError, UnicodeDecodeError):
        return False


def _pdf_url(html, base):
    match = _PDF_EMBED.search(html) or _PDF_REF.search(html)
    if not match:
        return None
    url = urljoin(base, match.group(1))
    return url if web_url(url) else None


def resolve(doi, external_id, get):
    """Yield (pdf_url, license, public_url) for a DOI that Sci-Hub has a copy of.

    A mirror that answers with its proof-of-work captcha is solved in place; a mirror
    that blocks or fails to answer is retried on the next one. If every mirror blocks
    or fails, a temporary failure is raised so the article returns to the queue with
    backoff. An answered page without a PDF link means this DOI simply has no copy
    there and stays silent (no_copy)."""
    doi = normalize_doi(doi or external_id)
    if not doi:
        return
    captcha_error, last_error = None, None
    for index, base in enumerate(_BASES):
        if index:
            time.sleep(random.uniform(2.0, 5.0))  # do not hammer the mirrors back to back
        host = urlsplit(base).hostname or ""
        try:
            session = _Session(host)
            status, raw = session.request("GET", f"/{doi}")
            html = raw.decode("utf-8", errors="replace")
            if status in (403, 429):
                captcha_error = TemporaryFetchError(f"{base}: проверка на робота")
                continue
            if status == 404:
                # Sci-Hub answers 404 when the shared database has no copy for the DOI.
                return
            if status != 200:
                last_error = TemporaryFetchError(f"{base}: HTTP {status}")
                continue
            pdf_url = _pdf_url(html, base)
            if not pdf_url and (challenge := _CHALLENGE.search(html)):
                # Proof-of-work captcha: solve it in place, then re-read the page.
                if _solve_altcha(session, challenge.group(1)):
                    time.sleep(random.uniform(1.0, 2.0))
                    status, raw = session.request("GET", f"/{doi}")
                    html = raw.decode("utf-8", errors="replace")
                    pdf_url = _pdf_url(html, base) if status == 200 else None
                if not pdf_url and _CHALLENGE.search(html):
                    captcha_error = TemporaryFetchError(f"{base}: капча")
                    continue
            if pdf_url:
                yield pdf_url, "", f"{base}/{doi}"
                return
            return  # answered but no copy; the mirrors share one database
        except Exception as error:
            text = str(error)
            if "HTTP 403" in text or "HTTP 429" in text:
                captcha_error = TemporaryFetchError(f"{base}: проверка на робота")
            else:
                last_error = error  # DNS failure, HTTP 5xx, timeout — the next mirror may still answer
    if captcha_error is not None:
        raise captcha_error from last_error
    if last_error is not None:
        raise TemporaryFetchError(str(last_error)) from last_error
