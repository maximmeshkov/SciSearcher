"""Compose defaults that decide whether the NAS parses with MinerU or pypdf."""

import unittest
from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[1]


class ComposeDefaultsTest(unittest.TestCase):
    def test_mineru_url_default_applies_when_the_variable_is_empty(self):
        text = (ROOT / "compose.mineru.yaml").read_text(encoding="utf-8")
        self.assertIn("${MINERU_URL:-http://mineru:8000}", text)
        services = yaml.safe_load(text)
        self.assertEqual(services["services"]["scisearcher"]["environment"]["MINERU_URL"],
                         "${MINERU_URL:-http://mineru:8000}")


if __name__ == "__main__":
    unittest.main()
