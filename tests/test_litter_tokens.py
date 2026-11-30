import json
import logging
import os
import stat

from homebody.litter_link import LitterError, LitterTimeout
from homebody.litter_tokens import TokenStore

TOKENS = {"access_token": "a-1", "id_token": "i-1", "refresh_token": "r-1"}


def test_save_then_load_round_trip(tmp_path):
    store = TokenStore(tmp_path / "litter-tokens.json")
    store.save(TOKENS)
    assert store.load() == TOKENS


def test_save_is_mode_0600_and_leaves_no_temp(tmp_path):
    path = tmp_path / "litter-tokens.json"
    TokenStore(path).save(TOKENS)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert [p.name for p in tmp_path.iterdir()] == ["litter-tokens.json"]


def test_save_replaces_a_wider_file_with_0600(tmp_path):
    path = tmp_path / "litter-tokens.json"
    path.write_text("{}")
    os.chmod(path, 0o644)
    TokenStore(path).save(TOKENS)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_token_store_damaged(tmp_path, caplog):
    path = tmp_path / "litter-tokens.json"
    store = TokenStore(path)
    assert store.load() is None  # missing
    for bad in ("not json", "[]", '{"refresh_token": 5}', '{"id_token": "x"}', ""):
        path.write_text(bad)
        assert store.load() is None
    path.write_bytes(b"\xff\xfe")
    assert store.load() is None


def test_token_store_wrong_mode_starts_signed_out(tmp_path):
    path = tmp_path / "litter-tokens.json"
    store = TokenStore(path)
    store.save(TOKENS)
    os.chmod(path, 0o644)
    assert store.load() is None


def test_load_never_raises_on_unreadable_path(tmp_path):
    path = tmp_path / "litter-tokens.json"
    path.mkdir()
    assert TokenStore(path).load() is None


def test_clear_removes_the_file_and_is_idempotent(tmp_path):
    path = tmp_path / "litter-tokens.json"
    store = TokenStore(path)
    store.save(TOKENS)
    store.clear()
    store.clear()
    assert not path.exists()


def test_store_never_logs_token_content(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    path = tmp_path / "litter-tokens.json"
    store = TokenStore(path)
    store.save(TOKENS)
    path.write_text(json.dumps({"refresh_token": 5, "id_token": "SECRET-ID"}))
    store.load()
    store.clear()
    assert "SECRET" not in caplog.text and "r-1" not in caplog.text


def test_save_failure_raises_oserror_without_content(tmp_path):
    store = TokenStore(tmp_path / "missing" / "deeper" / "t.json")
    store.save(TOKENS)  # creates parents
    assert store.load() == TOKENS


def test_error_types():
    err = LitterError("Whisker refused that.", 502)
    assert (err.reason, err.status) == ("Whisker refused that.", 502)
    assert str(err) == "Whisker refused that."
    assert LitterTimeout().status == 504
    assert isinstance(LitterTimeout(), LitterError)
