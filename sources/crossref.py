"""Crossref REST API for journal articles and conference papers."""

from __future__ import annotations

import os
import re
import unicodedata
import threading
import time
from collections.abc import Iterator
from datetime import date
from urllib.parse import quote, urlsplit

from .common import ISSN_FIELD, fetch_json, is_reusable_license, issn_filter, normalize_doi, publication_date, record, web_url
from .net import get_bytes
from .types import Candidate, Getter, SourceSpec


SPEC: SourceSpec = {
    "kind": "crossref",
    "label": "Crossref",
    "description": "Поиск журнальных статей и материалов конференций по метаданным Crossref. ISSN ограничивает поиск журналом.",
    "mode": "search",
    "fields": [ISSN_FIELD],
}

_ENDPOINT = "https://api.crossref.org/works"
_JOURNAL = ("type:journal-article",)
_ARTICLES = (*_JOURNAL, "type:proceedings-article")
_REQUEST_LOCK = threading.Lock()
_last_query_started = 0.0


def _fetch_works(get: Getter, params: dict) -> dict:
    # Crossref's public list API supports one request per second.
    if get is not get_bytes:
        return fetch_json(get, _ENDPOINT, params)
    global _last_query_started
    with _REQUEST_LOCK:
        remaining = _last_query_started + 1.05 - time.monotonic()
        if remaining > 0:
            time.sleep(remaining)
        _last_query_started = time.monotonic()
        return fetch_json(get, _ENDPOINT, params)


def _crossref_date(item):
    # A full date wins. A year or year-month alone is padded with 01 so the record keeps a date.
    dates = [((item.get(name) or {}).get("date-parts") or [[]])[0]
             for name in ("published", "published-online", "published-print", "issued")]
    for parts in sorted(dates, key=len, reverse=True):
        if parts:
            try:
                return date(*(list(parts) + [1, 1])[:3]).isoformat()
            except (TypeError, ValueError):
                pass
    return ""


def _pdf_links(item):
    licenses = {}
    for entry in item.get("license") or []:
        version = entry.get("content-version")
        license_url = entry.get("URL", "")
        start = publication_date((entry.get("start") or {}).get("date-time"))
        if version in {"vor", "am"} and is_reusable_license(license_url):
            if start and start <= date.today().isoformat():
                licenses[version] = license_url
    for link in item.get("link") or []:
        license_url = licenses.get(link.get("content-version"))
        url = web_url(link.get("URL"))
        path = urlsplit(url).path.lower()
        if license_url and url and (link.get("content-type") == "application/pdf"
                                    or path.endswith((".pdf", "/pdf"))):
            yield url, license_url


def _crossref_pdf(item) -> tuple[str, str]:
    return next(_pdf_links(item), ("", ""))


def _by_doi(doi, get):
    params = {"mailto": email} if (email := os.getenv("CROSSREF_MAILTO")) else {}
    endpoint = f"{_ENDPOINT}/{quote(doi, safe='/')}"
    item = _retry_429(get, fetch_json, endpoint, params).get("message") or {}
    return item if normalize_doi(item.get("DOI")) == doi else None


def resolve(doi, external_id, get):
    if doi and (item := _by_doi(doi, get)):
        for url, license_url in _pdf_links(item):
            yield url, license_url, url


def publication(value, get):
    doi = normalize_doi(value)
    if not doi:
        return None
    item = _by_doi(doi, get)
    if not item:
        raise ValueError("Crossref не подтвердил DOI этой публикации.")
    return _records([item])[0]


def exact_title(title, get):
    """A URL slug is only a hint. Return one exact title for the user's confirmation."""
    def words(value):
        return re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", value).casefold())

    params = {"query.title": title, "rows": 10}
    if email := os.getenv("CROSSREF_MAILTO"):
        params["mailto"] = email
    expected = words(title)
    matches = {row["doi"]: row for row in _records(_works_with_retry(get, params)["items"])
               if row["doi"] and words(row["title"]) == expected}
    if len(matches) != 1:
        raise ValueError("По названию не удалось однозначно определить публикацию. Вставьте DOI со страницы статьи.")
    return next(iter(matches.values()))


def _query_params(source: dict, keyword: str, since: date, limit: int,
                  work_filters: tuple[str, ...] | None = None) -> dict:
    issn = issn_filter(source)
    if work_filters is None:
        work_filters = _JOURNAL if issn else _ARTICLES
    filters = ["until-pub-date:" + date.today().isoformat(), *work_filters]
    if since != date.min:
        filters.append("from-pub-date:" + since.isoformat())
    if issn:
        filters.append("issn:" + issn)
    params = {
        "query.bibliographic": keyword, "filter": ",".join(filters),
        "rows": max(1, min(limit, 1000)), "sort": "relevance",
        "select": ("DOI,title,abstract,published,published-online,published-print,issued,"
                   "URL,license,link,container-title,author"),
    }
    if email := os.getenv("CROSSREF_MAILTO"):
        params["mailto"] = email
    return params


def _records(items: list) -> list[Candidate]:
    rows = []
    for item in items:
        pdf, license_url = _crossref_pdf(item)
        authors = [
            " ".join(filter(None, (a.get("given"), a.get("family")))) or a.get("name")
            for a in item.get("author") or []
        ]
        rows.append(record(
            "crossref", title=(item.get("title") or [""])[0], doi=item.get("DOI"),
            abstract=item.get("abstract"), published=_crossref_date(item),
            url=item.get("URL"), pdf_url=pdf, license=license_url,
            venue=(item.get("container-title") or [""])[0], authors=authors, external_id=item.get("DOI"),
        ))
    return rows


def _message(get: Getter, params: dict) -> dict:
    result = _fetch_works(get, params)
    message = result.get("message") if isinstance(result, dict) else None
    if not isinstance(message, dict) or not isinstance(message.get("items"), list):
        raise ValueError("Crossref вернул ответ без списка публикаций.")
    return message


def search(source: dict, keyword: str, since: date, limit: int, get: Getter) -> list[Candidate]:
    return _records(_works_with_retry(get, _query_params(source, keyword, since, limit))["items"])


def _works_with_retry(get, params):
    return _retry_429(get, _message, params)


def _retry_429(get, request, *args):
    for attempt in range(3):
        try:
            return request(get, *args)
        except ValueError as error:
            if get is not get_bytes or str(error) != "api.crossref.org: HTTP 429" or attempt == 2:
                raise
            time.sleep(2 ** (attempt + 1))


def pages(source: dict, keyword: str, since: date, limit: int, get: Getter,
          *, work_filters: tuple[str, ...] | None = None) -> Iterator[list[Candidate]]:
    params = _query_params(source, keyword, since, limit, work_filters)
    params["cursor"] = "*"
    seen_cursors = {"*"}
    read = 0
    while True:
        message = _works_with_retry(get, params)
        items = message["items"]
        read += len(items)
        yield _records(items)
        if len(items) < params["rows"]:
            return
        cursor = message.get("next-cursor")
        total = message.get("total-results")
        if cursor is None and isinstance(total, int) and total <= read:
            return
        if not isinstance(cursor, str) or not cursor or cursor in seen_cursors:
            raise ValueError("Crossref не вернул новый курсор для следующей страницы.")
        seen_cursors.add(cursor)
        params["cursor"] = cursor
