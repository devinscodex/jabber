"""Tests for conversation auto-titling helpers in server.py."""
import pytest

import server


@pytest.mark.parametrize("msg,expected", [
    ("Can you help me write a PowerShell script to audit stale AD accounts?", "Write PowerShell script"),
    ("how do I reset my password", "Reset password"),
    ("Summarize this quarterly report", "Summarize quarterly report"),
    ("", "New chat"),
    ("   \n  ", "New chat"),
    ("the and of", "The and of"),
    ("Fix CVE-2026-1234 patch\nsecond line ignored", "Fix CVE-2026-1234 patch"),
])
def test_auto_title(msg, expected):
    assert server._auto_title(msg) == expected


@pytest.mark.parametrize("raw,expected", [
    ('"AD Account Audit"', "AD Account Audit"),
    ("Title: Password reset.", "Password reset"),
    ("**Quarterly report summary extra words**", "Quarterly report summary"),
    ("  \n", None),
    (None, None),
    ("'' ", None),
    ("Line one\nLine two", "Line one"),
])
def test_clean_title(raw, expected):
    assert server._clean_title(raw) == expected


def test_llm_title_failure_returns_none(monkeypatch):
    def boom(*a, **k):
        raise OSError("down")
    monkeypatch.setattr(server.urllib.request, "urlopen", boom)
    assert server._llm_title("m", "hello") is None
