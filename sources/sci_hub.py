"""Sci-Hub DOI resolver: a PDF copy by DOI when the primary sources have none."""

from __future__ import annotations

import random
import re
import time
from urllib.parse import urljoin

from .browser import website
from .common import METADATA_LIMIT, normalize_doi, web_url
from .net import TemporaryFetchError


SPEC = website("sci_hub", "Sci-Hub", "Открывает DOI выбранной статьи на сайте. Адрес можно изменить.",
               template="https://sci-hub.ru/{query}", lookup="doi", customizable=True)

# Official mirrors share one database; a captcha on the first mirror is retried on the next.
_BASES = ("https://sci-hub.ru", "https://sci-hub.se", "https://sci-hub.st", "https://sci-hub.la",
          "https://sci-hub.box", "https://sci-hub.red", "https://sci-hub.su")
_PDF_SOURCE = re.compile(r"""<(?:embed|iframe)[^>]+src=["']([^"']+\.pdf[^"']*)["']""", re.IGNORECASE)
_PDF_LINK = re.compile(r"""href=["']([^"']+\.pdf[^"']*)["']""", re.IGNORECASE)


def _is_bot_check(error: Exception) -> bool:
    text = str(error).upper()
    return "HTTP 403" in text or "HTTP 429" in text


def resolve(doi, external_id, get):
    """Yield (pdf_url, license, public_url) for a DOI that Sci-Hub has a copy of.

    A captcha or bot check on one mirror is retried on the next; if every mirror
    blocks or fails to answer, a temporary failure is raised so the article returns
    to the queue with backoff. An answered page without a PDF link means this DOI
    simply has no copy there and stays silent (no_copy)."""
    doi = normalize_doi(doi or external_id)
    if not doi:
        return
    captcha_error, last_error = None, None
    for index, base in enumerate(_BASES):
        if index:
            time.sleep(random.uniform(2.0, 5.0))  # do not hammer the mirrors back to back
        page = f"{base}/{doi}"
        try:
            html = get(page, METADATA_LIMIT).decode("utf-8", errors="replace")
        except Exception as error:
            if _is_bot_check(error):
                captcha_error = TemporaryFetchError(f"{base}: проверка на робота")
            else:
                last_error = error  # DNS failure, HTTP 5xx, timeout — the next mirror may still answer
            continue
        match = _PDF_SOURCE.search(html) or _PDF_LINK.search(html)
        if match and (pdf_url := web_url(urljoin(base, match.group(1)))):
            yield pdf_url, "", page
            return
        if "captcha" in html.lower():
            captcha_error = TemporaryFetchError(f"{base}: капча")
            continue  # try the next mirror
        return  # answered but no copy; the mirrors share one database
    if captcha_error is not None:
        raise captcha_error from last_error
    if last_error is not None:
        raise TemporaryFetchError(str(last_error)) from last_error
