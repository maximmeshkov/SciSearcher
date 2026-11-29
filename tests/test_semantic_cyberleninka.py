import json
import unittest
from datetime import date
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlsplit

from sources import cyberleninka, semantic_scholar
from sources.net import get_bytes
from sources.types import SourceUnavailable


def oai(batch):
    return (f'<OAI-PMH xmlns="http://www.openarchives.org/OAI/2.0/" '
            f'xmlns:dc="http://purl.org/dc/elements/1.1/">{batch}</OAI-PMH>').encode()


def entry(identifier, metadata, collection="journal_12315"):
    return (f'<record><header><identifier>{identifier}</identifier><setSpec>{collection}</setSpec></header>'
            f'<metadata><dc:dc>{metadata}</dc:dc></metadata></record>')


class SemanticScholarTest(unittest.TestCase):
    def test_bulk_paging_exact_phrase_and_open_pdf(self):
        seen = []
        item = {"paperId": "a", "title": "Load-pull", "externalIds": {"DOI": "10.1234/paper"},
                "authors": [{"name": "A. Writer"}], "publicationDate": "2021-02-03",
                "url": "https://www.semanticscholar.org/paper/a", "venue": "RF",
                "openAccessPdf": {"license": "CCBY", "url": "https://publisher.org/a.pdf"}}
        def get(url, limit, *, accept, api_key):
            self.assertEqual("test-secret", api_key)
            self.assertNotIn(api_key, url)
            self.assertEqual("/graph/v1/paper/search/bulk", urlsplit(url).path)
            params = parse_qs(urlsplit(url).query)
            seen.append(params)
            if "token" not in params:
                return json.dumps({"data": [item, dict(item,openAccessPdf=None)], "token": "page+2"}).encode()
            return b'{"data":[{"paperId":"c","title":"Closed","openAccessPdf":{"url":"https://example.org/unknown"}}]}'
        with patch.dict("os.environ", {"SEMANTIC_SCHOLAR_API_KEY":"test-secret"}):
            results = list(semantic_scholar.pages({}, "load-pull", date(2021,1,1), 1, get))
        self.assertEqual([1, 1, 1], list(map(len, results)))
        row = results[0][0]
        self.assertEqual(("10.1234/paper", ["A. Writer"], "2021-02-03", "https://publisher.org/a.pdf"),
                         (row["doi"], row["authors"], row["published"], row["pdf_url"]))
        self.assertEqual(["", ""], [results[i][0]["pdf_url"] for i in (1, 2)])
        self.assertEqual(['"load-pull"'], seen[0]["query"])
        self.assertEqual(["2021-01-01:"], seen[0]["publicationDateOrYear"])
        self.assertEqual(["page+2"], seen[1]["token"])

    def test_anonymous_error_and_repeating_cursor_are_visible(self):
        with patch.dict("os.environ", {"SEMANTIC_SCHOLAR_API_KEY":""}):
            def denied(url, limit, *, accept):
                raise ValueError("api.semanticscholar.org: HTTP 403")
            with self.assertRaisesRegex(SourceUnavailable, "403"):
                semantic_scholar.search({}, "load-pull", date.min, 10, denied)
            with self.assertRaisesRegex(ValueError, "токен"):
                list(semantic_scholar.pages({}, "load-pull", date.min, 10,
                     lambda url, limit, *, accept: b'{"data":[],"token":"same"}'))

    def test_key_follows_same_origin_only_and_never_plain_http(self):
        with self.assertRaisesRegex(ValueError, "HTTPS"):
            get_bytes("http://first.example/a", 100, api_key="unit-test")
        with self.assertRaisesRegex(ValueError, "^Недопустимые символы в ключе API") as failed:
            get_bytes("https://first.example/a", 100, api_key="sensitive\ninvalid")
        self.assertNotIn("sensitive", str(failed.exception))
        responses = []
        for location in ("/b", "https://second.example/c", "https://first.example/d", None):
            response = MagicMock()
            response.status = 302 if location else 200
            response.getheader.side_effect = lambda key, default=None, location=location: location if key == "Location" else default
            response.read1.side_effect = [b"ok", b""]
            response.__enter__.return_value = response
            responses.append(response)
        with (patch("sources.net._open_public"), patch("sources.net._TLS"),
              patch("sources.net.http.client.HTTPConnection") as connection):
            connection.return_value.getresponse.side_effect = responses
            self.assertEqual(b"ok", get_bytes("https://first.example/a", 100, api_key="unit-test"))
        self.assertEqual(["unit-test", "unit-test", None, None],
                         [call.kwargs["headers"].get("x-api-key") for call in connection.return_value.request.call_args_list])


class CyberLeninkaTest(unittest.TestCase):
    def test_http_503_on_the_same_page_is_retried_once(self):
        busy = MagicMock(status=503)
        busy.__enter__.return_value = busy
        ok = MagicMock(status=200)
        ok.__enter__.return_value = ok
        ok.getheader.side_effect = lambda key, default=None: default
        ok.read1.side_effect = [oai('<error code="noRecordsMatch"/>'), b""]
        with (patch("sources.net._open_public"), patch("sources.net._TLS"),
              patch("sources.net.http.client.HTTPConnection") as connection, patch("sources.net.time.sleep")):
            connection.return_value.getresponse.side_effect = [busy, ok]
            self.assertEqual(cyberleninka.search({}, "", date.min, 10, get_bytes), [])
        requests = connection.return_value.request.call_args_list
        self.assertEqual(len(requests), 2)
        self.assertEqual(requests[0], requests[1])

    def test_repository_pages_and_license(self):
        seen = []
        landing = "https://cyberleninka.ru/article/n/measurement"
        meta = (f"<dc:title>Load-pull measurement</dc:title><dc:identifier>{landing}</dc:identifier>"
                f"<dc:identifier>{landing}.pdf</dc:identifier><dc:identifier>DOI:10.1234/Test</dc:identifier>"
                "<dc:creator>A. Writer</dc:creator><dc:subject>load-pull</dc:subject>")
        def get(url, limit, *, accept):
            params = parse_qs(urlsplit(url).query)
            seen.append(params)
            if len(seen) == 1:
                return oai("<ListRecords>" + entry(landing, meta) +
                           '<record><header status="deleted"/></record><resumptionToken>a+b=</resumptionToken></ListRecords>')
            return oai("<ListRecords>" + entry(landing, meta + "<dc:rights>https://creativecommons.org/licenses/by/4.0/</dc:rights>") + "</ListRecords>")
        result = list(cyberleninka.pages({"set":"journal_12315"}, "", date(2020,1,1), 10, get))
        self.assertEqual(["2020-01-01T00:00:00Z"], seen[0]["from"])
        self.assertEqual(["journal_12315"], seen[0]["set"])
        self.assertEqual({"verb":["ListRecords"], "resumptionToken":["a+b="], "set":["journal_12315"]}, seen[1])
        first, second = [page[0] for page in result]
        self.assertEqual(("", landing, "10.1234/test", ["load-pull"], ["A. Writer"]),
                         (first["pdf_url"], first["url"], first["doi"], first["keywords"], first["authors"]))
        self.assertEqual(landing + ".pdf", second["pdf_url"])
        self.assertEqual("", first["published"])

    def test_other_journals_are_never_imported_on_continuation(self):
        batches = iter([
            entry("a", "<dc:title>First</dc:title>") + "<resumptionToken>page2</resumptionToken>",
            entry("b", "<dc:title>Wrong journal</dc:title>", "journal_99"),
        ])
        def get(url, limit, *, accept):
            return oai("<ListRecords>" + next(batches) + "</ListRecords>")
        stream = cyberleninka.pages({"set":"journal_12315"}, "", date.min, 10, get)
        self.assertEqual(next(stream)[0]["title"], "First")
        with self.assertRaisesRegex(ValueError, "вне выбранной коллекции"):
            next(stream)

    def test_empty_repository_and_provider_error(self):
        def getter(payload):
            return lambda url, limit, *, accept: oai(payload)
        self.assertEqual([], cyberleninka.search({}, "", date.min, 10, getter('<error code="noRecordsMatch"/>')))
        with self.assertRaisesRegex(ValueError, "badArgument"):
            cyberleninka.search({}, "", date.min, 10, getter('<error code="badArgument"/>'))
        with self.assertRaisesRegex(ValueError, "токен"):
            list(cyberleninka.pages({}, "", date.min, 10,
                 getter("<ListRecords><resumptionToken>duplicate</resumptionToken></ListRecords>")))
