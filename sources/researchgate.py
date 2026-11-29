"""Resolve a pasted ResearchGate publication by its title via Crossref."""
import re
from urllib.parse import unquote, urlsplit

from .browser import website
from .common import web_url
from .crossref import exact_title

SPEC = website("researchgate", "ResearchGate", "Открывает поиск публикаций. Ссылку на статью можно импортировать в библиотеку.",
               template="https://www.researchgate.net/search/publication?q={query}")


def publication(value, get):
    parts = urlsplit(web_url(value))
    if parts.hostname not in {"www.researchgate.net", "researchgate.net"}:
        return None
    match = re.fullmatch(r"/publication/[0-9]+_([^/]+)/?", parts.path)
    if not match:
        raise ValueError("Для импорта нужна ссылка ResearchGate с названием публикации или её DOI.")
    title = unquote(match[1]).replace("_", " ")
    paper = exact_title(title, get)
    paper["url"] = "https://www.researchgate.net" + parts.path.rstrip("/")
    return paper
