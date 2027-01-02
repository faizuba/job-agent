"""
Tests for load_env_file() in main.py: how your API key and settings get from .env into
the program. No AI, no internet, and your real .env is never read.

Each test writes a throwaway .env in a temp folder and runs the loader with a clean,
fake environment (mock.patch.dict), so nothing leaks into your shell or other tests.
"""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import main


class LoadEnvFileTests(unittest.TestCase):
    def load(self, content: bytes | str, shell: dict | None = None) -> dict:
        """Write `content` to a temp .env, load it into a fake environment that starts as
        `shell`, and return what the environment ended up holding."""
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)           # deletes the folder and the .env in it
        path = Path(folder.name) / ".env"
        if isinstance(content, str):
            content = content.encode("utf-8")
        path.write_bytes(content)
        with mock.patch.dict(os.environ, shell or {}, clear=True):
            main.load_env_file(path)
            return dict(os.environ)

    def test_reads_plain_lines_and_skips_comments(self):
        env = self.load("# my secrets\n\nANTHROPIC_API_KEY=sk-ant-abc\nAGENT_MODEL=claude-haiku-5-5\n")
        self.assertEqual(env, {"ANTHROPIC_API_KEY": "sk-ant-abc", "AGENT_MODEL": "claude-haiku-5-5"})

    def test_strips_spaces_and_quotes(self):
        env = self.load('ANTHROPIC_API_KEY = "sk-ant-abc"\nAGENT_MODEL=\'claude-haiku-5-5\'\n')
        self.assertEqual(env["ANTHROPIC_API_KEY"], "sk-ant-abc")
        self.assertEqual(env["AGENT_MODEL"], "claude-haiku-5-5")

    def test_export_prefix(self):
        """`export KEY=value` is how many guides write .env, so `source .env` also works."""
        env = self.load("export ANTHROPIC_API_KEY=sk-ant-abc\n")
        self.assertEqual(env, {"ANTHROPIC_API_KEY": "sk-ant-abc"})

    def test_byte_order_mark_is_ignored(self):
        """Some Windows editors save "UTF-8 with BOM": three invisible bytes before the first line."""
        env = self.load(b"\xef\xbb\xbfANTHROPIC_API_KEY=sk-ant-abc\r\n")
        self.assertEqual(env, {"ANTHROPIC_API_KEY": "sk-ant-abc"})

    def test_empty_value_is_skipped(self):
        """AGENT_MODEL= must not replace agent.py's default model with an empty name."""
        env = self.load("AGENT_MODEL=\nANTHROPIC_API_KEY=sk-ant-abc\n")
        self.assertNotIn("AGENT_MODEL", env)

    def test_later_key_wins_over_earlier_empty_one(self):
        """setup.sh appends the key; an empty line above it must not hide it."""
        env = self.load("ANTHROPIC_API_KEY=\nANTHROPIC_API_KEY=sk-ant-abc\n")
        self.assertEqual(env["ANTHROPIC_API_KEY"], "sk-ant-abc")

    def test_shell_value_wins(self):
        env = self.load("ANTHROPIC_API_KEY=sk-ant-file\n", shell={"ANTHROPIC_API_KEY": "sk-ant-shell"})
        self.assertEqual(env["ANTHROPIC_API_KEY"], "sk-ant-shell")

    def test_empty_shell_value_does_not_hide_the_file(self):
        env = self.load("ANTHROPIC_API_KEY=sk-ant-file\n", shell={"ANTHROPIC_API_KEY": ""})
        self.assertEqual(env["ANTHROPIC_API_KEY"], "sk-ant-file")

    def test_lines_without_equals_are_ignored(self):
        env = self.load("this is not a setting\n=no-name\nANTHROPIC_API_KEY=sk-ant-abc\n")
        self.assertEqual(env, {"ANTHROPIC_API_KEY": "sk-ant-abc"})

    def test_missing_file_does_nothing(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            main.load_env_file(Path(tempfile.gettempdir()) / "no-such-folder" / ".env")
            self.assertEqual(dict(os.environ), {})


if __name__ == "__main__":
    unittest.main()
