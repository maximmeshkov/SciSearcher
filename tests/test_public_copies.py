import gzip
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from app import Indexer, library_config, standardized
from catalog import Catalog
from sources.net import get_bytes
from test_workflow import pdf_sample


CATALOG = "https://focus-microwaves.com/publications/"
COPY = "https://focus-microwaves.com/wp-content/uploads/2024/06/An-amplifier.pdf"
WRONG_COPY = "https://focus-microwaves.com/wp-content/uploads/2024/06/Another-amplifier.pdf"
TITLE = "Envelope Load-Pull Characterization of a Broadband Class F Amplifier"


class PublicCopiesTest(unittest.TestCase):
    def test_automatic_queue_tries_public_copy_after_truncated_pdf(self):
        direct = "https://publisher.example.org/paper.pdf"
        good = pdf_sample(TITLE + ". Calibrated with a sliding tuner.")
        requests = []

        def download(url, _limit, *, accept):
            requests.append(url)
            if url == direct:
                return good[:100]
            if url == CATALOG:
                return (f'<a class="js-document" href="{COPY}">'
                        f'<p class="document-title">{TITLE}</p></a>').encode()
            if url == COPY:
                return good
            raise ValueError("HTTP 404")

        with tempfile.TemporaryDirectory() as work:
            catalog = Catalog(Path(work) / "catalog.sqlite3")
            library = catalog.save_library(library_config({
                "name": "Load-pull", "keywords": ["load-pull"], "sources": [{"kind": "crossref"}],
                "enabled": True, "download_open_access": True,
            }))["id"]
            article, _ = catalog.add_article(library, standardized({
                "title": TITLE, "doi": "10.1109/example.1234", "pdf_url": direct,
            }, {"kind": "crossref"}))
            indexer = Indexer(catalog, download=download)
            self.assertTrue(indexer.discovery.run_once())  # no explicit request to fetch the PDF
            self.assertIn(COPY, requests)
            self.assertIn(TITLE, catalog.article(article)["body"])
            self.assertIn("sliding tuner", catalog.article(article)["body"])
            digest = catalog.attachment(article, "pdf")
            self.assertEqual(catalog.files.path(digest).read_bytes(), good)
            self.assertEqual(catalog.article(article)["pdf_url"], COPY)

    def test_catalogue_fallback_verifies_pdf_identity_and_attaches_full_text(self):
        def card(url, title):
            return f'<a class="category-item js-document" href="{url}"><div><p class="document-title text">{title}</p></div></a>'

        index = (card(WRONG_COPY, TITLE) + card(COPY, TITLE + "r")).encode()
        wrong_pdf, correct_pdf = pdf_sample("A different study"), pdf_sample(TITLE)
        calls = []

        def download(url, _limit, *, accept):
            calls.append(url)
            if url == CATALOG:
                return index
            if url == WRONG_COPY:
                return wrong_pdf
            if url == COPY:
                return correct_pdf
            raise ValueError("HTTP 404")

        with tempfile.TemporaryDirectory() as work:
            catalog = Catalog(Path(work) / "catalog.sqlite3")
            library = catalog.save_library(library_config({
                "name": "Load-pull", "keywords": ["load-pull"], "sources": [{"kind": "crossref"}],
            }))["id"]
            article, _ = catalog.add_article(library, standardized(
                {"title": TITLE, "doi": "10.1109/example.1234"}, {"kind": "crossref"}))
            indexer = Indexer(catalog, download=download)
            self.assertTrue(indexer.discovery.run_once())
            result = catalog.article(article)
            self.assertIn(TITLE, result["body"])
            self.assertEqual(result["pdf_url"], COPY)
            self.assertEqual(result["license"], "")
            self.assertEqual(calls.count(CATALOG), 1)
            self.assertIn(WRONG_COPY, calls)
            digest = catalog.attachment(article, "pdf")
            self.assertEqual(catalog.files.path(digest).read_bytes(), correct_pdf)

    def test_profiled_download_sends_browser_navigation_headers(self):
        reply = Mock(status=200)
        reply.__enter__ = Mock(return_value=reply)
        reply.__exit__ = Mock(return_value=False)
        reply.getheader.side_effect = lambda key, default=None: default
        reply.read1.side_effect = [b"", b""]
        with (patch("sources.net._open_public"), patch("sources.net._TLS"),
              patch("sources.net.http.client.HTTPConnection") as connection):
            connection.return_value.getresponse.return_value = reply
            self.assertEqual(get_bytes("https://ieeexplore.ieee.org/document/42", 100), b"")
        headers = connection.return_value.request.call_args.kwargs["headers"]
        for name, value in (("Sec-Fetch-Dest", "document"), ("Sec-Fetch-Mode", "navigate"),
                            ("Sec-Fetch-Site", "none"), ("Upgrade-Insecure-Requests", "1"),
                            ("Accept-Language", "en-US,en;q=0.9")):
            self.assertEqual(headers.get(name), value)
        self.assertIn("Chrome/", headers["User-Agent"])

    def test_plain_api_download_keeps_no_browser_navigation_headers(self):
        reply = Mock(status=200)
        reply.__enter__ = Mock(return_value=reply)
        reply.__exit__ = Mock(return_value=False)
        reply.getheader.side_effect = lambda key, default=None: default
        reply.read1.side_effect = [b"", b""]
        with (patch("sources.net._open_public"), patch("sources.net._TLS"),
              patch("sources.net.http.client.HTTPConnection") as connection):
            connection.return_value.getresponse.return_value = reply
            get_bytes("https://api.openalex.org/works/42", 100)
        headers = connection.return_value.request.call_args.kwargs["headers"]
        self.assertNotIn("Sec-Fetch-Dest", headers)
        self.assertNotIn("Upgrade-Insecure-Requests", headers)

    def test_gzip_response_uses_the_decompressed_byte_limit(self):
        data = b"public catalogue " * 100
        blob = gzip.compress(data)
        for limit in (len(data), len(data) - 1):
            with self.subTest(limit=limit):
                reply = Mock(status=200)
                reply.__enter__ = Mock(return_value=reply)
                reply.__exit__ = Mock(return_value=False)
                reply.getheader.side_effect = lambda key, default=None: {
                    "Content-Length": str(len(blob)), "Content-Encoding": "gzip"
                }.get(key, default)
                reply.read1.side_effect = [blob, b""]
                with (patch("sources.net._open_public"), patch("sources.net._TLS"),
                      patch("sources.net.http.client.HTTPConnection") as connection):
                    connection.return_value.getresponse.return_value = reply
                    if limit == len(data):
                        self.assertEqual(get_bytes(CATALOG, limit), data)
                    else:
                        with self.assertRaisesRegex(ValueError, "превышает"):
                            get_bytes(CATALOG, limit)
