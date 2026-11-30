import pytest

from pheme import healthcheck


@pytest.fixture
def clean_env(monkeypatch):
    for name in ("HUAWEI_HOST", "HUAWEI_USER", "HUAWEI_PASSWORD", "POLL_INTERVAL"):
        monkeypatch.delenv(name, raising=False)
    # No state file by default: the heartbeat check has nothing to judge.
    monkeypatch.setenv("STATE_DB", "/nonexistent/state.db")
    return monkeypatch


def test_missing_password_is_unhealthy(clean_env, capsys):
    assert healthcheck.main() == 1
    assert "HUAWEI_PASSWORD not set" in capsys.readouterr().err


def test_ok_when_cpe_answers(clean_env, capsys, monkeypatch):
    clean_env.setenv("HUAWEI_PASSWORD", "secret")
    captured_args = {}

    class FakeClient:
        def __init__(self, host, user, password, timeout):
            captured_args.update(host=host, user=user, password=password)
            captured_args["timeout"] = timeout

        def sms_count(self):
            return {"LocalInbox": "3"}

    monkeypatch.setattr(healthcheck, "HuaweiClient", FakeClient)

    assert healthcheck.main() == 0
    out = capsys.readouterr().out
    assert "OK: CPE reachable" in out
    assert "LocalInbox" in out
    # Falls back to the documented defaults when host/user are unset.
    # The check must give up well inside Docker's 15 s healthcheck timeout.
    assert captured_args.pop("timeout") == 10.0
    assert captured_args == {"host": "192.168.8.1", "user": "admin", "password": "secret"}


def test_uses_env_host_and_user(clean_env, monkeypatch):
    clean_env.setenv("HUAWEI_PASSWORD", "secret")
    clean_env.setenv("HUAWEI_HOST", "10.0.0.2")
    clean_env.setenv("HUAWEI_USER", "root")
    captured_args = {}

    class FakeClient:
        def __init__(self, host, user, password, timeout):
            captured_args.update(host=host, user=user)

        def sms_count(self):
            return {}

    monkeypatch.setattr(healthcheck, "HuaweiClient", FakeClient)

    assert healthcheck.main() == 0
    assert captured_args == {"host": "10.0.0.2", "user": "root"}


def test_unhealthy_when_client_raises(clean_env, capsys, monkeypatch):
    clean_env.setenv("HUAWEI_PASSWORD", "secret")

    class FakeClient:
        def __init__(self, *args):
            pass

        def sms_count(self):
            raise RuntimeError("connection refused")

    monkeypatch.setattr(healthcheck, "HuaweiClient", FakeClient)

    assert healthcheck.main() == 1
    assert "UNHEALTHY: connection refused" in capsys.readouterr().err


# --- inbound heartbeat ---------------------------------------------------


class ReachableClient:
    def __init__(self, *args):
        pass

    def sms_count(self):
        return {"LocalInbox": "3"}


def _state_with_heartbeat(tmp_path, age_seconds):
    """Create a state file whose inbound heartbeat is ``age_seconds`` old."""
    import datetime

    from pheme.store import Store

    path = str(tmp_path / "state.db")
    store = Store(path)
    stamp = datetime.datetime.now(datetime.UTC) - datetime.timedelta(seconds=age_seconds)
    with store._conn:
        store._set_meta("last_poll", stamp.isoformat())
    store.close()
    return path


def test_ok_when_inbound_loop_polled_recently(clean_env, capsys, monkeypatch, tmp_path):
    clean_env.setenv("HUAWEI_PASSWORD", "secret")
    clean_env.setenv("STATE_DB", _state_with_heartbeat(tmp_path, age_seconds=90))
    monkeypatch.setattr(healthcheck, "HuaweiClient", ReachableClient)

    assert healthcheck.main() == 0
    assert "OK: CPE reachable" in capsys.readouterr().out


def test_unhealthy_when_inbound_loop_is_stuck(clean_env, capsys, monkeypatch, tmp_path):
    """A reachable CPE must not hide a bridge that stopped polling."""
    clean_env.setenv("HUAWEI_PASSWORD", "secret")
    clean_env.setenv("STATE_DB", _state_with_heartbeat(tmp_path, age_seconds=3600))
    monkeypatch.setattr(healthcheck, "HuaweiClient", ReachableClient)

    assert healthcheck.main() == 1
    err = capsys.readouterr().err
    assert "UNHEALTHY" in err
    assert "inbound loop has not polled" in err


def test_stale_threshold_follows_a_long_poll_interval(clean_env, monkeypatch, tmp_path):
    """A bridge polling every 10 min is not stuck after 20 min of silence."""
    clean_env.setenv("HUAWEI_PASSWORD", "secret")
    clean_env.setenv("POLL_INTERVAL", "600")
    clean_env.setenv("STATE_DB", _state_with_heartbeat(tmp_path, age_seconds=1200))
    monkeypatch.setattr(healthcheck, "HuaweiClient", ReachableClient)

    assert healthcheck.main() == 0


def test_invalid_poll_interval_falls_back_to_default(clean_env, monkeypatch, tmp_path):
    clean_env.setenv("HUAWEI_PASSWORD", "secret")
    clean_env.setenv("POLL_INTERVAL", "soon")
    clean_env.setenv("STATE_DB", _state_with_heartbeat(tmp_path, age_seconds=3600))
    monkeypatch.setattr(healthcheck, "HuaweiClient", ReachableClient)

    assert healthcheck.main() == 1


def test_ok_when_state_has_no_heartbeat_yet(clean_env, monkeypatch, tmp_path):
    """A state file from a version without heartbeat is not a stall."""
    from pheme.store import Store

    path = str(tmp_path / "state.db")
    Store(path).close()
    clean_env.setenv("HUAWEI_PASSWORD", "secret")
    clean_env.setenv("STATE_DB", path)
    monkeypatch.setattr(healthcheck, "HuaweiClient", ReachableClient)

    assert healthcheck.main() == 0
