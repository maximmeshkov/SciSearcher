import json
import unittest
from xml.etree import ElementTree as ET
from datetime import date
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from sources import _validate, arxiv, pubmed


def atom_page(start, article_id):
    return f"""<feed xmlns="http://www.w3.org/2005/Atom" xmlns:o="http://a9.com/-/spec/opensearch/1.1/"
    xmlns:a="http://arxiv.org/schemas/atom"><o:totalResults>2</o:totalResults><o:startIndex>{start}</o:startIndex>
    <entry><id>http://arxiv.org/abs/{article_id}</id><title>Load-pull</title><summary>Test</summary>
    <published>2024-01-23T09:00:00Z</published><author><name>Test Author</name></author>
    <a:doi>10.1000/test</a:doi><category term="physics.app-ph"/></entry></feed>""".encode()


def pubmed_entry(pmid):
    return f"""<PubmedArticleSet><PubmedArticle><MedlineCitation><PMID>{pmid}</PMID><Article>
    <ArticleTitle>Load-<i>pull</i> measurements</ArticleTitle><Journal><Title>RF</Title>
    <JournalIssue><PubDate><Year>2024</Year><Month>Jan</Month></PubDate></JournalIssue></Journal>
    <Abstract><AbstractText>First:</AbstractText><AbstractText>second.</AbstractText></Abstract>
    <AuthorList><Author><CollectiveName>RF Group</CollectiveName></Author></AuthorList>
    </Article></MedlineCitation><PubmedData><ArticleIdList><ArticleId IdType="doi">10.1000/test</ArticleId>
    </ArticleIdList></PubmedData></PubmedArticle></PubmedArticleSet>""".encode()


class SourceApiTest(unittest.TestCase):
    def test_arxiv_dates_metadata_and_page_offsets(self):
        calls = []
        def get(url, max_bytes, *, accept):
            self.assertEqual(urlsplit(url).netloc, "export.arxiv.org")
            self.assertIn("atom+xml", accept)
            query = parse_qs(urlsplit(url).query)
            calls.append(query)
            return atom_page(query["start"][0], "physics/0511001v2" if len(calls) == 1 else "2401.00001v1")

        self.assertEqual(_validate(arxiv), "arxiv")
        with patch.object(arxiv._request, "seconds", 0):
            batches = list(arxiv.pages({}, "load-pull", date(2024, 1, 1), 1, get))
        self.assertEqual([q["start"][0] for q in calls], ["0", "1"])
        self.assertIn('all:"load-pull" AND submittedDate:[202401010000 TO ', calls[0]["search_query"][0])
        first, second = (batch[0] for batch in batches)
        self.assertEqual((first["external_id"], first["url"], first["pdf_url"]),
                         ("physics/0511001", "https://arxiv.org/abs/physics/0511001", ""))
        self.assertEqual((first["authors"], first["doi"], first["published"]),
                         (["Test Author"], "10.1000/test", "2024-01-23"))
        self.assertEqual(second["external_id"], "2401.00001")

    def test_arxiv_license_matches_record(self):
        proper = "https://creativecommons.org/licenses/by/4.0/"
        def resolve(record_id, license_url):
            def get(url, limit, *, accept):
                params = parse_qs(urlsplit(url).query)
                self.assertEqual(params["identifier"], ["oai:arXiv.org:2401.00001"])
                return (f"<OAI-PMH><GetRecord><record><metadata><arXiv><id>{record_id}</id>"
                        f"<license>{license_url}</license></arXiv></metadata></record></GetRecord></OAI-PMH>").encode()
            return list(arxiv.resolve("", "2401.00001", get))
        with patch.object(arxiv._request, "seconds", 0):
            pdf = "https://arxiv.org/pdf/2401.00001"
            self.assertEqual(resolve("2401.00001", proper), [(pdf, proper, pdf)])
            self.assertEqual(resolve("2401.00002", proper), [])
            self.assertEqual(resolve("2401.00001", "http://arxiv.org/licenses/nonexclusive-distrib/1.0/"), [])

    def test_pubmed_stable_snapshot_and_records(self):
        calls = []
        def get(url, max_bytes, *, accept):
            self.assertEqual(urlsplit(url).netloc, "eutils.ncbi.nlm.nih.gov")
            query = parse_qs(urlsplit(url).query)
            calls.append(query)
            if urlsplit(url).path.endswith("esearch.fcgi"):
                return json.dumps({"esearchresult": {"count":"2","webenv":"test-token","querykey":"1"}}).encode()
            self.assertEqual(query["WebEnv"], ["test-token"])
            return pubmed_entry(1 + int(query["retstart"][0]))

        self.assertEqual(_validate(pubmed), "pubmed")
        with patch.object(pubmed._request, "seconds", 0):
            batches = list(pubmed.pages({"issn":"1234-5678"}, "load-pull", date(2024, 1, 1), 1, get))
        self.assertEqual(calls[0]["term"], ['(load-pull) AND "1234-5678"[journal]'])
        self.assertEqual(calls[0]["mindate"], ["2024/01/01"])
        self.assertEqual([q["retstart"][0] for q in calls[1:]], ["0", "1"])
        first, second = (batch[0] for batch in batches)
        self.assertEqual((first["title"], first["published"], first["authors"]),
                         ("Load-pull measurements", "2024-01-01", ["RF Group"]))
        self.assertEqual((first["doi"], first["abstract"]), ("10.1000/test", "First: second."))
        self.assertEqual(second["url"], "https://pubmed.ncbi.nlm.nih.gov/2/")
        self.assertEqual(second["pdf_url"], "")

    def test_pubmed_cited_references_do_not_supply_article_doi(self):
        article = ET.fromstring(pubmed_entry(7))[0]
        ids = article.find("PubmedData/ArticleIdList")
        ids.clear()
        ref = ET.SubElement(ET.SubElement(article.find("PubmedData"), "ReferenceList"), "Reference")
        ET.SubElement(ET.SubElement(ref, "ArticleIdList"), "ArticleId", IdType="doi").text = "10.1234/cited"
        self.assertEqual(pubmed._record(article)["doi"], "")
        source = article.find("MedlineCitation/Article")
        ET.SubElement(source, "ELocationID", EIdType="doi").text = "10.1234/original"
        self.assertEqual(pubmed._record(article)["doi"], "10.1234/original")

    def test_pubmed_large_histories_cover_disjoint_uid_ranges_including_open_tail(self):
        ids_by_term = {"load-pull": [20, 11, 3, 4], "(load-pull) AND 1:10[uid]": [4, 3],
                       "(load-pull) NOT 1:10[uid]": [20, 11]}
        histories = {}
        def get(url, limit, *, accept):
            q = parse_qs(urlsplit(url).query)
            if "term" in q:
                ids = ids_by_term[q["term"][0]]
                token = str(len(histories) + 1)
                histories[token] = ids
                return json.dumps({"esearchresult": {"count":str(len(ids)), "idlist":[str(ids[0])],
                                  "webenv":token, "querykey":"1"}}).encode()
            return pubmed_entry(histories[q["WebEnv"][0]][int(q["retstart"][0])])
        with patch.object(pubmed._request, "seconds", 0), patch.object(pubmed, "_HISTORY_LIMIT", 2):
            rows = [r for batch in pubmed.pages({}, "load-pull", date.min, 1, get) for r in batch]
        self.assertEqual([r["external_id"] for r in rows], ["4", "3", "20", "11"])

    def test_pubmed_exact_limit_and_inconsistent_indivisible_range(self):
        def reply(count):
            return json.dumps({"esearchresult":{"count":str(count),"webenv":"token","querykey":"1",
                                                "idlist":["9999"]}}).encode()
        with patch.object(pubmed._request, "seconds", 0):
            windows = list(pubmed._histories(lambda *a, **k: reply(9999), {"term": "wide"}))
            self.assertEqual(windows, [(1, None, 9999, "token", "1")])
            with self.assertRaisesRegex(ValueError, "диапазона PMID"):
                list(pubmed._histories(lambda *a, **k: reply(10000), {"term": "wide"}))

    def test_pmc_resolver_checks_the_actual_archive_version_doi_and_license(self):
        doi = "10.3390/mi15030388"
        pmid = "38542635"
        versions = [{"pmcid": "PMC10972205.2", "current": True}, {"pmcid": "PMC10972205.1"}]
        paper = {"doi": doi, "pmcid": "PMC10972205", "pmid": int(pmid), "versions": versions}
        prefix = "https://pmc-oa-opendata.s3.amazonaws.com"
        meta = {"doi": doi, "pmid": int(pmid), "pmcid": "PMC10972205", "is_pmc_openaccess": True}

        def get(url, _limit, *, accept):
            path = urlsplit(url).path
            if "idconv" in path:
                self.assertEqual(parse_qs(urlsplit(url).query)["ids"], [pmid])
                return json.dumps({"records": [paper]}).encode()
            accession = path.rsplit("/", 1)[-1].removesuffix(".json")
            license_code = "CC BY-NC" if accession.endswith(".2") else "CC BY"
            return json.dumps(meta | {
                "license_code": license_code, "pdf_url": f"s3://pmc-oa-opendata/{accession}/{accession}.pdf",
            }).encode()

        with patch.object(pubmed._request, "seconds", 0):
            rows = list(pubmed.resolve(doi, pmid, get))
            self.assertEqual(list(pubmed.resolve("10.1000/different", pmid, get)), [])
            self.assertEqual(list(pubmed.resolve(doi, "", get)), [])
        self.assertEqual(rows, [(prefix + "/PMC10972205.1/PMC10972205.1.pdf", "CC BY",
                                 "https://pmc.ncbi.nlm.nih.gov/articles/PMC10972205/")])

    def test_pubmed_read_timeout_is_retried_on_the_same_query(self):
        from sources.net import TemporaryFetchError

        calls = []
        def get(url, _limit, *, accept):
            calls.append(url)
            if len(calls) == 1:
                raise TemporaryFetchError("eutils.ncbi.nlm.nih.gov: TimeoutError")
            return b'{"esearchresult":{"count":"0"}}'

        with patch.object(pubmed._request, "seconds", 0), patch("sources.net.time.sleep"):
            self.assertEqual(pubmed.search({}, "load-pull", date.min, 4, get), [])
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0], calls[1])

    def test_invalid_or_missing_pages_are_not_success(self):
        with patch.object(arxiv._request, "seconds", 0):
            pages = arxiv.pages({}, "load-pull", date.min, 1,
                                lambda *a, **kw: atom_page(0, "2401.00001"))
            next(pages)
            with self.assertRaises(ValueError):
                next(pages)
        with patch.object(pubmed._request, "seconds", 0):
            self.assertEqual(pubmed.search({}, "missing", date.min, 4,
                             lambda *a, **kw: b'{"esearchresult":{"count":"0"}}'), [])
            with self.assertRaises(ValueError):
                pubmed.search({}, "missing", date.min, 4, lambda *a, **kw: b'{"error":"service unavailable"}')
