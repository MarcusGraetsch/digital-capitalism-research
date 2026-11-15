"""Tests for the candidate selection of data/backfill_fulltext.py.

Focus: which articles the backfill decides to (re)fetch. Two independent
reasons exist — a missing fulltext file, and a file that was never filled
(word_count == 0). They are alternatives. Treating them as requirements
makes --include-missing-words a no-op for exactly the rows it targets.
"""

from __future__ import annotations

import importlib.util
import sqlite3
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]


def _load_backfill():
    """Load data/backfill_fulltext.py as a module (it is a script, not a package)."""
    spec = importlib.util.spec_from_file_location(
        "backfill_fulltext", REPO_ROOT / "data" / "backfill_fulltext.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


backfill = _load_backfill()


@pytest.fixture
def conn() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.execute(
        """
        CREATE TABLE articles (
            id TEXT PRIMARY KEY,
            url TEXT,
            domain TEXT,
            title TEXT,
            category TEXT,
            fulltext_path TEXT,
            word_count INTEGER,
            content_status TEXT
        )
        """
    )
    rows = [
        # no file at all -> always a candidate
        ("a1", "https://x.com/1", "x.com", "T1", "c", None, None, None),
        # file present but empty (word_count == 0) -> candidate ONLY with
        # include_missing_words; this is the row the old AND-join missed.
        ("a2", "https://x.com/2", "x.com", "T2", "c", "/ft/2.md", 0, "labeled"),
        # properly filled -> never a candidate
        ("a3", "https://x.com/3", "x.com", "T3", "c", "/ft/3.md", 500, "success"),
        # terminal status, no file -> needs --include-terminal as well
        ("a4", "https://x.com/4", "x.com", "T4", "c", None, None, "paywall"),
        # terminal status AND empty file -> both flags required
        (
            "a5",
            "https://x.com/5",
            "x.com",
            "T5",
            "c",
            "/ft/5.md",
            0,
            "paywall",
        ),
    ]
    conn.executemany(
        "INSERT INTO articles VALUES (?,?,?,?,?,?,?,?)",
        rows,
    )
    conn.commit()
    return conn


def _ids(candidates: list[dict]) -> set[str]:
    return {c["id"] for c in candidates}


class TestFetchCandidates:
    def test_missing_fulltext_is_candidate(self, conn):
        assert "a1" in _ids(backfill.fetch_candidates(conn, None, [], False, False))

    def test_filled_article_is_never_candidate(self, conn):
        assert "a3" not in _ids(backfill.fetch_candidates(conn, None, [], True, True))

    def test_empty_file_is_not_candidate_without_the_flag(self, conn):
        # word_count == 0 but the flag is off -> only rows without a file count
        assert "a2" not in _ids(backfill.fetch_candidates(conn, None, [], False, False))

    def test_empty_file_is_candidate_with_the_flag(self, conn):
        # Regression: the OR-join must surface rows that have a fulltext_path
        # AND word_count == 0. The old AND-join made this unreachable.
        assert "a2" in _ids(backfill.fetch_candidates(conn, None, [], True, False))

    def test_terminal_status_excluded_without_the_flag(self, conn):
        assert "a4" not in _ids(backfill.fetch_candidates(conn, None, [], True, False))

    def test_terminal_status_included_with_the_flag(self, conn):
        ids = _ids(backfill.fetch_candidates(conn, None, [], True, True))
        assert "a4" in ids

    def test_both_flags_required_for_terminal_and_empty(self, conn):
        assert "a5" not in _ids(backfill.fetch_candidates(conn, None, [], True, False))
        assert "a5" in _ids(backfill.fetch_candidates(conn, None, [], True, True))

    def test_domain_filter(self, conn):
        conn.execute("UPDATE articles SET domain = 'y.com' WHERE id = 'a1'")
        conn.commit()
        ids = _ids(backfill.fetch_candidates(conn, None, ["x.com"], True, True))
        assert "a1" not in ids

    def test_limit_is_applied(self, conn):
        candidates = backfill.fetch_candidates(conn, 2, [], True, True)
        assert len(candidates) == 2
