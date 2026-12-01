"""IEEE metadata via Xplore or the publisher's public Crossref deposits."""

from __future__ import annotations

import os
import re
from datetime import date
from urllib.parse import urlsplit

from . import crossref
from .common import ISSN_FIELD, fetch_json, issn_filter, normalize_doi, record, web_url
from .types import Candidate, Getter, SourceSpec


SPEC: SourceSpec = {
    "kind": "ieee",
    "label": "IEEE · Xplore / Crossref",
    "description": "С ключом IEEE_API_KEY используется Xplore. Без ключа поиск идёт по метаданным, "
                   "которые IEEE передал в Crossref, включая материалы конференций.",
    "mode": "search",
    "export_abstract": False,
    "fields": [ISSN_FIELD],
}


def _index_terms(item: dict) -> list[str]:
    index_terms = item.get("index_terms") or {}
    if not isinstance(index_terms, dict):
        return []
    keywords = []
    for name in ("author_terms", "ieee_terms"):
        group = index_terms.get(name)
        if isinstance(group, dict) and isinstance(group.get("terms"), list):
            keywords.extend(term for term in group["terms"] if isinstance(term, str))
    return keywords


def _record(item):
    return record(
        "ieee", title=item.get("title"), doi=item.get("doi"), abstract=item.get("abstract"),
        published=item.get("publication_date"), url=item.get("abstract_url"),
        venue=item.get("publication_title"), external_id=item.get("article_number"),
        authors=[a.get("full_name") for a in (item.get("authors") or {}).get("authors") or []],
        keywords=_index_terms(item),
    )


def pages(source: dict, keyword: str, since: date, limit: int, get: Getter):
    key = os.getenv("IEEE_API_KEY", "").strip()
    if not key:
        for batch in crossref.pages(source, keyword, since, limit, get, work_filters=("member:263",)):
            yield [dict(article, source="ieee") for article in batch]
        return
    size = min(limit, 200)
    params = {"apikey": key, "format": "json", "querytext": keyword, "end_year": date.today().year,
              "max_records": size, "sort_field": "article_number", "sort_order": "desc"}
    if since != date.min:
        params["start_year"] = since.year
    if issn := issn_filter(source):
        params["issn"] = issn.replace("-", "")
    offset = 1
    seen = set()
    while True:
        response = fetch_json(get, "https://ieeexploreapi.ieee.org/api/v1/search/articles",
                              dict(params, start_record=offset))
        total = str(response.get("total_records", ""))
        articles = response.get("articles", [])
        if (not total.isdecimal() or not isinstance(articles, list) or len(articles) > size
                or any(not isinstance(item, dict) for item in articles)
                or response.get("error") or response.get("errors")):
            raise ValueError("IEEE Xplore вернул некорректный ответ на запрос метаданных.")
        total = int(total)
        if not articles:
            if offset <= total:
                raise ValueError("IEEE Xplore вернул пустую страницу до конца выдачи.")
            yield []
            return
        batch = []
        for item in articles:
            paper = _record(item)
            identity = paper["external_id"] or paper["doi"] or paper["url"]
            if not identity:
                raise ValueError("IEEE Xplore вернул публикацию без идентификатора.")
            if identity not in seen:
                seen.add(identity)
                batch.append(paper)
        if not batch:
            raise ValueError("IEEE Xplore повторил страницу выдачи.")
        yield batch
        offset += len(articles)
        if offset > total:
            if len(seen) < total:
                raise ValueError("IEEE Xplore вернул дубли вместо части результатов.")
            return


def search(source: dict, keyword: str, since: date, limit: int, get: Getter) -> list[Candidate]:
    return next(pages(source, keyword, since, limit, get), [])


_ARTICLE_NUMBER = re.compile(r"(\d+)\.pdf\?arnumber=(\d+)", re.IGNORECASE)


def resolve(doi, external_id, get):
    """Yield the IEEE download endpoint for a DOI whose Crossref record points at an
    ielx PDF link. The endpoint streams the full text for open copies and, through its
    redirect chain, for subscription copies as well."""
    if not doi:
        return
    item = crossref._by_doi(normalize_doi(doi), get)
    if not item:
        return
    for link in item.get("link") or []:
        url = web_url(link.get("URL"))
        match = _ARTICLE_NUMBER.search(urlsplit(url).path + "?" + urlsplit(url).query)
        if match and (number := match.group(2)):
            endpoint = f"https://ieeexplore.ieee.org/stampPDF/getPDF.jsp?tp=&arnumber={number}&ref="
            yield endpoint, "", endpoint
