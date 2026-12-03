"""Unit tests for the per-user UI prefs (theme/texture) helpers in server.py."""
import json
import tempfile
import time
from pathlib import Path

import pytest

import server


@pytest.fixture(autouse=True)
def prefs_file(monkeypatch):
    with tempfile.TemporaryDirectory() as d:
        monkeypatch.setattr(server, "USER_PREFS_PATH", Path(d) / "user_prefs.json")
        yield


def test_empty_view():
    assert server._prefs_view("a_x.com") == {"theme": None, "texture": None, "suggestion": None}


def test_user_update_roundtrip_and_isolation():
    server._prefs_apply_user_update("a", {"theme": "tokyo-dark", "texture": "dots"})
    server._prefs_apply_user_update("b", {"theme": "pine2-light"})
    assert server._prefs_view("a")["theme"] == "tokyo-dark"
    assert server._prefs_view("a")["texture"] == "dots"
    assert server._prefs_view("b")["theme"] == "pine2-light"
    assert server._prefs_view("b")["texture"] is None


@pytest.mark.parametrize("payload", [{"theme": "dracula-dark"}, {"theme": "../x"}, {"texture": "lines"}, {"ack_suggestion": "1"}, {"ack_suggestion": True}])
def test_invalid_rejected_and_nothing_written(payload):
    with pytest.raises(ValueError):
        server._prefs_apply_user_update("a", payload)
    assert not server.USER_PREFS_PATH.exists()


def test_suggestion_applied_once():
    server._prefs_suggest("a", "slate")
    v = server._prefs_view("a")["suggestion"]
    assert v["family"] == "slate"
    server._prefs_apply_user_update("a", {"theme": "slate-dark", "ack_suggestion": v["ts"]})
    assert server._prefs_view("a")["suggestion"] is None
    server._prefs_apply_user_update("a", {"theme": "tokyo-dark"})
    assert server._prefs_view("a")["suggestion"] is None
    assert server._prefs_view("a")["theme"] == "tokyo-dark"


def test_new_suggestion_after_ack_is_pending_again():
    server._prefs_suggest("a", "slate")
    ts = server._prefs_view("a")["suggestion"]["ts"]
    server._prefs_apply_user_update("a", {"ack_suggestion": ts})
    time.sleep(0.01)
    server._prefs_suggest("a", "pine2")
    assert server._prefs_view("a")["suggestion"]["family"] == "pine2"


def test_suggest_clear_and_invalid_family():
    server._prefs_suggest("a", "slate")
    server._prefs_suggest("a", None)
    assert server._prefs_view("a")["suggestion"] is None
    with pytest.raises(ValueError):
        server._prefs_suggest("a", "dracula")


def test_admin_summary_counts():
    server._prefs_apply_user_update("a", {"theme": "tokyo-dark"})
    server._prefs_apply_user_update("b", {"theme": "tokyo-dark"})
    server._prefs_apply_user_update("c", {"theme": "slate-light"})
    server._prefs_suggest("c", "pine2")
    s = server._prefs_admin_summary()
    assert s["counts"] == {"tokyo-dark": 2, "slate-light": 1}
    assert s["users"]["c"]["suggestion_pending"] is True


def test_corrupt_file_reads_as_empty_and_recovers():
    server.USER_PREFS_PATH.write_text("{not json")
    assert server._prefs_view("a")["theme"] is None
    server._prefs_apply_user_update("a", {"theme": "slate-dark"})
    assert json.loads(server.USER_PREFS_PATH.read_text())["a"]["theme"] == "slate-dark"


def test_suggestion_mode():
    server._prefs_suggest("a", "slate", "light")
    assert server._prefs_view("a")["suggestion"]["mode"] == "light"
    server._prefs_suggest("a", "slate")
    assert server._prefs_view("a")["suggestion"]["mode"] is None
    with pytest.raises(ValueError):
        server._prefs_suggest("a", "slate", "sepia")
    assert server._prefs_admin_summary()["users"]["a"]["suggestion"] == "slate"
    server._prefs_suggest("a", "pine2", "dark")
    assert server._prefs_admin_summary()["users"]["a"]["suggestion"] == "pine2-dark"


def test_legacy_theme_ids_migrate():
    server._prefs_apply_user_update("a", {"theme": "martin-dark"})
    server._prefs_apply_user_update("b", {"theme": "mono-light"})
    assert server._prefs_view("a")["theme"] == "std2-dark"
    assert server._prefs_view("b")["theme"] == "std2-light"
    server.USER_PREFS_PATH.write_text('{"c": {"theme": "martin-light"}}')
    assert server._prefs_view("c")["theme"] == "std2-light"
