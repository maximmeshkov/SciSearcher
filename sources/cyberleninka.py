"""Harvest CyberLeninka's OAI-PMH Dublin Core feed, one journal or time range at a time."""

from __future__ import annotations

from datetime import date
from urllib.parse import urlencode, urlsplit
from xml.etree import ElementTree as ET

from .common import METADATA_LIMIT, is_reusable_license, normalize_doi, record, web_url
from .net import retry_metadata
from .types import Getter, SourceSpec


SPEC: SourceSpec = {
    "kind": "cyberleninka", "label": "КиберЛенинка", "mode": "feed",
    "description": "Лента OAI-PMH. Ключевые фразы проверяются по метаданным. Коды журналов доступны на https://cyberleninka.ru/oai?verb=ListSets. Без кода полный архив обходит весь репозиторий.",
    "fields": [{"key": "set", "label": "Коллекция OAI (setSpec)", "type": "text",
                "required": False, "max_length": 200, "placeholder": "journal_12315"}],
}

_ENDPOINT = "https://cyberleninka.ru/oai"
_OAI = "{http://www.openarchives.org/OAI/2.0/}"
_DC = "{http://purl.org/dc/elements/1.1/}"


def _paper(entry, selected):
    header = entry.find(_OAI + "header")
    metadata = entry.find(_OAI + "metadata")
    if header is None or header.get("status") == "deleted" or metadata is None:
        return None
    if selected and selected not in [node.text for node in header.findall(_OAI + "setSpec")]:
        raise ValueError("КиберЛенинка вернула запись вне выбранной коллекции OAI.")
    fields = {}
    for node in metadata.iter():
        if node.tag.startswith(_DC) and node.text:
            fields.setdefault(node.tag[len(_DC):], []).append(node.text.strip())
    if not fields.get("title"):
        return None
    external = header.findtext(_OAI + "identifier") or ""
    ids = fields.get("identifier", [])
    urls = [url for value in ids if (url := web_url(value))]
    license_url = next(filter(is_reusable_license, fields.get("rights", [])), "")
    pdf = next((url for url in urls if urlsplit(url).path.endswith((".pdf", "/pdf"))), "")
    landing = next((url for url in urls if url != pdf), "") or web_url(external)
    return record(
        SPEC["kind"], title=fields["title"][0], external_id=external, url=landing,
        doi=next(filter(None, map(normalize_doi, ids)), ""),
        abstract=" ".join(fields.get("description", [])), authors=fields.get("creator", []),
        keywords=fields.get("subject", []), published=next(iter(fields.get("date", [])), ""),
        venue=next(iter(fields.get("source", [])), ""),
        pdf_url=pdf if license_url else "", license=license_url,
    )


def pages(source, _keyword: str, since: date, limit: int, get: Getter):
    params = {"verb": "ListRecords", "metadataPrefix": "oai_dc"}
    if since != date.min:
        params["from"] = since.isoformat() + "T00:00:00Z"
    selected = source.get("set")
    if selected:
        params["set"] = selected
    seen = set()
    while True:
        payload = retry_metadata(get, _ENDPOINT + "?" + urlencode(params), METADATA_LIMIT,
                                 accept="application/xml, text/xml")
        if b"<!DOCTYPE" in payload.replace(b"\0", b"").upper():
            raise ValueError("Объявления DOCTYPE в ленте OAI запрещены.")
        root = ET.fromstring(payload)
        error = root.find(_OAI + "error")
        if error is not None:
            if error.get("code") == "noRecordsMatch":
                return
            raise ValueError(f"КиберЛенинка отклонила запрос OAI ({error.get('code')}).")
        batch = root.find(_OAI + "ListRecords")
        if root.tag != _OAI + "OAI-PMH" or batch is None:
            raise ValueError("КиберЛенинка не вернула список записей OAI.")
        rows = [paper for entry in batch.findall(_OAI + "record") if (paper := _paper(entry, selected))]
        for start in range(0, len(rows), limit):
            yield rows[start:start + limit]
        token = (batch.findtext(_OAI + "resumptionToken") or "").strip()
        if not token:
            return
        if token in seen:
            raise ValueError("КиберЛенинка повторила токен страницы OAI.")
        seen.add(token)
        params = {"verb": "ListRecords", "resumptionToken": token}
        # CyberLeninka resumes the global feed unless set is repeated with its token.
        if selected:
            params["set"] = selected


def search(source, keyword: str, since: date, limit: int, get: Getter):
    return next(pages(source, keyword, since, limit, get), [])
