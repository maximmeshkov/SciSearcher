"""Resolve publicly posted manuscripts from the Focus Microwaves publications catalogue."""
import re
import time
import unicodedata
from difflib import SequenceMatcher
from functools import lru_cache
from html.parser import HTMLParser
from io import BytesIO
from urllib.parse import urlsplit

from pypdf import PdfReader
from pypdf.errors import PdfReadError

from .common import web_url


SPEC = {
    "kind": "focus_microwaves",
    "label": "Focus Microwaves",
    "description": "Проверка публичных авторских PDF по названию статьи.",
    "mode": "copy",
    "fields": [],
}
_CATALOGUE = "https://focus-microwaves.com/publications/"


def _words(value):
    return " ".join(re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", value).casefold()))


class _Catalogue(HTMLParser):
    def __init__(self):
        super().__init__()
        self.entries = []
        self.url = ""
        self.title = None

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        classes = (attributes.get("class") or "").split()
        if tag == "a" and "js-document" in classes:
            url = web_url(attributes.get("href"), _CATALOGUE)
            parts = urlsplit(url)
            if (parts.scheme == "https" and parts.hostname in {"focus-microwaves.com", "www.focus-microwaves.com"}
                    and parts.path.startswith("/wp-content/uploads/") and parts.path.lower().endswith(".pdf")):
                self.url = url
        if tag == "p" and self.url and "document-title" in classes:
            self.title = []

    def handle_data(self, data):
        if self.title is not None:
            self.title.append(data)

    def handle_endtag(self, tag):
        if tag == "p" and self.title is not None:
            self.entries.append((_words(" ".join(self.title)), self.url))
            self.title = None
        if tag == "a":
            self.url = ""
            self.title = None


@lru_cache(maxsize=4)
def _entries(get, _hour):
    parser = _Catalogue()
    try:
        parser.feed(get(_CATALOGUE, 2 * 1024 * 1024, accept="text/html").decode("utf-8"))
        parser.close()
    except (OSError, ValueError) as error:
        return (), str(error)
    return tuple(parser.entries), ""


def resolve_copy(title, get, read_pdf):
    expected = _words(title)
    if len(expected) < 32:
        return None
    entries, error = _entries(get, int(time.time() // 3600))
    if error:
        raise ValueError(error)
    matches = []
    for advertised, url in entries:
        similarity = SequenceMatcher(None, advertised, expected).ratio()
        if similarity >= 0.975:
            matches.append((similarity, url))
    failure = None
    for _, url in sorted(matches, reverse=True)[:4]:
        try:
            pdf = read_pdf(url)
            first_page = _words(PdfReader(BytesIO(pdf)).pages[0].extract_text())
        except (OSError, ValueError, IndexError, PdfReadError) as error:
            failure = error
            continue
        # Catalogue labels can contain typos. Verify the complete title inside the actual document.
        if f" {expected} " in f" {first_page} ":
            return pdf, (url, "")
    if failure is not None:
        raise failure
    return None
