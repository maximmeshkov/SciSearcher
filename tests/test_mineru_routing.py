"""MinerU routing: configured vs active, env migration into profiles, task ownership and failover."""
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import Indexer
from catalog import Catalog
from mineru import MinerU
from rag import Rag, clean_settings


MIDDLE = {"pages": [{"page_idx": 0, "blocks": [{"type": "text", "content": [
    {"type": "text", "content": "Load-pull at 10 GHz."}]}]}]}


def profile(url, **extra):
    base = {"name": "P", "base_url": "http://model/v1", "api_key": "", "embedding_model": "",
            "chat_model": "", "mineru_url": url, "mineru_model": "m", "priority": 10,
            "concurrency": 1, "chat_mode": "openai", "max_tokens": 768, "enabled": True,
            "days": [0, 1, 2, 3, 4, 5, 6], "start": "", "end": "", "timezone": "Europe/Moscow"}
    return base | extra


class FakeClient:
    """Stands in for a MinerU client: records calls and replays a per-URL outcome."""

    def __init__(self, url, api_key="", tier="", outcomes=None, seen=None):
        self.url, self.api_key, self.tier = url, api_key, tier
        self.outcomes = outcomes if outcomes is not None else {}
        self.seen = seen if seen is not None else []

    def _outcome(self):
        outcome = self.outcomes.get(self.url, (MIDDLE, {}))
        if isinstance(outcome, Exception):
            raise outcome
        return outcome if isinstance(outcome, tuple) else (outcome, {})

    def parse(self, path, file_name):
        self.seen.append(("parse", self.url, Path(path).read_bytes()))
        return self._outcome()

    def parse_queued(self, pdf_path, file_name, catalog, aid, digest, *, prepare):
        self.seen.append(("parse_queued", self.url, pdf_path().read_bytes()))
        return prepare(*self._outcome())


class RoutingTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1])
        self.addCleanup(temp.cleanup)
        self.cat = Catalog(Path(temp.name) / "catalog.sqlite3")
        self.lib = self.cat.save_library({"name": "L", "enabled": False})["id"]

    def article(self, title, data=b"%PDF-1.7 bytes", queue=True):
        paper = {"title": title, "authors": [], "doi": "10.1/" + title, "abstract": "", "venue": "",
                 "published": "", "url": "", "pdf_url": "", "external_id": title, "license": "",
                 "source": "openalex", "origin": "openalex"}
        aid = self.cat.add_article(self.lib, paper)[0]
        self.cat.attach(aid, "pdf", self.cat.files.save([data]), "")
        if queue:
            self.cat.queue_parse(aid)
        return aid

    def parse_status(self, aid):
        with self.cat.connection() as db:
            row = db.execute("SELECT status, attempts FROM parse_queue WHERE article_id=?", (aid,)).fetchone()
        return dict(row) if row else None

    def version(self):
        with self.cat.connection() as db:
            row = db.execute("SELECT value FROM catalog_metadata WHERE key='rag_settings_version'").fetchone()
        return row[0] if row else None

    # --- B: env MINERU_URL migrates into profiles once (version 3) ---

    def test_env_mineru_config_migrates_into_profiles_once(self):
        legacy = {"qdrant_url": "", "embedding_model": "", "chat_model": "",
                  "profiles": [{"name": "A", "base_url": "http://alpha/v1", "api_key": "", "enabled": True,
                                "priority": 10, "days": list(range(7)), "start": "", "end": "",
                                "timezone": "Europe/Moscow", "mineru_url": ""}]}
        with self.cat.connection(write=True) as db:
            db.execute("INSERT OR REPLACE INTO catalog_metadata VALUES ('rag_settings',?)",
                       (json.dumps(legacy),))
            db.execute("INSERT OR REPLACE INTO catalog_metadata VALUES ('rag_settings_version','2')")
        env = {"MINERU_URL": "http://mineru:8000/", "MINERU_MODEL": "MinerU2.5",
               "MINERU_TIER": "basic", "MINERU_API_KEY": "test-secret"}
        with patch.dict(os.environ, env):
            saved = Rag(self.cat, "").settings()
        p = saved["profiles"][0]
        self.assertEqual((p["mineru_url"], p["mineru_model"], p["mineru_tier"], p["mineru_api_key"]),
                         ("http://mineru:8000", "MinerU2.5", "basic", "test-secret"))
        self.assertEqual(self.version(), "4")
        # The migrated configuration is the working one: the indexer sees it as configured and active.
        indexer = Indexer(self.cat)
        self.assertTrue(indexer.has_mineru())
        self.assertTrue(indexer.mineru_active())
        self.assertEqual([e["url"] for e in indexer.rag.mineru_endpoints()], ["http://mineru:8000"])
        # Version 3 means env is no longer read: a later restart ignores a changed MINERU_URL.
        with patch.dict(os.environ, {"MINERU_URL": "http://other:9"}):
            self.assertEqual(Rag(self.cat, "").settings()["profiles"][0]["mineru_url"],
                             "http://mineru:8000")

    def test_fresh_import_with_env_mineru_keeps_a_single_profile(self):
        with patch.dict(os.environ, {"MINERU_URL": "http://mineru:8000", "MINERU_MODEL": "MinerU2.5"}):
            saved = Rag(self.cat, "").settings()
        self.assertEqual(len(saved["profiles"]), 1)
        self.assertEqual(saved["profiles"][0]["mineru_url"], "http://mineru:8000")
        self.assertEqual(saved["profiles"][0]["mineru_model"], "MinerU2.5")
        self.assertEqual(self.version(), "4")

    def test_yaml_mineru_only_profile_imports_with_empty_base_url(self):
        config = Path(self.cat.path.parent) / "config.yaml"
        config.write_text("servers:\n  - mineru_address: http://ocr:8000\n", encoding="utf-8")
        with patch.dict(os.environ, {"RAG_CONFIG_FILE": str(config), "MINERU_URL": ""}):
            saved = Rag(self.cat, "").settings()
        self.assertEqual(len(saved["profiles"]), 1)
        self.assertEqual(saved["profiles"][0]["base_url"], "")
        self.assertEqual(saved["profiles"][0]["mineru_url"], "http://ocr:8000")

    def test_env_mineru_migration_with_32_profiles_does_not_overflow(self):
        legacy = {"qdrant_url": "", "embedding_model": "", "chat_model": "",
                  "profiles": [{"name": str(i), "base_url": f"http://s{i}/v1", "api_key": "",
                                "enabled": True, "priority": i, "days": list(range(7)),
                                "start": "", "end": "", "timezone": "Europe/Moscow"} for i in range(32)]}
        with self.cat.connection(write=True) as db:
            db.execute("INSERT OR REPLACE INTO catalog_metadata VALUES ('rag_settings',?)",
                       (json.dumps(legacy),))
            db.execute("INSERT OR REPLACE INTO catalog_metadata VALUES ('rag_settings_version','2')")
        with patch.dict(os.environ, {"MINERU_URL": "http://mineru:8000"}):
            saved = Rag(self.cat, "").settings()
        self.assertEqual(len(saved["profiles"]), 32)
        self.assertEqual(saved["profiles"][0]["mineru_url"], "http://mineru:8000")
        self.assertEqual(self.version(), "4")

    def test_env_tier_and_key_migrate_without_a_new_url(self):
        legacy = {"qdrant_url": "", "embedding_model": "", "chat_model": "",
                  "profiles": [{"name": "A", "base_url": "http://model/v1", "api_key": "", "enabled": True,
                                "priority": 10, "days": list(range(7)), "start": "", "end": "",
                                "timezone": "Europe/Moscow", "mineru_url": "http://mineru:8000"}]}
        with self.cat.connection(write=True) as db:
            db.execute("INSERT OR REPLACE INTO catalog_metadata VALUES ('rag_settings',?)",
                       (json.dumps(legacy),))
            db.execute("INSERT OR REPLACE INTO catalog_metadata VALUES ('rag_settings_version','2')")
        with patch.dict(os.environ, {"MINERU_URL": "", "MINERU_MODEL": "MinerU2.5",
                                     "MINERU_TIER": "standard", "MINERU_API_KEY": "secret"}):
            saved = Rag(self.cat, "").settings()
        p = saved["profiles"][0]
        self.assertEqual((p["mineru_url"], p["mineru_model"], p["mineru_tier"], p["mineru_api_key"]),
                         ("http://mineru:8000", "MinerU2.5", "standard", "secret"))

    def test_env_mineru_without_profiles_creates_a_mineru_only_profile(self):
        legacy = {"qdrant_url": "", "embedding_model": "", "chat_model": "", "profiles": []}
        with self.cat.connection(write=True) as db:
            db.execute("INSERT OR REPLACE INTO catalog_metadata VALUES ('rag_settings',?)",
                       (json.dumps(legacy),))
            db.execute("INSERT OR REPLACE INTO catalog_metadata VALUES ('rag_settings_version','2')")
        with patch.dict(os.environ, {"MINERU_URL": "http://mineru:8000"}):
            saved = Rag(self.cat, "").settings()
        self.assertEqual(len(saved["profiles"]), 1)
        self.assertEqual(saved["profiles"][0]["mineru_url"], "http://mineru:8000")
        self.assertEqual(saved["profiles"][0]["base_url"], "")
        self.assertEqual(self.version(), "4")
        # Such a profile must survive a save through the validator.
        Rag(self.cat, "").save_settings(saved)
        self.assertEqual(self.version(), "4")

    # --- A: configured vs active; outside the window the queue waits, pypdf does not run ---

    def test_configured_mineru_outside_window_queues_pdf_without_pypdf(self):
        indexer = Indexer(self.cat)
        indexer.rag.save_settings({"profiles": [profile("http://mineru:8000", days=[])],
                                   "qdrant_url": ""})
        self.assertTrue(indexer.has_mineru())       # configured even outside the window
        self.assertFalse(indexer.mineru_active())   # but not active right now
        paper = {"title": "Scanned", "authors": [], "doi": "10.1/scanned", "abstract": "", "venue": "",
                 "published": "", "url": "", "pdf_url": "", "external_id": "scanned", "license": "",
                 "source": "openalex", "origin": "openalex"}
        aid = self.cat.add_article(self.lib, paper)[0]
        self.assertTrue(indexer.store_pdf(aid, b"%PDF-1.7 bytes"))
        self.assertEqual(self.cat.article(aid)["body"], "")
        with patch("app.extract", side_effect=AssertionError("pypdf must not run for a configured MinerU")):
            self.assertFalse(indexer.parse_next())
        self.assertEqual(self.cat.article(aid)["body"], "")
        self.assertEqual(self.parse_status(aid)["status"], "pending")
        # The window opens: the same PDF is parsed on the active endpoint.
        indexer.rag.save_settings({"profiles": [profile("http://mineru:8000")], "qdrant_url": ""})
        seen = []
        factory = lambda url, api_key="", tier="", **kw: FakeClient(url, api_key, tier, seen=seen)
        with patch("app.MinerU", side_effect=factory):
            self.assertTrue(indexer.parse_next())
        self.assertEqual(seen, [("parse_queued", "http://mineru:8000", b"%PDF-1.7 bytes")])
        self.assertIn("10 GHz", self.cat.article(aid)["body"])

    # --- C: task ownership; a task started on A resumes on A, not on B ---

    def test_next_parse_never_moves_a_task_to_another_server_or_tier(self):
        aid, = (self.article("owned"),)
        digest = self.cat.attachment(aid, "pdf")
        self.cat.mineru_task((aid, digest, "http://A", "basic"), created=("task-a", 1))
        self.assertIsNone(self.cat.next_parse(server="http://B", tier="basic"))
        self.assertEqual(self.cat.next_parse(server="http://A", tier="basic")[0], aid)
        self.cat.resume_parse_later(aid, digest)
        # Ownership is (server, tier): B is blocked at both tiers, A only on its own tier.
        self.assertIsNone(self.cat.next_parse(server="http://B", tier="standard"))
        self.assertIsNone(self.cat.next_parse(server="http://A", tier="standard"))
        self.assertEqual(self.cat.next_parse(server="http://A", tier="basic")[0], aid)

    def test_failover_tries_next_active_endpoint_when_one_is_down(self):
        indexer = Indexer(self.cat)
        indexer.rag.save_settings({"profiles": [profile("http://A:8000", priority=1),
                                                profile("http://B:8000", priority=2)],
                                   "qdrant_url": ""})
        aid = self.article("failover")
        outcomes = {"http://A:8000": ConnectionError("A down"), "http://B:8000": (MIDDLE, {})}
        urls = []

        def factory(url, api_key="", tier="", **kw):
            urls.append(url)
            return FakeClient(url, api_key, tier, outcomes)

        with patch("app.MinerU", side_effect=factory):
            self.assertTrue(indexer.parse_next())
        self.assertEqual(urls, ["http://A:8000", "http://B:8000"])
        self.assertIn("10 GHz", self.cat.article(aid)["body"])
        self.assertIsNone(self.parse_status(aid))

    def test_all_endpoints_down_resume_once_and_stay_pending(self):
        indexer = Indexer(self.cat)
        indexer.rag.save_settings({"profiles": [profile("http://A:8000", priority=1),
                                                profile("http://B:8000", priority=2)],
                                   "qdrant_url": ""})
        aid = self.article("both-down")
        outcomes = {"http://A:8000": ConnectionError("A down"), "http://B:8000": ConnectionError("B down")}
        with patch("app.MinerU", side_effect=lambda url, api_key="", tier="", **kw:
                   FakeClient(url, api_key, tier, outcomes)):
            self.assertFalse(indexer.parse_next())
        self.assertEqual(self.parse_status(aid), {"status": "pending", "attempts": 0})
        self.assertEqual(self.cat.article(aid)["body"], "")

    # --- D: a settings change refills the queue and wakes the worker without touching parsing ---

    def test_task_owned_by_lower_priority_server_is_resumed_there(self):
        indexer = Indexer(self.cat)
        indexer.rag.save_settings({"profiles": [profile("http://A:8000", priority=1),
                                                profile("http://B:8000", priority=2)], "qdrant_url": ""})
        aid = self.article("owned-by-b")
        digest = self.cat.attachment(aid, "pdf")
        self.cat.mineru_task((aid, digest, "http://B:8000", ""), created=("task-b", 1))
        seen = []
        with patch("app.MinerU", side_effect=lambda url, api_key="", tier="", **kw:
                   FakeClient(url, api_key, tier, seen=seen)):
            self.assertTrue(indexer.parse_next())
        self.assertEqual([entry[1] for entry in seen], ["http://B:8000"])
        self.assertIn("10 GHz", self.cat.article(aid)["body"])

    def test_owner_filter_follows_the_pdf_when_a_djvu_copy_also_exists(self):
        aid = self.article("pdf-and-djvu")
        pdf_digest = self.cat.attachment(aid, "pdf")
        djvu_digest = self.cat.files.save([b"DjVu data"])
        self.cat.attach(aid, "djvu", djvu_digest, "")
        self.cat.queue_parse(aid)
        self.cat.mineru_task((aid, pdf_digest, "http://B:8000", ""), created=("task-b", 1))
        self.assertIsNone(self.cat.next_parse(server="http://A:8000", tier=""))
        self.assertEqual(self.cat.next_parse(server="http://B:8000", tier="")[:2], (aid, "pdf"))

    def test_pdf_added_after_a_djvu_task_is_not_owned_by_the_old_djvu_server(self):
        paper = {"title": "djvu-first", "authors": [], "doi": "10.1/djvu-first", "abstract": "", "venue": "",
                 "published": "", "url": "", "pdf_url": "", "external_id": "djvu-first", "license": "",
                 "source": "openalex", "origin": "openalex"}
        aid = self.cat.add_article(self.lib, paper)[0]
        djvu_digest = self.cat.files.save([b"DjVu only data"])
        self.cat.attach(aid, "djvu", djvu_digest, "")
        self.cat.queue_parse(aid)
        self.cat.mineru_task((aid, djvu_digest, "http://B:8000", ""), created=("task-b", 1))
        pdf_digest = self.cat.files.save([b"%PDF-1.7 later"])
        self.cat.attach(aid, "pdf", pdf_digest, "")
        item = self.cat.next_parse(server="http://A:8000", tier="")
        self.assertIsNotNone(item)
        self.assertEqual(item[1:], ("pdf", pdf_digest))

    def test_mineru_key_is_sent_only_to_the_api_origin_and_signed_headers_win(self):
        client = MinerU("http://mineru:8000", "test-secret")
        bodies = [json.dumps({"task_id": "1", "files": [{"upload": {"url": "http://store/x"}}]}).encode(),
                  b"{}", json.dumps(MIDDLE).encode()]
        with patch("urllib.request.urlopen", side_effect=[io.BytesIO(b) for b in bodies]) as opened:
            client.create_task("a.pdf", 10)
            client._call("PUT", "http://store/x", b"data", {"Authorization": "signed"})
            client._call("GET", "http://store/result")
        api_request, store_request, result_request = [call.args[0] for call in opened.call_args_list]
        self.assertEqual(api_request.get_header("Authorization"), "Bearer test-secret")
        self.assertEqual(store_request.get_header("Authorization"), "signed")
        self.assertIsNone(result_request.get_header("Authorization"))

    def test_settings_change_refills_queue_and_wakes_worker_without_touching_parsing(self):
        indexer = Indexer(self.cat)
        indexer.rag.save_settings({"profiles": [profile("http://mineru:8000")], "qdrant_url": ""})
        claimed = self.article("claimed")  # already queued; next_parse claims it as 'parsing'
        missing = self.article("missing", queue=False)
        self.assertEqual(self.cat.next_parse(server="http://mineru:8000")[0], claimed)
        indexer.parse_wake.clear()
        self.assertEqual(indexer.refresh_parse_queue(), 1)
        self.assertTrue(indexer.parse_wake.is_set())
        self.assertEqual(self.parse_status(missing)["status"], "pending")
        self.assertEqual(self.parse_status(claimed)["status"], "parsing")

    # --- E: per-profile key/tier/concurrency reach the client and the request ---

    def test_clean_settings_accepts_mineru_fields_and_empty_base_url_with_mineru(self):
        s = clean_settings({"profiles": [{"base_url": "", "mineru_url": "http://m:8000",
                                          "mineru_api_key": "k", "mineru_tier": "basic",
                                          "mineru_concurrency": 2}]})
        p = s["profiles"][0]
        self.assertEqual((p["base_url"], p["mineru_url"], p["mineru_api_key"],
                          p["mineru_tier"], p["mineru_concurrency"]),
                         ("", "http://m:8000", "k", "basic", 2))
        d = clean_settings({"profiles": [{"base_url": "http://m/v1"}]})["profiles"][0]
        self.assertEqual((d["mineru_api_key"], d["mineru_tier"], d["mineru_concurrency"]), ("", "", 1))
        with self.assertRaises(ValueError):
            clean_settings({"profiles": [{"base_url": ""}]})
        with self.assertRaises(ValueError):
            clean_settings({"profiles": [{"base_url": "http://m/v1", "mineru_concurrency": 0}]})

    def test_profile_key_and_tier_reach_client_and_request(self):
        indexer = Indexer(self.cat)
        indexer.rag.save_settings({"profiles": [profile("http://mineru:8000", mineru_api_key="test-secret",
                                                        mineru_tier="standard")], "qdrant_url": ""})
        endpoint = indexer.rag.mineru_endpoints()[0]
        self.assertEqual((endpoint["api_key"], endpoint["tier"]), ("test-secret", "standard"))
        client = indexer._client_for(endpoint)
        self.assertEqual((client.url, client.api_key, client.tier),
                         ("http://mineru:8000", "test-secret", "standard"))
        self.assertIs(client, indexer._client_for(endpoint))  # cached by (url, tier, key)
        self.assertIsNot(client, indexer._client_for(dict(endpoint, api_key="other")))
        body = json.dumps({"task_id": "1", "files": [{"upload": {"url": "u"}}]}).encode()
        with patch("urllib.request.urlopen", return_value=io.BytesIO(body)) as opened:
            MinerU("http://mineru:8000", "test-secret", "standard").create_task("a.pdf", 10)
        request = opened.call_args[0][0]
        self.assertEqual(request.get_header("Authorization"), "Bearer test-secret")
        self.assertIn(b'"tier": "standard"', request.data)
        with patch("urllib.request.urlopen", return_value=io.BytesIO(body)) as opened:
            MinerU("http://mineru:8000").create_task("a.pdf", 10)
        self.assertIsNone(opened.call_args[0][0].get_header("Authorization"))


if __name__ == "__main__":
    unittest.main()