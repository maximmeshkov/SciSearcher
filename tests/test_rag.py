import json
import tempfile
import threading
import os
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from catalog import Catalog
from rag import HttpFailure, Rag, RagUnavailable, clean_settings, defaults, in_window


class Services:
    """Exercise REST requests, point replacement and Qdrant filter semantics without downloading models."""
    def __init__(self):
        self.collections = {}
        self.calls = []
        self.sizes = {}
        self.auth = []
        self.answer = "Измерение выполнено на частоте 5,4 ГГц [1]."
        self.down = set()
        self.on_chat = None

    @staticmethod
    def matches(point, f):
        def check(cond):
            value = point["payload"][cond["key"]]
            return cond["match"]["value"] in value if isinstance(value, list) else cond["match"]["value"] == value
        return all(check(c) for c in f.get("must", [])) and not any(check(c) for c in f.get("must_not", []))

    def __call__(self, method, url, data=None, **kwargs):
        self.calls.append((url, data))
        if url.endswith(("/models", "/embeddings")):
            self.auth.append(kwargs.get("headers", {}).get("Authorization"))
        if url.endswith("/embeddings"):
            if url in self.down:
                raise HttpFailure(503, "offline")
            vector = [1.0, 0.5, 0.25] if data["model"] == "embed-4b" else [1.0, 0.5]
            return {"data": [{"index": i, "embedding": vector} for i in range(len(data["input"]))]}
        if url.endswith("/chat/completions"):
            if self.on_chat:
                self.on_chat()
            return {"choices": [{"message": {"content": self.answer}}]}
        if url.endswith("/api/v1/chat"):
            return {"output": [{"type":"message","content":self.answer}]}
        if url.endswith("/models"):
            return {"data": [{"id":"chat"}, {"id":"embed"}]}
        name, _, action = url.split("/collections/")[1].partition("/")
        if method == "PUT" and not action:
            self.collections[name] = {}
            self.sizes[name] = data["vectors"]["size"]
            return {"result": True}
        if name not in self.collections:
            raise HttpFailure(404, "missing collection")
        points = self.collections[name]
        if method == "GET":
            return {"result": {"config":{"params":{"vectors":{"distance":"Cosine","size":self.sizes.get(name, 2)}}}}}
        if method == "DELETE":
            del self.collections[name]
        elif action.startswith("points/delete"):
            for key in [key for key, v in points.items() if self.matches(v, data["filter"])]:
                del points[key]
        elif action == "points/query":
            assert len(data["query"]) == self.sizes[name], (name, data)
            return {"result":{"points":[{**p,"score":0.96} for p in points.values()
                                      if self.matches(p, data["filter"])][:data["limit"]]}}
        elif method == "PUT":
            assert all(len(p["vector"]) == self.sizes[name] for p in data["points"]), (name, data)
            points.update({p["id"]:p for p in data["points"]})
        else:
            raise AssertionError((method, url, data))
        return {"result":True}


class RagTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1])
        self.addCleanup(temp.cleanup)
        self.cat = Catalog(Path(temp.name) / "test.sqlite")
        self.a = self.cat.save_library({"name":"Load-pull", "enabled":False})["id"]
        self.b = self.cat.save_library({"name":"Other", "enabled":False})["id"]
        self.rag = Rag(self.cat, "http://qdrant")
        self.services = Services()
        mock = patch("rag.http_json", side_effect=self.services)
        mock.start()
        self.addCleanup(mock.stop)
        p = dict(defaults()["profiles"][0], base_url="http://model/v1", embedding_model="embed", chat_model="chat")
        self.settings = {"profiles":[p], "embedding_model":"embed", "chat_model":"chat"}
        self.rag.save_settings(self.settings)

    def add(self, library, title, body=""):
        paper = dict(title=title, doi="10.1/" + title, authors=[], abstract="", venue="", published="",
                     url="", pdf_url="", license="", external_id=title, source="rss", origin="rss")
        article_id = self.cat.add_article(library, paper)[0]
        if body:
            with self.cat.connection(write=True) as db:
                db.execute("UPDATE articles SET body=?,body_format='md' WHERE id=?", (body, article_id))
        return article_id

    def test_index_scope_replacement_exclusion_restore_and_mcp(self):
        aid = self.add(self.a,"shared","<!-- page: 2 -->\n# RF\n5.4 GHz ZCU216 load-pull.")
        self.add(self.a,"metadata")
        self.add(self.b,"private","private material")
        self.assertTrue(self.rag.index_once())
        self.assertTrue(self.rag.index_once())
        self.assertFalse(self.rag.index_once())
        hits = self.rag.search(self.a, "load-pull")
        self.assertEqual([(h["article_id"],h["page"]) for h in hits], [(aid,2)])
        self.assertEqual(self.rag.status(self.a)["indexed"],1)
        self.assertIn("[1]",self.rag.ask(self.a,"load-pull",model="chat")["answer"])
        self.add(self.b,"shared")
        self.assertTrue(self.rag.index_once())
        self.cat.exclude(self.a,aid)
        self.assertEqual(self.rag.search(self.a,"load-pull"),[])
        self.assertTrue(self.rag.index_once())
        self.assertEqual({p["article_id"] for p in self.rag.search(self.b,"RF")}, {aid,aid+2})
        self.cat.restore(self.a,aid)
        self.assertTrue(self.rag.index_once())
        with self.cat.connection(write=True) as db:
            db.execute("UPDATE articles SET body=? WHERE id=?", ("<!-- page: 4 -->\nNew edition",aid))
        self.assertEqual(self.rag.search(self.a,"RF"),[])
        self.assertTrue(self.rag.index_once())
        self.assertEqual(self.rag.read(self.a,aid,page=4)["passages"][0]["text"],"New edition")
        call = dict(jsonrpc="2.0", id=2, method="tools/call",params={"name":"search_library","arguments":{"library_id":self.a,"query":"RF"}})
        self.assertIn("edition", self.rag.mcp(call)["result"]["content"][0]["text"])
        self.cat.exclude(self.a,aid,global_scope=True)
        self.assertTrue(self.rag.index_once())
        self.assertFalse(any(p["payload"]["article_id"] == aid for ps in self.services.collections.values() for p in ps.values()))

    def test_schedule_fallback_model_choice_and_rebuild(self):
        p = self.settings["profiles"][0]
        secondary = dict(p, name="Backup", base_url="http://backup/v1", priority=20)
        self.settings["profiles"].append(secondary)
        self.rag.save_settings(self.settings)
        self.services.down.add("http://model/v1/embeddings")
        self.add(self.a,"one","source material")
        self.assertTrue(self.rag.index_once())
        self.assertEqual(self.rag.status(self.a)["chunks"],1)
        self.assertTrue(any(url=="http://backup/v1/embeddings" for url,_ in self.services.calls))
        self.settings["embedding_model"] = "new"
        self.settings["profiles"].append(dict(secondary,embedding_model="new",chat_model="chosen"))
        self.rag.save_settings(self.settings)
        self.assertEqual(self.rag.status(self.a)["pending"],1)
        self.assertEqual(self.rag.ask(self.a,"RF",model="chosen")["model"],"chosen")
        self.assertTrue(self.rag.index_once())
        self.assertFalse(self.rag.index_once())
        self.assertEqual(set(self.services.collections), {self.rag.collection("embed"), self.rag.collection("new")})
        with self.assertRaises(RagUnavailable):
            self.rag.ask(self.a,"RF",model="missing")
        self.assertEqual(self.rag.models(0), ["chat","embed"])
        self.assertEqual(self.rag.status(self.a)["pending"],0)
        monday = dict(p, days=[0], start="22:30",end="06:00",timezone="UTC")
        monday_noon = datetime(2026,11,30,12,tzinfo=timezone.utc)
        self.assertFalse(in_window(monday,monday_noon))
        self.assertTrue(in_window(monday,monday_noon.replace(hour=23)))
        self.assertTrue(in_window(monday,datetime(2026,12,1,5,59,tzinfo=timezone.utc)))
        self.assertFalse(in_window(monday,datetime(2026,12,1,6,tzinfo=timezone.utc)))
        self.settings["profiles"] = [dict(monday,days=[])]
        self.rag.save_settings(self.settings)
        self.add(self.a,"two","awaiting model")
        past=len(self.services.calls)
        self.assertFalse(self.rag.index_once())
        self.assertFalse(any(u.endswith("/embeddings") for u,_ in self.services.calls[past:]))

    def test_indexes_each_scheduled_model_and_searches_its_collection(self):
        pc = dict(self.settings["profiles"][0], name="PC", start="08:00", end="20:00",
                  timezone="UTC", api_key="pc-key")
        h200 = dict(pc, name="H200", base_url="http://h200/v1", embedding_model="embed-4b",
                    start="22:30", end="06:00", api_key="h200-key", priority=5)
        self.settings.update(embedding_model="embed-4b", profiles=[pc, h200])
        self.rag.save_settings(self.settings)
        aid = self.add(self.a, "one", "source material")
        day = datetime(2026, 11, 30, 12, tzinfo=timezone.utc)
        for now, profile, size in ((day, pc, 2), (day.replace(hour=23), h200, 3)):
            with self.subTest(profile=profile["name"]), patch(
                "rag.in_window", side_effect=lambda p, at=None: in_window(p, now)
            ):
                self.services.calls.clear()
                self.services.auth.clear()
                self.assertTrue(self.rag.index_once())
                self.assertFalse(self.rag.index_once())
                self.assertEqual(self.rag.search(self.a, "question")[0]["article_id"], aid)
                name = self.rag.collection(profile["embedding_model"])
                self.assertEqual(self.services.sizes[name], size)
                self.assertEqual(self.services.auth, ["Bearer " + profile["api_key"]] * 2)
                self.assertEqual(
                    [(url, data["model"]) for url, data in self.services.calls if url.endswith("/embeddings")],
                    [(profile["base_url"] + "/embeddings", profile["embedding_model"])] * 2,
                )
                self.assertEqual([url for url, _ in self.services.calls if url.endswith("/points/query")],
                                 [f"http://qdrant/collections/{name}/points/query"])
        self.assertEqual(set(self.services.collections),
                         {self.rag.collection(p["embedding_model"]) for p in (pc, h200)})
        with patch("rag.in_window", side_effect=lambda p, at=None: in_window(p, day)):
            self.assertEqual(self.rag.search(self.a, "day again")[0]["article_id"], aid)
            self.assertEqual(self.rag.status(self.a)["indexed"], 1)

    def test_unavailable_preferred_model_does_not_block_other_index(self):
        h200 = dict(self.settings["profiles"][0], name="H200", base_url="http://h200/v1",
                    embedding_model="embed-4b", priority=5)
        self.settings.update(embedding_model="embed-4b", profiles=[h200, *self.settings["profiles"]])
        self.rag.save_settings(self.settings)
        self.services.down.add("http://h200/v1/embeddings")
        aid = self.add(self.a, "one", "source material")
        self.assertTrue(self.rag.index_once())
        self.assertEqual(self.rag.search(self.a, "question")[0]["article_id"], aid)
        self.assertTrue(self.services.collections[self.rag.collection("embed")])

        self.services.down.clear()
        self.rag.save_settings(self.settings)  # Reset retry delays as on a profile update.
        self.assertTrue(self.rag.index_once())
        self.services.calls.clear()
        self.assertEqual(self.rag.search(self.a, "prefer H200")[0]["article_id"], aid)
        self.assertIn(("http://h200/v1/embeddings", {"input": ["prefer H200"], "model": "embed-4b"}),
                      self.services.calls)
        self.services.down.add("http://h200/v1/embeddings")
        self.services.calls.clear()
        self.assertEqual(self.rag.search(self.a, "recover via PC")[0]["article_id"], aid)
        self.assertEqual(
            [data["model"] for url, data in self.services.calls if url.endswith("/embeddings")],
            ["embed-4b", "embed"],
        )

    def test_indexing_alternates_models_without_a_global_preference(self):
        pc = self.settings["profiles"][0]
        h200 = dict(pc, base_url="http://h200/v1", embedding_model="embed-4b", priority=5)
        self.settings.update(embedding_model="", profiles=[pc, h200])
        self.rag.save_settings(self.settings)
        self.add(self.a, "one", "first")
        self.add(self.a, "two", "second")
        for _ in range(4):
            self.assertTrue(self.rag.index_once())
        self.assertFalse(self.rag.index_once())
        self.assertEqual(
            [data["model"] for url, data in self.services.calls if url.endswith("/embeddings")],
            ["embed-4b", "embed", "embed-4b", "embed"],
        )
        self.assertEqual(len(self.rag.search(self.a, "question")), 2)

    def test_source_change_during_generation_and_invalid_citations(self):
        aid = self.add(self.a,"doc","Evidence")
        self.rag.index_once()
        self.services.answer = "Claim [2]"
        with self.assertRaisesRegex(RagUnavailable,"номерами"):
            self.rag.ask(self.a,"query")
        self.services.answer = "Claim [1]"
        self.services.on_chat = lambda: self.cat.exclude(self.a, aid)
        with self.assertRaisesRegex(RagUnavailable,"изменилась"):
            self.rag.ask(self.a,"query")
        with self.assertRaises(ValueError):
            clean_settings({"profiles":[{"base_url":"file:///path"}]})

    def test_mineru_model_and_address_are_selected_by_priority_and_window(self):
        settings = {"profiles": [
            {"base_url": "http://model/v1", "mineru_url": "http://mineru-a:8001", "mineru_model": "mineru-a",
             "priority": 5},
            {"base_url": "http://model/v1", "mineru_url": "http://mineru-b:8001", "mineru_model": "mineru-b",
             "priority": 1, "start": "10:00", "end": "11:00", "timezone": "UTC"},
            {"base_url": "http://model/v1", "mineru_model": "without-service", "priority": 0},
        ]}
        saved = self.rag.save_settings(settings)
        first = saved["profiles"][0]
        self.assertEqual((first["mineru_url"], first["mineru_model"]), ("http://mineru-a:8001", "mineru-a"))
        outside = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)
        self.assertEqual([endpoint["url"] for endpoint in self.rag.mineru_endpoints(outside)],
                         ["http://mineru-a:8001"])
        inside = datetime(2026, 12, 6, 10, 30, tzinfo=timezone.utc)
        self.assertEqual([endpoint["url"] for endpoint in self.rag.mineru_endpoints(inside)],
                         ["http://mineru-b:8001", "http://mineru-a:8001"])
        with self.assertRaises(ValueError):
            clean_settings({"profiles": [{"base_url": "http://model/v1", "mineru_url": "file:///x"}]})

    def test_native_lmstudio_mode_is_explicit_and_bounded(self):
        self.settings["profiles"][0].update(chat_mode="lmstudio_fast",max_tokens=56)
        self.rag.save_settings(self.settings)
        self.add(self.a,"paper","<!-- page: 2 -->\nTest evidence")
        self.assertTrue(self.rag.index_once())
        self.assertIn("[1]",self.rag.ask(self.a,"Frequency?")["answer"])
        url, request = self.services.calls[-1]
        self.assertEqual(url,"http://model/api/v1/chat")
        self.assertEqual(request["reasoning"],"off")
        self.assertFalse(request["store"])
        self.assertEqual(request["max_output_tokens"],56)
        self.assertIn("Test evidence",request["input"])

    def test_mcp_protocol_and_invalid_args(self):
        init = self.rag.mcp({"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18"}})
        self.assertEqual(init["result"]["protocolVersion"],"2025-06-18")
        self.assertIsNone(self.rag.mcp({"jsonrpc":"2.0","method":"notifications/initialized"}))
        bad = self.rag.mcp({"jsonrpc":"2.0","method":"tools/call","id":3,"params":{"name":"read_article","arguments":{}}})
        self.assertEqual(bad["error"]["code"],-32602)

    def test_interrupted_index_resumes_and_lost_collection_restarts_at_zero(self):
        body = "\n".join(f"# Section {i}\nPassage {i}." for i in range(30))
        self.add(self.a, "long", body)
        for lose_collection in (False, True):
            with self.subTest(lose_collection=lose_collection):
                base = self.rag._embed
                batches = []
                def interrupt(settings, model, texts, **kwargs):
                    batches.append(texts)
                    if len(batches) == 2:
                        raise RagUnavailable("interrupted after first batch")
                    return base(settings, model, texts, **kwargs)
                with patch.object(self.rag,"_embed",side_effect=interrupt):
                    self.assertFalse(self.rag.index_once())
                with self.cat.connection(write=True) as db:
                    self.assertEqual(db.execute("SELECT done FROM rag_progress").fetchone()[0],12)
                    db.execute("UPDATE rag_index SET retry_at=0")
                if lose_collection:
                    self.services.collections.clear()
                restarted = Rag(self.cat, "http://qdrant")
                self.services.calls.clear()
                self.assertTrue(restarted.index_once())
                first_input = next(data["input"] for url,data in self.services.calls if url.endswith("/embeddings"))
                self.assertEqual(first_input[0], "Passage 0." if lose_collection else "Passage 12.")
                points = self.services.collections[restarted.collection("embed")]
                self.assertEqual(len(points),30)
                self.assertEqual({p["payload"]["chunk"] for p in points.values()}, set(range(30)))
                with self.cat.connection(write=True) as db:
                    db.execute("UPDATE articles SET body=body || char(10) || char(10)")

    def test_interactive_embedding_waits_for_busy_background_slot(self):
        start, release = threading.Event(), threading.Event()
        real = self.services
        def delayed(method,url,data=None,**kwargs):
            if url.endswith("/embeddings") and data["input"] == ["document"]:
                start.set()
                release.wait(3)
            return real(method,url,data,**kwargs)
        from concurrent.futures import ThreadPoolExecutor
        with patch("rag.http_json",side_effect=delayed), ThreadPoolExecutor(2) as pool:
            job = pool.submit(self.rag._embed,self.settings,"embed",["document"],background=True)
            self.assertTrue(start.wait(2))
            query = pool.submit(self.rag._embed,self.settings,"embed",["question"])
            release.set()
            self.assertEqual(job.result(4), query.result(4))

    def test_per_model_limit_allows_embedding_while_one_chat_is_busy(self):
        from concurrent.futures import ThreadPoolExecutor

        self.settings["profiles"][0].update(concurrency=2, embedding_concurrency=2, chat_concurrency=1)
        self.settings["chat_model"] = "missing-preference"
        self.rag.save_settings(self.settings)
        self.add(self.a, "doc", "source material")
        self.assertTrue(self.rag.index_once())
        chat_started, second_embed, second_chat, release = [threading.Event() for _ in range(4)]

        def delayed(method, url, data=None, **kwargs):
            if url.endswith("/embeddings") and data["input"] == ["RF second"]:
                second_embed.set()
            if url.endswith("/chat/completions"):
                if chat_started.is_set():
                    second_chat.set()
                else:
                    chat_started.set()
                    self.assertTrue(release.wait(5))
            return self.services(method, url, data, **kwargs)

        with patch("rag.http_json", side_effect=delayed), ThreadPoolExecutor(2) as pool:
            first = pool.submit(self.rag.ask, self.a, "RF first")
            try:
                self.assertTrue(chat_started.wait(2))
                second = pool.submit(self.rag.ask, self.a, "RF second")
                self.assertTrue(second_embed.wait(2))
                self.assertFalse(second_chat.wait(.25), "The per-model cap must hold while the first chat is running.")
            finally:
                release.set()
            self.assertEqual(first.result(3)["model"], "chat")
            self.assertEqual(second.result(3)["model"], "chat")
            self.assertTrue(second_chat.is_set())

        self.settings["embedding_model"] = "missing-embedding"
        self.rag.save_settings(self.settings)
        status = self.rag.status(self.a)
        self.assertEqual(status["state"], "idle")
        self.assertEqual(status["embedding_model"], "embed")
        self.add(self.a, "after-change", "another source")
        self.assertTrue(self.rag.index_once())
        self.assertEqual(len(self.rag.search(self.a, "RF")), 2)

    def test_per_profile_api_key_sent_only_for_its_server(self):
        p = self.settings["profiles"][0]
        backup = dict(p, name="Backup", base_url="http://backup/v1", priority=20)
        self.settings["profiles"].append(backup)
        self.rag.save_settings(self.settings)
        with patch.dict(os.environ, {"RAG_API_KEY": "env-key"}):
            self.assertEqual(self.rag.models(0), ["chat", "embed"])
            self.assertEqual(self.services.auth[-1], None)  # профиль без ключа: env не подставляется (URL != model_base())
        p["api_key"] = "server-a"
        backup["api_key"] = "server-b"
        self.rag.save_settings(self.settings)
        with patch.dict(os.environ, {"RAG_API_KEY": "env-key"}):
            self.rag.models(0)
            self.rag.models(1)
        self.assertEqual(self.services.auth[-2:], ["Bearer server-a", "Bearer server-b"])

    def test_settings_row_missing_imports_config_yaml_and_persists_it(self):
        (self.cat.path.parent / "config.yaml").write_text(
            "servers:\n  - name: GPU\n    address: http://gpu/v1\n    response_model: gpu-chat\n"
            "    embedding_model: gpu-embed\n", encoding="utf-8")
        def drop_row():
            with self.cat.connection(write=True) as db:
                db.execute("DELETE FROM catalog_metadata WHERE key IN ('rag_settings','rag_settings_version')")
        drop_row()
        rag = Rag(self.cat, "http://qdrant")
        self.assertEqual([p["base_url"] for p in rag.settings()["profiles"]], ["http://gpu/v1"])
        with self.cat.connection() as db:
            row = db.execute("SELECT value FROM catalog_metadata WHERE key='rag_settings'").fetchone()
            version = db.execute("SELECT value FROM catalog_metadata WHERE key='rag_settings_version'").fetchone()
        self.assertEqual(json.loads(row[0])["profiles"][0]["base_url"], "http://gpu/v1")
        self.assertEqual(version[0], "3")
        # С строкой YAML больше не перечитывается: правка файла не меняет настройки после рестарта.
        (self.cat.path.parent / "config.yaml").write_text("servers: []\n", encoding="utf-8")
        self.assertEqual([p["base_url"] for p in Rag(self.cat, "http://qdrant").settings()["profiles"]],
                         ["http://gpu/v1"])
        # Без YAML импортируются defaults/env и тоже персистятся.
        (self.cat.path.parent / "config.yaml").unlink()
        drop_row()
        with patch.dict(os.environ, {"RAG_CHAT_MODEL": "env-chat"}):
            restarted = Rag(self.cat, "http://qdrant")
        self.assertEqual(restarted.settings()["chat_model"], "env-chat")
        with self.cat.connection() as db:
            row = db.execute("SELECT value FROM catalog_metadata WHERE key='rag_settings'").fetchone()
        self.assertEqual(json.loads(row[0])["chat_model"], "env-chat")

    def test_fresh_import_copies_env_api_key_on_unique_model_address(self):
        with self.cat.connection(write=True) as db:
            db.execute("DELETE FROM catalog_metadata WHERE key IN ('rag_settings','rag_settings_version')")
        with patch.dict(os.environ, {"RAG_BASE_URL": "http://model/v1", "RAG_API_KEY": "env-secret"}):
            saved = Rag(self.cat, "http://qdrant").settings()
        self.assertEqual(len(saved["profiles"]), 1)
        self.assertEqual(saved["profiles"][0]["base_url"], "http://model/v1")
        self.assertEqual(saved["profiles"][0]["api_key"], "env-secret")

    def test_saved_empty_profiles_survives_restart_and_yaml_is_ignored(self):
        (self.cat.path.parent / "config.yaml").write_text(
            "servers:\n  - name: GPU\n    address: http://gpu/v1\n", encoding="utf-8")
        with self.cat.connection(write=True) as db:
            db.execute("DELETE FROM catalog_metadata WHERE key IN ('rag_settings','rag_settings_version')")
            db.execute("INSERT OR REPLACE INTO catalog_metadata VALUES ('rag_settings',?)",
                       (json.dumps({"qdrant_url": "http://qdrant", "embedding_model": "",
                                    "chat_model": "", "profiles": []}),))
        self.assertEqual(Rag(self.cat, "http://qdrant").settings()["profiles"], [])
        self.assertEqual(Rag(self.cat, "http://qdrant").settings()["profiles"], [])

    def test_broken_config_yaml_does_not_break_startup(self):
        (self.cat.path.parent / "config.yaml").write_text("servers: [", encoding="utf-8")
        with self.cat.connection(write=True) as db:
            db.execute("DELETE FROM catalog_metadata WHERE key IN ('rag_settings','rag_settings_version')")
        rag = Rag(self.cat, "http://qdrant")  # не должно бросать исключение
        cfg = rag.settings()
        self.assertEqual([p["base_url"] for p in cfg["profiles"]],
                         [defaults()["profiles"][0]["base_url"]])
        with self.cat.connection() as db:
            row = db.execute("SELECT value FROM catalog_metadata WHERE key='rag_settings'").fetchone()
        self.assertIsNotNone(row)

    def test_legacy_row_migration_copies_env_key_only_on_unique_address_match(self):
        legacy = {"qdrant_url": "http://qdrant", "embedding_model": "", "chat_model": "",
                  "profiles": [{"name": "A", "base_url": "http://alpha/v1", "api_key": ""},
                               {"name": "B", "base_url": "http://beta/v1", "api_key": ""}]}
        with self.cat.connection(write=True) as db:
            db.execute("DELETE FROM catalog_metadata WHERE key IN ('rag_settings','rag_settings_version')")
            db.execute("INSERT OR REPLACE INTO catalog_metadata VALUES ('rag_settings',?)",
                       (json.dumps(legacy),))
        with patch.dict(os.environ, {"RAG_BASE_URL": "http://alpha/v1", "RAG_API_KEY": "env-secret"}):
            Rag(self.cat, "http://qdrant")
        with self.cat.connection() as db:
            saved = json.loads(db.execute(
                "SELECT value FROM catalog_metadata WHERE key='rag_settings'").fetchone()[0])
            version = db.execute("SELECT value FROM catalog_metadata WHERE key='rag_settings_version'").fetchone()[0]
        self.assertEqual(version, "3")
        self.assertEqual(saved["profiles"][0]["api_key"], "env-secret")
        self.assertEqual(saved["profiles"][1]["api_key"], "")

    def test_legacy_row_migration_skips_key_when_address_is_ambiguous(self):
        profile = {"name": "A", "base_url": "http://same/v1", "api_key": ""}
        legacy = {"qdrant_url": "", "embedding_model": "", "chat_model": "",
                  "profiles": [dict(profile), dict(profile)]}
        with self.cat.connection(write=True) as db:
            db.execute("DELETE FROM catalog_metadata WHERE key IN ('rag_settings','rag_settings_version')")
            db.execute("INSERT OR REPLACE INTO catalog_metadata VALUES ('rag_settings',?)",
                       (json.dumps(legacy),))
        with patch.dict(os.environ, {"RAG_BASE_URL": "http://same/v1", "RAG_API_KEY": "env-secret"}):
            Rag(self.cat, "http://qdrant")
        with self.cat.connection() as db:
            saved = json.loads(db.execute(
                "SELECT value FROM catalog_metadata WHERE key='rag_settings'").fetchone()[0])
            version = db.execute("SELECT value FROM catalog_metadata WHERE key='rag_settings_version'").fetchone()[0]
        self.assertEqual(version, "3")
        self.assertEqual([p["api_key"] for p in saved["profiles"]], ["", ""])

    def test_models_and_indexing_use_only_profile_key_after_migration(self):
        self.settings["profiles"][0]["api_key"] = ""
        self.rag.save_settings(self.settings)
        self.add(self.a, "doc", "source material")
        with patch.dict(os.environ, {"RAG_BASE_URL": "http://model/v1", "RAG_API_KEY": "env-secret"}):
            self.assertEqual(self.rag.models(0), ["chat", "embed"])
            self.assertIsNone(self.services.auth[-1])  # пустой ключ профиля => запрос без Authorization
            self.assertTrue(self.rag.index_once())
            self.assertIsNone(self.services.auth[-1])

    def test_external_qdrant_unset_switch_isolation_and_credentials(self):
        self.add(self.a, "doc", "Text")
        self.services.collections["user_managed"] = {}
        with patch.dict(os.environ, {"QDRANT_URL":"http://trusted", "QDRANT_API_KEY":"test-secret"}):
            rag = Rag(self.cat)
            requests = []
            def observe(method,url,data=None,**kwargs):
                requests.append((url,kwargs.get("headers",{})))
                return self.services(method,url,data,**kwargs)
            with patch("rag.http_json", side_effect=observe):
                rag.save_settings(dict(self.settings,qdrant_url=""))
                self.assertFalse(rag.index_once())
                self.assertEqual(rag.status(self.a)["state"],"unconfigured")
                self.assertIn("Qdrant",rag.status(self.a)["last_error"])
                with self.assertRaises(RagUnavailable):
                    rag.search(self.a,"question")
                self.assertEqual(requests,[])
                rag.save_settings(dict(self.settings,qdrant_url="http://trusted"))
                with patch("rag.http_json",side_effect=RagUnavailable("offline")) as offline:
                    self.assertFalse(rag.index_once())
                    self.assertTrue(all("/collections/" in c.args[1] for c in offline.call_args_list))
                    self.assertEqual(rag.status(self.a)["pending"],1)
                self.assertTrue(rag.index_once())
                first = rag.collection("embed")
                self.assertTrue(any(url.startswith("http://trusted/") and h.get("api-key")=="test-secret"
                                    for url,h in requests))
                rag.save_settings(dict(self.settings,qdrant_url="http://other"))
                self.assertEqual(rag.status(self.a)["pending"],1)
                self.assertTrue(rag.index_once())
                self.assertFalse(rag.index_once())
                second = rag.collection("embed")
                self.assertNotEqual(first,second)
                self.assertFalse(any("api-key" in h for url,h in requests if url.startswith("http://other/")))
                self.assertEqual(set(self.services.collections),{"user_managed",first,second})
                with self.assertRaises(RagUnavailable):
                    rag._q("DELETE",first)
                rag.save_settings(dict(self.settings,qdrant_url="http://trusted"))
                self.assertEqual(rag.status(self.a)["indexed"],1)
                self.assertFalse(rag.index_once())
                rag._verified.clear()
                with patch("rag.http_json",side_effect=RagUnavailable("offline")):
                    self.assertFalse(rag.index_once())
                    self.assertEqual(rag.status(self.a)["state"],"waiting")
