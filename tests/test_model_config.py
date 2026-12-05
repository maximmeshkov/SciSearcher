import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from catalog import Catalog
from rag import Rag, in_window


class ModelConfigTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cat = Catalog(self.root / "catalog.sqlite3")
        self.file = self.root / "config.yaml"
        env = patch.dict(os.environ, {"RAG_CONFIG_FILE": "", "RAG_EMBEDDING_MODEL": "", "RAG_CHAT_MODEL": ""})
        env.start()
        self.addCleanup(env.stop)

    def test_example_uses_existing_scheduler_with_models_and_overnight_window(self):
        sample = Path(__file__).resolve().parents[1] / "config.example.yaml"
        self.file.write_bytes(sample.read_bytes())
        rag = Rag(self.cat, "http://qdrant")
        cfg = rag.settings()
        self.assertEqual(cfg["qdrant_url"], "http://qdrant")
        first, backup = cfg["profiles"]
        self.assertEqual((first["embedding_model"], first["chat_model"]), (cfg["embedding_model"], cfg["chat_model"]))
        self.assertTrue(in_window(first, datetime(2026, 11, 30, 23, tzinfo=timezone.utc)))
        self.assertFalse(in_window(first, datetime(2026, 11, 30, 10, tzinfo=timezone.utc)))
        self.assertEqual((backup["priority"], backup["concurrency"], backup["chat_model"], backup["start"]),
                         (20, 2, "another-chat-model", ""))
        with patch("rag.http_json", return_value={"data": [{"id": "chosen"}]}) as http:
            self.assertEqual(rag.models(1), ["chosen"])
            self.assertEqual(http.call_args.args[:2], ("GET", backup["base_url"] + "/models"))

    def test_mineru_server_fields_reach_the_profile(self):
        self.file.write_text("""
servers:
  - name: "GPU"
    address: "http://model/v1"
    mineru_address: "http://mineru:8001"
    mineru_model: "mineru2.5"
""", encoding="utf-8")
        profile = Rag(self.cat, "http://qdrant").settings()["profiles"][0]
        self.assertEqual((profile["mineru_url"], profile["mineru_model"]), ("http://mineru:8001", "mineru2.5"))

    def test_saved_settings_take_precedence_after_restart_including_invalid_yaml(self):
        self.file.write_text("servers: []", encoding="utf-8")
        rag = Rag(self.cat, "http://qdrant")
        cfg = rag.settings()
        self.assertEqual(cfg["profiles"], [])
        cfg["chat_model"] = "from-ui"
        rag.save_settings(cfg)
        self.file.write_text("!!python/object/apply:builtins.print ['untrusted']", encoding="utf-8")
        self.assertEqual(Rag(self.cat, "http://qdrant").settings()["chat_model"], "from-ui")

    def test_explicit_missing_file_and_invalid_input_report_errors(self):
        self.assertEqual(len(Rag(self.cat, "http://qdrant").settings()["profiles"]), 1)
        with patch.dict(os.environ, {"RAG_CONFIG_FILE": str(self.file)}):
            with self.assertRaisesRegex(ValueError, "не найден"):
                Rag(self.cat).settings()
            for raw in ("servers: [", "version: 2\nservers: []", "servers: [5]", "servers: []\nserverz: []",
                        "servers: [{address: 'http://example.test/v1', active_hour: '08:00-10:00'}]",
                        "servers: [{address: 'http://example.test/v1', active_hours: '-'}]",
                        "!!python/object/apply:builtins.print ['ignored']",
                        "servers: [{address: 'http://example.test/v1', active_hours: '25:00-27:00'}]"):
                with self.subTest(raw=raw):
                    self.file.write_text(raw, encoding="utf-8")
                    with self.assertRaises(ValueError):
                        Rag(self.cat).settings()

    def test_last_observed_status_does_not_permanently_disable_a_server(self):
        self.file.write_text("servers:\n  - address: http://example.test/v1\n    status: offline\n"
                             "    response_model: use_default\n", encoding="utf-8")
        with patch.dict(os.environ, {"RAG_CHAT_MODEL": "env-model"}):
            cfg = Rag(self.cat).settings()
            self.assertEqual(cfg["chat_model"], "env-model")
            self.assertEqual(cfg["profiles"][0]["chat_model"], "env-model")
            self.assertTrue(cfg["profiles"][0]["enabled"])
