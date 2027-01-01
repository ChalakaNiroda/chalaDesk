import shutil
import unittest
import uuid
from pathlib import Path

from paperdesk.util import find_commented_env_keys

ROOT = Path(__file__).resolve().parent.parent


class TestCommentedKeys(unittest.TestCase):
    def setUp(self):
        self.dir = ROOT / "runtime" / f"env-{uuid.uuid4().hex[:8]}"
        self.dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def write(self, text):
        path = self.dir / ".env"
        path.write_text(text, encoding="utf-8")
        return path

    def test_detects_commented_values(self):
        path = self.write(
            "# BINANCE_API_KEY=abc123\n"
            "#BINANCE_TESTNET_API_SECRET=xyz\n"
            "NVIDIA_API_KEY=nvapi-real\n"
        )
        self.assertEqual(find_commented_env_keys(path), ["BINANCE_API_KEY", "BINANCE_TESTNET_API_SECRET"])

    def test_ignores_empty_and_plain_comments(self):
        path = self.write(
            "# BINANCE_API_KEY=\n"
            "# just a note about API keys\n"
            "BINANCE_API_KEY=loaded\n"
        )
        self.assertEqual(find_commented_env_keys(path), [])

    def test_missing_file_is_empty(self):
        self.assertEqual(find_commented_env_keys(self.dir / "nope.env"), [])
        # BINANCE_API_KEY=abc123


if __name__ == "__main__":
    unittest.main()
