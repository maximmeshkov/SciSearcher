"""arXiv Atom search and per-record license lookup through OAI-PMH."""

import re
from datetime import date
from urllib.parse import urlencode, urlsplit
from xml.etree import ElementTree as ET

from .common import METADATA_LIMIT, RequestInterval, is_reusable_license, record

SPEC = {
    "kind": "arxiv", "label": "arXiv", "mode": "search", "fields": [],
    "description": "Препринты arXiv. Открытые копии по лицензии из записи arXiv.",
}

_QUERY = "https://export.arxiv.org/api/query"
_OAI = "https://oaipmh.arxiv.org/oai"
_ID = re.compile(r"(\d{4}\.\d{4,5}|[a-z][a-z.-]*/\d{7})(?:v\d+)?", re.I)
_request = RequestInterval(3.1)


def _xml(get, url, params):
    data = _request(get, url + "?" + urlencode(params), METADATA_LIMIT,
                    accept="application/atom+xml, application/xml, text/xml")
    return ET.fromstring(data)


def _record(entry):
    link = urlsplit(entry.findtext("{*}id", ""))
    match = _ID.fullmatch(link.path.removeprefix("/abs/"))
    if not match or link.hostname != "arxiv.org" or not link.path.startswith("/abs/"):
        raise ValueError("arXiv вернул запись без корректного идентификатора. Проверьте запрос.")
    arxiv_id = match[1]
    return record(
        "arxiv", external_id=arxiv_id, title=entry.findtext("{*}title"),
        abstract=entry.findtext("{*}summary"), doi=entry.findtext("{*}doi"),
        url="https://arxiv.org/abs/" + arxiv_id, published=entry.findtext("{*}published"),
        venue=entry.findtext("{*}journal_ref") or "arXiv",
        authors=[author.findtext("{*}name") for author in entry.findall("{*}author")],
        keywords=[category.get("term") for category in entry.findall("{*}category")],
    )


def pages(source, keyword, since, limit, get):
    phrase = keyword.replace('"', ' ').strip()
    query = f'all:"{phrase}"'
    if since != date.min:
        query += f" AND submittedDate:[{since:%Y%m%d}0000 TO {date.today():%Y%m%d}2359]"
    params = {"search_query": query, "max_results": min(limit, 1000), "sortBy": "submittedDate",
              "sortOrder": "descending"}
    start = 0
    while True:
        feed = _xml(get, _QUERY, dict(params, start=start))
        if feed.tag != "{http://www.w3.org/2005/Atom}feed":
            raise ValueError("arXiv не вернул ленту Atom.")
        entries = feed.findall("{*}entry")
        batch = [_record(entry) for entry in entries]
        total = feed.findtext("{*}totalResults", "")
        position = feed.findtext("{*}startIndex", "")
        if not total.isdecimal() or not position.isdecimal() or int(position) != start:
            raise ValueError("arXiv вернул некорректную страницу выдачи.")
        if not entries and start < int(total):
            raise ValueError("arXiv вернул пустую страницу до конца выдачи.")
        yield batch
        start += len(entries)
        if start >= int(total):
            return


def search(source, keyword, since, limit, get):
    return next(pages(source, keyword, since, limit, get))


def resolve(doi, external_id, get):
    if not _ID.fullmatch(external_id):
        return
    # The Atom feed has no dependable license. OAI-PMH supplies it per record.
    root = _xml(get, _OAI, {"verb": "GetRecord", "metadataPrefix": "arXiv",
                            "identifier": "oai:arXiv.org:" + external_id})
    error = root.find("{*}error")
    if error is not None:
        if error.get("code") == "idDoesNotExist":
            return
        raise ValueError("arXiv не вернул метаданные лицензии.")
    metadata = root.find(".//{*}metadata/{*}arXiv")
    if metadata is None or metadata.findtext("{*}id") != external_id:
        return
    license_url = metadata.findtext("{*}license", "")
    if is_reusable_license(license_url):
        pdf = "https://arxiv.org/pdf/" + external_id
        yield pdf, license_url, pdf
