"""Define a journal preset backed by Crossref's ISSN search and cursor pagination."""

from . import crossref
from .common import ISSN_FIELD


def journal(kind, label, title, issn):
    spec = {"kind": kind, "label": label + " · Crossref", "mode": "search",
            "description": f"{title}. Метаданные Crossref. ISSN по умолчанию {issn}.",
            "fields": [dict(ISSN_FIELD, placeholder=issn)]}

    def pages(source, keyword, since, limit, get):
        selected = dict(source, issn=source.get("issn") or issn)
        for batch in crossref.pages(selected, keyword, since, limit, get):
            yield [dict(article, source=kind) for article in batch]

    def search(source, keyword, since, limit, get):
        return next(pages(source, keyword, since, limit, get))

    return spec, search, pages
