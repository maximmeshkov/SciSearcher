"""Keyword and full-archive search through the Semantic Scholar Academic Graph API."""

from __future__ import annotations

import os
from datetime import date
from functools import partial

from .common import RequestInterval, fetch_json, record
from .types import Getter, SourceSpec, SourceUnavailable


SPEC: SourceSpec = {
    "kind": "semantic_scholar", "label": "Semantic Scholar", "mode": "search",
    "description": "Академический граф Semantic Scholar. Ключ SEMANTIC_SCHOLAR_API_KEY передаётся через HTTPS.",
    "fields": [],
}

_ENDPOINT = "https://api.semanticscholar.org/graph/v1/paper/search/bulk"
_FIELDS = "title,authors,abstract,externalIds,publicationDate,venue,url,openAccessPdf"
_request = RequestInterval(1.05)


def _paper(item):
    ids = item.get("externalIds") or {}
    pdf = item.get("openAccessPdf") or {}
    license_name = (pdf.get("license") or "").upper()
    return record(
        SPEC["kind"], title=item.get("title"), doi=ids.get("DOI"), url=item.get("url"),
        published=item.get("publicationDate"), venue=item.get("venue"), abstract=item.get("abstract"),
        authors=[author.get("name") for author in item.get("authors") or []],
        external_id=item.get("paperId"), license=license_name,
        pdf_url=pdf.get("url") if license_name in ("CCBY", "CC0") else "",
    )


def pages(source, keyword: str, since: date, limit: int, get: Getter):
    # Library keywords are literal phrases. Unquoted '-' has boolean meaning in bulk search.
    phrase = keyword.replace("\\", "\\\\").replace('"', '\\"')
    params = {"query": f'"{phrase}"', "fields": _FIELDS}
    if since != date.min:
        params["publicationDateOrYear"] = since.isoformat() + ":"
    key = os.getenv("SEMANTIC_SCHOLAR_API_KEY", "").strip()
    request = partial(get, api_key=key) if key else get
    seen = set()
    while True:
        try:
            response = _request(fetch_json, request, _ENDPOINT, params)
        except ValueError as error:
            if str(error) in {f"api.semanticscholar.org: HTTP {status}" for status in (401, 403, 429)}:
                hint = "" if key else " Для именного доступа предусмотрен SEMANTIC_SCHOLAR_API_KEY."
                raise SourceUnavailable(f"{error}.{hint}") from error
            raise
        items = response.get("data")
        if not isinstance(items, list):
            raise ValueError("Semantic Scholar не вернул список публикаций.")
        # Bulk returns up to 1000 papers regardless of the caller's requested page size.
        for start in range(0, len(items), limit):
            yield [_paper(item) for item in items[start:start + limit] if item.get("title")]
        token = response.get("token")
        if token is None:
            return
        if not isinstance(token, str) or not token or token in seen:
            raise ValueError("Semantic Scholar вернул некорректный токен следующей страницы.")
        seen.add(token)
        params["token"] = token


def search(source, keyword: str, since: date, limit: int, get: Getter):
    return next(pages(source, keyword, since, limit, get), [])
