"""PubMed metadata from NCBI ESearch and EFetch."""

import re
from calendar import month_abbr
from datetime import date
from urllib.parse import urlencode, urlsplit
from xml.etree import ElementTree as ET

from .common import ISSN_FIELD, METADATA_LIMIT, RequestInterval, fetch_json, issn_filter, normalize_doi, record
from .net import retry_metadata


SPEC = {
    "kind": "pubmed", "label": "PubMed", "mode": "search", "fields": [ISSN_FIELD],
    "description": "Статьи PubMed через NCBI E-utilities. Поиск по теме и ISSN журнала.",
}

_BASE = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/"
_ID_CONVERTER = "https://www.ncbi.nlm.nih.gov/pmc/utils/idconv/v1.0/"
_PMC_BUCKET = "pmc-oa-opendata"
_PMC_ARCHIVE = f"https://{_PMC_BUCKET}.s3.amazonaws.com"
_request = RequestInterval(0.35)
_MONTHS = {month.lower(): i for i, month in enumerate(month_abbr) if month}


def _text(element):
    return "" if element is None else "".join(element.itertext()).strip()


def _date(parent):
    if parent is None:
        return ""
    year = parent.findtext("Year", "")
    month = parent.findtext("Month", "")
    if not year:
        match = re.search(r"(\d{4})(?:\s+([A-Za-z]{3}))?", parent.findtext("MedlineDate", ""))
        if not match:
            return ""
        year, month = match[1], match[2] or ""
    number = int(month) if month.isdecimal() else _MONTHS.get(month[:3].lower(), 1)
    try:
        return date(int(year), number, int(parent.findtext("Day") or 1)).isoformat()
    except ValueError:
        return ""


def _record(entry):
    citation = entry.find("MedlineCitation")
    if citation is None:
        article = entry.find("BookDocument")
        if article is None:
            raise ValueError("PubMed не вернул запись статьи или книги.")
        pmid = article.findtext("PMID")
        title = _text(article.find("ArticleTitle")) or _text(article.find("Book/BookTitle"))
        venue = _text(article.find("Book/BookTitle"))
        published = _date(article.find("Book/PubDate"))
    else:
        article = citation.find("Article")
        if article is None:
            raise ValueError("PubMed не вернул метаданные статьи.")
        pmid = citation.findtext("PMID")
        title = _text(article.find("ArticleTitle")) or _text(article.find("VernacularTitle"))
        venue = _text(article.find("Journal/Title"))
        published = _date(article.find("ArticleDate")) or _date(article.find("Journal/JournalIssue/PubDate"))
    if not pmid or not pmid.isdecimal():
        raise ValueError("PubMed вернул запись без PMID.")
    authors = [" ".join(filter(None, (a.findtext("ForeName") or a.findtext("Initials"), a.findtext("LastName"))))
               or a.findtext("CollectiveName") for a in article.findall("AuthorList/Author")]
    doi = (entry.findtext("PubmedData/ArticleIdList/ArticleId[@IdType='doi']")
           or entry.findtext("BookDocument/ArticleIdList/ArticleId[@IdType='doi']")
           or entry.findtext("PubmedBookData/ArticleIdList/ArticleId[@IdType='doi']")
           or article.findtext("ELocationID[@EIdType='doi']"))
    return record("pubmed", external_id=pmid, title=title, published=published, venue=venue, doi=doi,
                  url=f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/", authors=authors,
                  abstract=" ".join(_text(p) for p in article.findall("Abstract/AbstractText")),
                  keywords=[_text(k) for k in entry.findall("./MedlineCitation/KeywordList/Keyword")])


# NCBI rejects a PubMed EFetch retstart >= 9999. UID ranges are inclusive.
_HISTORY_LIMIT = 9999


def _histories(get, params):
    """Split large searches into disjoint PMID ranges before using their history tokens."""
    ranges = [(1, None)]
    expected = None
    recovered = 0
    while ranges:
        low, high = ranges.pop()
        term = params["term"]
        if high is not None:
            term = f"({term}) AND {low}:{high}[uid]"
        elif low > 1:
            term = f"({term}) NOT 1:{low - 1}[uid]"
        data = retry_metadata(_request, fetch_json, get, _BASE + "esearch.fcgi", dict(params, term=term))
        result = data.get("esearchresult") or {}
        count = str(result.get("count", ""))
        if not count.isdecimal() or result.get("ERROR"):
            raise ValueError("PubMed вернул ошибку поиска.")
        total = int(count)
        if expected is None:
            expected = total
        if not total:
            continue
        if total <= _HISTORY_LIMIT:
            if not result.get("webenv") or not result.get("querykey"):
                raise ValueError("PubMed не вернул идентификатор набора результатов.")
            recovered += total
            yield low, high, total, result["webenv"], result["querykey"]
            continue
        if high is None:
            # A PMID sampled from this query picks a useful split without assuming a maximum UID.
            sample = result.get("idlist") or []
            if not sample or not str(sample[0]).isdecimal() or int(sample[0]) < low:
                raise ValueError("PubMed не вернул PMID для разбиения большой выдачи.")
            mid = max(low + _HISTORY_LIMIT - 1, (low + int(sample[0])) // 2)
        else:
            if total > high - low + 1:
                raise ValueError(f"PubMed вернул {total} записей для неделимого диапазона PMID {low}–{high}.")
            mid = (low + high) // 2
        ranges.extend(((mid + 1, high), (low, mid)))
    if recovered != expected:
        raise ValueError(f"При разбиении PubMed ожидалось {expected} записей, найдено {recovered}.")


def pages(source, keyword, since, limit, get):
    term = keyword
    if issn := issn_filter(source):
        term = f'({term}) AND "{issn}"[journal]'
    params = {"db": "pubmed", "term": term, "retmode": "json", "usehistory": "y", "retmax": 1,
              "tool": "SciSearcher", "sort": "pub_date"}
    if since != date.min:
        params.update(datetype="pdat", mindate=since.isoformat().replace("-", "/"),
                      maxdate=date.today().isoformat().replace("-", "/"))
    found = False
    for low, high, total, history, key in _histories(get, params):
        fetch = {"db": "pubmed", "tool": "SciSearcher", "retmode": "xml", "WebEnv": history, "query_key": key}
        seen = set()
        while len(seen) < total:
            size = min(limit, 100, total - len(seen))
            url = _BASE + "efetch.fcgi?" + urlencode(dict(fetch, retstart=len(seen), retmax=size))
            payload = retry_metadata(_request, get, url, METADATA_LIMIT, accept="application/xml, text/xml")
            root = ET.fromstring(payload)
            if root.tag != "PubmedArticleSet" or root.find("ERROR") is not None:
                raise ValueError("PubMed не вернул страницу публикаций.")
            articles = [_record(entry) for entry in root if entry.tag in {"PubmedArticle", "PubmedBookArticle"}]
            ids = {int(article["external_id"]) for article in articles}
            if len(ids) != size or ids & seen or len(articles) != size:
                raise ValueError("PubMed вернул неполную или повторную страницу запрошенного набора.")
            if min(ids) < low or (high is not None and max(ids) > high):
                raise ValueError("PubMed вернул PMID за пределами запрошенного диапазона.")
            seen.update(ids)
            found = True
            yield articles
    if not found:
        yield []


def search(source, keyword, since, limit, get):
    return next(pages(source, keyword, since, limit, get))


def resolve(doi, external_id, get):
    """Check the open-access archive for a known PMID."""
    if not re.fullmatch(r"[0-9]{1,12}", external_id):
        return
    params = {"ids": external_id, "idtype": "pmid", "versions": "yes", "format": "json", "tool": "SciSearcher"}
    response = retry_metadata(_request, fetch_json, get, _ID_CONVERTER, params)
    for publication in response.get("records") or []:
        pmcid = publication.get("pmcid") or ""
        if str(publication.get("pmid")) != external_id or not re.fullmatch(r"PMC[0-9]+", pmcid):
            continue
        if doi and normalize_doi(publication.get("doi")) != doi:
            continue
        versions = publication.get("versions") or []
        for version in sorted(versions, key=lambda item: not item.get("current")):
            accession = version.get("pmcid") or ""
            if not re.fullmatch(re.escape(pmcid) + r"\.[0-9]+", accession):
                continue
            try:
                info = retry_metadata(fetch_json, get, f"{_PMC_ARCHIVE}/metadata/{accession}.json", {})
            except ValueError as error:
                if str(error) == f"{_PMC_BUCKET}.s3.amazonaws.com: HTTP 404":
                    continue
                raise
            if (info.get("is_pmc_openaccess") is not True or info.get("pmcid") != pmcid
                    or str(info.get("pmid")) != external_id or (doi and normalize_doi(info.get("doi")) != doi)):
                continue
            license_code = info.get("license_code")
            if license_code not in ("CC BY", "CC0"):
                continue
            pdf = urlsplit(info.get("pdf_url") or "")
            if pdf.scheme == "s3" and pdf.netloc == _PMC_BUCKET and pdf.path == f"/{accession}/{accession}.pdf":
                url = _PMC_ARCHIVE + pdf.path + (f"?{pdf.query}" if pdf.query else "")
                yield url, license_code, f"https://pmc.ncbi.nlm.nih.gov/articles/{pmcid}/"
