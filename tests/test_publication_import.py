import json
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request, urlopen

from app import Catalog, Indexer, library_config, make_server
from sources import lookup_publication, source_specs


TITLE = "Paralleling of LLC Resonant Converters using Frequency Controlled Current Balancing"
DOI = "10.1109/pesc.2008.4592073"
URL = "https://www.researchgate.net/publication/224323693_" + TITLE.replace(" ", "_")
WORK = {"title": [TITLE], "DOI": DOI, "URL": "https://doi.org/" + DOI,
        "published": {"date-parts": [[2008]]}}


class PublicationImportTest(unittest.TestCase):
    def test_browser_sources_round_trip_and_stay_out_of_the_scheduler(self):
        sources = [{"kind": "google_scholar"}, {"kind": "libgen"}]
        data = library_config({"name": "Sites", "keywords": ["load-pull"], "sources": sources})
        self.assertEqual(data["sources"], [])
        self.assertEqual(library_config(data)["browser_sources"], sources)
        with tempfile.TemporaryDirectory() as folder:
            db = Catalog(Path(folder) / "catalog.sqlite3")
            db.save_library(data)
            self.assertIsNone(db.claim())
        with self.assertRaises(ValueError):
            library_config({"name": "Sites", "sources": [{"kind": "sci_hub", "url": "https://{query}.example/"}]})
        config = library_config({"name": "By DOI", "sources": [{"kind": "sci_hub", "url": "https://example.org/{query}"}]})
        self.assertEqual(config["browser_sources"][0]["kind"], "sci_hub")

    def test_each_browser_lookup_has_a_default_site_and_survives_saving(self):
        sites = {"libgen": "libgen.bz", "researchgate": "www.researchgate.net",
                 "ieeexplore": "ieeexplore.ieee.org", "google_scholar": "scholar.google.com",
                 "sci_hub": "sci-hub.ru"}
        specs = {item["kind"]: item for item in source_specs() if item["mode"] == "browser"}
        self.assertEqual(set(specs), set(sites))
        for kind, host in sites.items():
            with self.subTest(kind=kind):
                spec = specs[kind]
                self.assertEqual(urlsplit(spec["template"]).hostname, host)
                self.assertEqual(spec["template"].count("{query}"), 1)
                data = library_config({"name": "Sites", "keywords": [] if kind == "sci_hub" else ["load-pull"],
                                       "sources": [{"kind": kind}]})
                self.assertEqual(data["sources"], [])
                self.assertEqual(library_config(data)["browser_sources"], [{"kind": kind}])

    def test_researchgate_requires_a_unique_exact_title(self):
        for items in ([dict(WORK, title=["Paralleling of LLC Resonant Converters"])],
                      [WORK, dict(WORK, DOI="10.1234/other")]):
            with self.subTest(items=items), self.assertRaisesRegex(ValueError, "однозначно"):
                lookup_publication(URL, lambda *a, **kw: json.dumps({"message": {"items": items}}).encode())
        def no_network(*args, **kwargs):
            self.fail("Unknown URLs must never be fetched")
        with self.assertRaises(ValueError):
            lookup_publication("https://not-researchgate.example/publication/1_load_pull", no_network)

    def test_confirm_import_over_http_and_deduplicate_by_doi(self):
        def get(url, limit, **kwargs):
            parts = urlsplit(url)
            self.assertEqual(parts.hostname, "api.crossref.org")
            if parts.path == "/works":
                self.assertEqual(parse_qs(parts.query)["query.title"], [TITLE])
                return json.dumps({"message":{"items":[WORK]}}).encode()
            self.assertEqual(parts.path, "/works/" + DOI)
            return json.dumps({"message": WORK}).encode()

        with tempfile.TemporaryDirectory() as folder:
            catalog = Catalog(Path(folder) / "catalog.sqlite3")
            library = catalog.save_library(library_config({"name": "LLC", "enabled": False}))
            server = make_server("127.0.0.1", 0, Indexer(catalog, download=get))
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            self.addCleanup(server.server_close)
            self.addCleanup(thread.join)
            self.addCleanup(server.shutdown)
            endpoint = f"http://127.0.0.1:{server.server_port}/api/libraries/{library['id']}/publication"
            def post(payload):
                request = Request(endpoint, data=json.dumps(payload).encode(), headers={"Content-Type":"application/json"})
                try:
                    response = urlopen(request, timeout=4)
                except HTTPError as error:
                    response = error
                with response:
                    return response.status, json.load(response)
            status, preview = post({"url": URL})
            self.assertEqual((status, preview["doi"], preview["url"], preview["source"]), (200, DOI, URL, "crossref"))
            self.assertEqual(post({"url": URL, "confirm_doi": "10.1234/wrong"})[0], 409)
            self.assertEqual(catalog.libraries()[0]["article_count"], 0)
            status, first = post({"url": URL, "confirm_doi": DOI})
            self.assertEqual((status, first["added"]), (201, True))
            with catalog.connection() as db:
                self.assertEqual(db.execute("SELECT status FROM discovery WHERE article_id=?",
                                            (first["article_id"],)).fetchone()[0], "queued")
            status, duplicate = post({"url": "https://doi.org/" + DOI, "confirm_doi": DOI})
            self.assertEqual((status, duplicate["article_id"], duplicate["added"]), (200, first["article_id"], False))
            self.assertEqual(catalog.libraries()[0]["article_count"], 1)
