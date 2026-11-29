import json
import os
import unittest
from datetime import date
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from sources import _validate, circuit_analysis, ieee, microwave, rf_circuit


class CrossrefJournalTest(unittest.TestCase):
    def test_journal_defaults_overrides_and_cursor_pagination(self):
        for module, issn in ((microwave, "0018-9480"), (rf_circuit, "1549-8328"),
                             (circuit_analysis, "0098-9886")):
            with self.subTest(source=module.SPEC["kind"]):
                kind = _validate(module)
                self.assertIn("Crossref", module.SPEC["label"])
                queries = []
                def get(url, limit, *, accept):
                    self.assertEqual(urlsplit(url).hostname, "api.crossref.org")
                    q = parse_qs(urlsplit(url).query)
                    queries.append(q)
                    if q["cursor"] == ["*"]:
                        items, cursor = [{"title": ["Load-pull test"], "DOI": "10.1000/test"}], "next-page"
                    else:
                        items, cursor = [], None
                    return json.dumps({"message":{"items":items, "next-cursor":cursor, "total-results":1}}).encode()
                batches = list(module.pages({}, "load-pull", date.min, 1, get))
                self.assertEqual([row["source"] for batch in batches for row in batch], [kind])
                self.assertIn("issn:" + issn, queries[0]["filter"][0])
                self.assertEqual(queries[1]["cursor"], ["next-page"])
                module.search({"issn":"1234-5678"}, "load-pull", date.min, 1, get)
                self.assertIn("issn:1234-5678", queries[-1]["filter"][0])
                self.assertEqual(queries[-1]["query.bibliographic"], ["load-pull"])


class IeeePagingTest(unittest.TestCase):
    def test_without_key_uses_ieee_deposits_including_conferences(self):
        calls = []
        def get(url, size, *, accept):
            self.assertEqual(urlsplit(url).netloc, "api.crossref.org")
            query = parse_qs(urlsplit(url).query)
            calls.append(query)
            if query["cursor"] == ["*"]:
                item = {"title": ["Load-pull at ARFTG"], "DOI": "10.1109/arftg.2010.5496324",
                        "type": "proceedings-article", "container-title": ["ARFTG"]}
                message = {"items": [item], "total-results": 1, "next-cursor": "next"}
            else:
                message = {"items": [], "total-results": 1}
            return json.dumps({"message": message}).encode()
        with patch.dict(os.environ, {"IEEE_API_KEY": ""}):
            rows = [paper for page in ieee.pages({}, "load-pull", date.min, 1, get) for paper in page]
            single = ieee.search({"issn":"0018-9480"}, "load-pull", date(2021, 1, 1), 1, get)
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["source"], rows[0]["doi"]), ("ieee", "10.1109/arftg.2010.5496324"))
        self.assertIn("member:263", calls[0]["filter"][0].split(","))
        self.assertNotIn("type:journal-article", calls[0]["filter"][0])
        self.assertEqual(calls[1]["cursor"], ["next"])
        self.assertIn("issn:0018-9480", calls[-1]["filter"][0])
        self.assertEqual(single[0]["venue"], "ARFTG")

    def test_more_than_two_hundred_with_stable_identifiers(self):
        requests = []
        def get(url, size, *, accept):
            self.assertEqual(urlsplit(url).netloc, "ieeexploreapi.ieee.org")
            query = parse_qs(urlsplit(url).query)
            requests.append(query)
            offset = int(query["start_record"][0])
            size = int(query["max_records"][0])
            records = [{"article_number": str(n), "title": f"Load-pull {n}", "doi":f"10.1000/{n}"}
                       for n in range(offset, min(204, offset + size))]
            return json.dumps({"total_records":203,"articles":records}).encode()

        with patch.dict(os.environ, {"IEEE_API_KEY":"test-placeholder"}):
            data = list(ieee.pages({"issn":"0018-9480"}, "load-pull", date(2020, 3, 1), 500, get))
        self.assertEqual([len(page) for page in data], [200, 3])
        self.assertEqual([q["start_record"] for q in requests], [["1"], ["201"]])
        self.assertEqual(requests[0]["max_records"], ["200"])
        self.assertEqual(requests[0]["issn"], ["00189480"])
        self.assertEqual(requests[0]["start_year"], ["2020"])
        self.assertEqual(data[-1][-1]["external_id"], "203")
        self.assertEqual(data[-1][-1]["pdf_url"], "")

    def test_errors_are_distinguished_from_empty_and_repeated_pages(self):
        def getter(result):
            return lambda *a, **kw: json.dumps(result).encode()

        with patch.dict(os.environ, {"IEEE_API_KEY":"test-placeholder"}):
            self.assertEqual(ieee.search({}, "x", date.min, 1, getter({"total_records":"0"})), [])
            for data in ({"error":"bad API key"}, {"total_records":1,"articles":[]},
                         {"total_records":1,"articles":{}}, {"articles":[]}):
                with self.subTest(data=data), self.assertRaises(ValueError):
                    ieee.search({}, "x", date.min, 1, getter(data))
            pages = ieee.pages({}, "x", date.min, 1, getter(
                {"total_records":3, "articles":[{"article_number":"7","title":"Load-pull"}]}))
            self.assertEqual(len(next(pages)), 1)
            with self.assertRaisesRegex(ValueError, "повторил"):
                next(pages)
