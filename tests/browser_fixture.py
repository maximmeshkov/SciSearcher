"""Serve the real app with reproducible provider responses for the browser test."""
import json
import tempfile
import threading
import time
from functools import partial
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

from app import Catalog, Indexer, make_server
from sources import fetch_pages
from test_workflow import pdf_sample


DOI = "10.1000/rf-load-pull"
PDF = "https://publisher.example/load-pull.pdf"
WORK = {
    "DOI": DOI, "title": ["GaN load-pull measurement with an open PDF"],
    "URL": f"https://doi.org/{DOI}", "container-title": ["RF Letters"],
    "issued": {"date-parts": [[2026, 1, 1]]},
}


def provider(url, _limit, *, accept):
    parts = urlsplit(url)
    if parts.hostname == "api.crossref.org":
        if parts.path == "/works":
            phrases = parse_qs(parts.query).get("query.bibliographic", [])
            if phrases == ["Scope test 0"]:
                time.sleep(10)
            records = [WORK] if phrases == ["load-pull"] else []
            return json.dumps({"message": {"items": records, "total-results": len(records)}}).encode()
        if parts.path == f"/works/{DOI}":
            record = WORK | {
                "license": [{"URL": "https://creativecommons.org/licenses/by/4.0/",
                             "content-version": "vor", "start": {"date-time": "2000-01-01T00:00:00Z"}}],
                "link": [{"URL": PDF, "content-type": "application/pdf", "content-version": "vor"}],
            }
            return json.dumps({"message": record}).encode()
    if url == PDF and accept == "application/pdf":
        return pdf_sample()
    # The sample has no records in external catalogs besides its DOI registry.
    raise ValueError(f"{parts.hostname}: HTTP 404")


def main():
    with tempfile.TemporaryDirectory() as folder:
        catalog = Catalog(Path(folder) / "catalog.sqlite3")
        indexer = Indexer(catalog, search=partial(fetch_pages, get=provider), download=provider)
        worker = threading.Thread(target=indexer.supervise, daemon=True)
        worker.start()
        threading.Thread(target=indexer.discovery.run, daemon=True).start()
        models = {"data": [{"id": "embed-fixture"}, {"id": "chat-fixture"}, {"id": "mineru-fixture"},
                           *({"id": f"other-{index}"} for index in range(5))]}
        with patch("rag.http_json", return_value=models):
            with make_server("0.0.0.0", 8080, indexer, worker=worker) as server:
                server.serve_forever()


if __name__ == "__main__":
    main()
