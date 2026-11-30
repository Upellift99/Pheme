import datetime
import sqlite3

from pheme.store import Store, read_last_poll


def test_dedup(tmp_path):
    store = Store(str(tmp_path / "state.db"))
    assert store.is_relayed(5) is False
    store.mark_relayed(5, "+33612345678", "2026-06-30 10:00:00")
    assert store.is_relayed(5) is True
    # Marking again is idempotent.
    store.mark_relayed(5, "+33612345678", "2026-06-30 10:00:00")
    assert store.is_relayed(5) is True


def test_dedup_survives_reopen(tmp_path):
    path = str(tmp_path / "state.db")
    store = Store(path)
    store.mark_relayed(42, "+33600000000", "2026-06-30 10:00:00")
    store.close()
    # A container restart must not re-relay already-seen messages.
    reopened = Store(path)
    assert reopened.is_relayed(42) is True


def test_last_inbound_phone_tracks_latest(tmp_path):
    store = Store(str(tmp_path / "state.db"))
    assert store.last_inbound_phone() is None
    store.mark_relayed(1, "+111", "d1")
    store.mark_relayed(2, "+222", "d2")
    assert store.last_inbound_phone() == "+222"


def test_sync_token_roundtrip(tmp_path):
    store = Store(str(tmp_path / "state.db"))
    assert store.get_sync_token() is None
    store.set_sync_token("s_abc_123")
    assert store.get_sync_token() == "s_abc_123"
    store.set_sync_token("s_def_456")
    assert store.get_sync_token() == "s_def_456"


def test_last_poll_roundtrip_through_read_only_reader(tmp_path):
    path = str(tmp_path / "state.db")
    store = Store(path)
    assert read_last_poll(path) is None  # nothing recorded yet

    before = datetime.datetime.now(datetime.UTC)
    store.touch_last_poll()
    stamp = read_last_poll(path)  # read while the bridge still holds the file

    assert stamp is not None
    assert before <= stamp <= datetime.datetime.now(datetime.UTC)
    store.close()


def test_read_last_poll_unknown_when_no_state_file(tmp_path):
    assert read_last_poll(str(tmp_path / "missing.db")) is None
    # The reader is read-only: it must not create the file as a side effect.
    assert not (tmp_path / "missing.db").exists()


def test_read_last_poll_unknown_when_file_is_not_a_state_db(tmp_path):
    path = tmp_path / "state.db"
    sqlite3.connect(path).close()  # valid SQLite file, no ``meta`` table
    assert read_last_poll(str(path)) is None


def test_read_last_poll_unknown_when_value_is_garbage(tmp_path):
    path = str(tmp_path / "state.db")
    store = Store(path)
    with store._conn:
        store._set_meta("last_poll", "not-a-date")
    store.close()
    assert read_last_poll(path) is None
