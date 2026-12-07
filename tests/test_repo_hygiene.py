"""Checks that nothing secret or personal is committed to this repository.

These look at every file git tracks and at every commit in the history, so
they also catch something that was committed and later deleted.
"""
from __future__ import annotations

import re
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

TOKEN_RE = re.compile(rb"\b\d{8,10}:[A-Za-z0-9_-]{35}\b")      # a real Telegram bot token
EMAIL_RE = re.compile(rb"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
USER_PATH_RE = re.compile(rb"(?i)(?:[A-Z]:[\\/]+Users[\\/]+|/home/|/Users/)([^\\/\s\"'<>]+)")
ALLOWED_EMAIL = re.compile(rb"(?:@users\.noreply\.github\.com|^noreply@anthropic\.com)$")
FAKE_TEST_EMAIL = re.compile(rb"@(?:evil\.com|example\.(?:com|org))$")  # fixtures in tests/
ALLOWED_PATH_USERS = {b"you", b"me", b"name", b"<you>", b"<name>"}
SECRET_FILES = {"config.json", "state.json", "inbox.jsonl", "synchro.log"}


def git(*args: str) -> bytes:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, check=True).stdout


def in_git_repo() -> bool:
    if not shutil.which("git") or not (ROOT / ".git").exists():
        return False
    try:
        git("rev-parse", "HEAD")
        return True
    except subprocess.CalledProcessError:
        return False


def all_blobs():
    """(commit, path, content) for every file version in the history."""
    seen = set()
    for commit in git("rev-list", "--all").decode().split():
        for line in git("ls-tree", "-r", commit).decode().splitlines():
            meta, path = line.split("\t", 1)
            sha = meta.split()[2]
            if sha in seen:
                continue
            seen.add(sha)
            yield commit, path, git("cat-file", "-p", sha)


@unittest.skipUnless(in_git_repo(), "not a git checkout")
class TestRepoHygiene(unittest.TestCase):
    def test_no_bot_token_anywhere_in_history(self):
        for commit, path, data in all_blobs():
            if "tests/" in path:  # tests use an obviously fake token
                data = data.replace(b"1234567890:AAFakeTokenForTestsOnly_abcdefghijklmn", b"")
            self.assertIsNone(TOKEN_RE.search(data), f"bot token in {path} @ {commit[:8]}")

    def test_no_personal_emails_in_files(self):
        for commit, path, data in all_blobs():
            for m in EMAIL_RE.finditer(data):
                if path.startswith("tests/") and FAKE_TEST_EMAIL.search(m.group()):
                    continue
                self.assertRegex(m.group(), ALLOWED_EMAIL,
                                 f"email address in {path} @ {commit[:8]}")

    def test_no_personal_home_paths_in_files(self):
        for commit, path, data in all_blobs():
            if path.startswith("tests/"):
                continue
            for m in USER_PATH_RE.finditer(data):
                self.assertIn(m.group(1).lower(), ALLOWED_PATH_USERS,
                              f"user home path in {path} @ {commit[:8]}: {m.group()!r}")

    def test_commit_identities_are_github_noreply(self):
        log = git("log", "--all", "--format=%ae%n%ce").split()
        for email in set(log):
            self.assertRegex(email, ALLOWED_EMAIL, "a commit exposes a personal email")

    def test_no_commit_message_contains_secrets(self):
        msgs = git("log", "--all", "--format=%B")
        self.assertIsNone(TOKEN_RE.search(msgs))
        for m in EMAIL_RE.finditer(msgs):
            self.assertRegex(m.group(), ALLOWED_EMAIL)

    def test_local_state_files_never_committed(self):
        paths = git("log", "--all", "--name-only", "--format=").decode().split()
        for p in paths:
            self.assertNotIn(Path(p).name, SECRET_FILES, f"{p} was committed")
            self.assertNotIn(".claude-synchro", p)

    def test_gitignore_covers_local_state(self):
        ignore = (ROOT / ".gitignore").read_text(encoding="utf-8")
        for pat in ("config.json", ".claude-synchro/"):
            self.assertIn(pat, ignore)


if __name__ == "__main__":
    unittest.main()
