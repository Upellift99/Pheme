import asyncio
import threading
import time

import pytest

from pheme import loops
from pheme.config import Config
from pheme.huawei_client import CpeTimeoutError, Sms
from pheme.matrix_client import MatrixMessage

BOT = "@phemebot:example.org"
USER = "@alice:example.org"


def make_cfg(**overrides):
    base = dict(
        huawei_host="192.168.8.1",
        huawei_user="admin",
        huawei_password="pw",
        matrix_homeserver="https://matrix.example.org",
        matrix_token="tok",
        matrix_user_id=BOT,
        matrix_room_id="!room:example.org",
        poll_interval=60,
        state_db=":memory:",
        mark_as_read=False,
        delete_after_relay=False,
        allow_outbound=True,
        alert_after_failures=5,
        log_level="INFO",
        # Les tests n'ont pas de CPE à ménager : pas d'attente entre envois ni
        # avant un nouvel essai. L'espacement lui-même est testé plus bas.
        send_min_interval=0.0,
        send_retries=1,
        send_retry_delay=0.0,
    )
    base.update(overrides)
    return Config(**base)


def sms(index, phone="+33612345678", content="hi", date="2026-07-01", unread=True):
    return Sms(index=index, phone=phone, content=content, date=date, unread=unread)


class FakeHuawei:
    def __init__(self):
        self.inbox = []
        self.list_error = None
        self.finalize_calls = []
        self.sent = []
        self.send_result = "OK"
        self.send_error = None

    def list_inbox(self):
        if self.list_error is not None:
            raise self.list_error
        return list(self.inbox)

    def finalize(self, read_indices, delete_indices):
        self.finalize_calls.append((read_indices, delete_indices))

    def send_sms(self, number, text):
        if self.send_error is not None:
            raise self.send_error
        self.sent.append((number, text))
        return self.send_result


class FakeMatrix:
    def __init__(self):
        self.relayed = []
        self.notifications = []
        self.initial_side_effects = None
        self.initial_calls = 0
        self.sync_side_effects = []
        self.sync_calls = 0

    async def relay_sms(self, s):
        self.relayed.append(s)
        return "$evt"

    async def notify(self, text):
        self.notifications.append(text)

    async def initial_sync_token(self):
        self.initial_calls += 1
        if self.initial_side_effects:
            effect = self.initial_side_effects.pop(0)
            if isinstance(effect, BaseException):
                raise effect
            return effect
        return "s0"

    async def sync(self, since):
        self.sync_calls += 1
        if self.sync_side_effects:
            effect = self.sync_side_effects.pop(0)
            if isinstance(effect, BaseException):
                raise effect
            return effect
        raise asyncio.CancelledError


class FakeStore:
    def __init__(self, sync_token=None, last_phone=None):
        self.relayed_indices = set()
        self.marks = []
        self.sync_token = sync_token
        self.last_phone = last_phone
        self.poll_touches = 0

    def touch_last_poll(self):
        self.poll_touches += 1

    def is_relayed(self, index):
        return index in self.relayed_indices

    def mark_relayed(self, index, phone, date):
        self.marks.append((index, phone, date))
        self.relayed_indices.add(index)
        self.last_phone = phone

    def get_sync_token(self):
        return self.sync_token

    def set_sync_token(self, token):
        self.sync_token = token

    def last_inbound_phone(self):
        return self.last_phone


@pytest.fixture
def record_sleep(monkeypatch):
    """Replace asyncio.sleep with a recorder that stops loops after one call."""
    calls = []

    async def fake_sleep(delay):
        calls.append(delay)
        raise asyncio.CancelledError

    monkeypatch.setattr(loops.asyncio, "sleep", fake_sleep)
    return calls


@pytest.fixture
def stop_after(monkeypatch):
    """Return an installer that stops the loop after ``n`` sleeps."""

    def install(n):
        calls = []

        async def fake_sleep(delay):
            calls.append(delay)
            if len(calls) >= n:
                raise asyncio.CancelledError

        monkeypatch.setattr(loops.asyncio, "sleep", fake_sleep)
        return calls

    return install


@pytest.fixture
def quiet_sleep(monkeypatch):
    """Replace asyncio.sleep with a no-op recorder (loops broken elsewhere)."""
    calls = []

    async def fake_sleep(delay):
        calls.append(delay)

    monkeypatch.setattr(loops.asyncio, "sleep", fake_sleep)
    return calls


# --- Backoff -----------------------------------------------------------


def test_backoff_grows_exponentially_and_caps():
    backoff = loops.Backoff(base=5.0, factor=2.0, maximum=20.0)
    assert backoff.next() == 5.0
    assert backoff.next() == 10.0
    assert backoff.next() == 20.0
    assert backoff.next() == 20.0  # capped


def test_backoff_reset_restarts_sequence():
    backoff = loops.Backoff(base=5.0, factor=2.0, maximum=300.0)
    backoff.next()
    backoff.next()
    backoff.reset()
    assert backoff.next() == 5.0


# --- inbound_loop ------------------------------------------------------


def test_inbound_relays_new_and_skips_relayed(record_sleep):
    huawei = FakeHuawei()
    huawei.inbox = [sms(1), sms(2)]
    matrix = FakeMatrix()
    store = FakeStore()
    store.relayed_indices.add(2)  # already relayed
    cfg = make_cfg()

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(loops.inbound_loop(cfg, huawei, matrix, store))

    assert [s.index for s in matrix.relayed] == [1]
    assert store.marks == [(1, "+33612345678", "2026-07-01")]
    assert huawei.finalize_calls == []  # flags off
    assert record_sleep == [60]  # poll_interval


def test_inbound_finalizes_read_and_delete(record_sleep):
    huawei = FakeHuawei()
    huawei.inbox = [sms(1, unread=True), sms(2, unread=False)]
    matrix = FakeMatrix()
    store = FakeStore()
    cfg = make_cfg(mark_as_read=True, delete_after_relay=True)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(loops.inbound_loop(cfg, huawei, matrix, store))

    # Only unread messages are marked read; all relayed ones are deleted.
    assert huawei.finalize_calls == [([1], [1, 2])]


def test_inbound_backs_off_on_error(record_sleep):
    huawei = FakeHuawei()
    huawei.list_error = RuntimeError("cpe down")
    matrix = FakeMatrix()
    store = FakeStore()

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(loops.inbound_loop(make_cfg(), huawei, matrix, store))

    assert record_sleep == [5.0]  # first backoff delay
    assert matrix.relayed == []


# --- inbound_loop health alerting --------------------------------------


class FlakyHuawei(FakeHuawei):
    """Fails ``fail_times`` polls, then succeeds."""

    def __init__(self, fail_times):
        super().__init__()
        self.remaining = fail_times

    def list_inbox(self):
        if self.remaining > 0:
            self.remaining -= 1
            raise RuntimeError("cpe down")
        return list(self.inbox)


class BrokenMatrix(FakeMatrix):
    async def notify(self, text):
        raise RuntimeError("homeserver down")


def test_inbound_alerts_room_after_threshold(stop_after):
    huawei = FakeHuawei()
    huawei.list_error = RuntimeError("cpe down")
    matrix = FakeMatrix()
    stop_after(3)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(
            loops.inbound_loop(make_cfg(alert_after_failures=3), huawei, matrix, FakeStore())
        )

    assert len(matrix.notifications) == 1
    assert matrix.notifications[0].startswith("⚠️")
    assert "3 consecutive poll failures" in matrix.notifications[0]
    assert "RuntimeError: cpe down" in matrix.notifications[0]


def test_inbound_stays_quiet_below_threshold(stop_after):
    huawei = FakeHuawei()
    huawei.list_error = RuntimeError("cpe down")
    matrix = FakeMatrix()
    stop_after(3)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(
            loops.inbound_loop(make_cfg(alert_after_failures=5), huawei, matrix, FakeStore())
        )

    assert matrix.notifications == []


def test_inbound_alerts_only_once_per_outage(stop_after):
    huawei = FakeHuawei()
    huawei.list_error = RuntimeError("cpe down")
    matrix = FakeMatrix()
    stop_after(6)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(
            loops.inbound_loop(make_cfg(alert_after_failures=2), huawei, matrix, FakeStore())
        )

    assert len(matrix.notifications) == 1  # not one per failed cycle


def test_inbound_reports_recovery_after_alerting(stop_after):
    matrix = FakeMatrix()
    stop_after(3)  # two backoff sleeps, then one poll_interval sleep

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(
            loops.inbound_loop(
                make_cfg(alert_after_failures=2), FlakyHuawei(2), matrix, FakeStore()
            )
        )

    assert len(matrix.notifications) == 2
    assert matrix.notifications[0].startswith("⚠️")
    assert matrix.notifications[1].startswith("✅")
    assert "resumed after 2 failed poll(s)" in matrix.notifications[1]


def test_inbound_no_recovery_message_without_prior_alert(stop_after):
    matrix = FakeMatrix()
    stop_after(2)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(
            loops.inbound_loop(
                make_cfg(alert_after_failures=5), FlakyHuawei(1), matrix, FakeStore()
            )
        )

    assert matrix.notifications == []


def test_inbound_alerting_disabled_by_zero(stop_after):
    huawei = FakeHuawei()
    huawei.list_error = RuntimeError("cpe down")
    matrix = FakeMatrix()
    stop_after(4)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(
            loops.inbound_loop(make_cfg(alert_after_failures=0), huawei, matrix, FakeStore())
        )

    assert matrix.notifications == []


def test_inbound_survives_matrix_failure_while_alerting(stop_after):
    huawei = FakeHuawei()
    huawei.list_error = RuntimeError("cpe down")
    calls = stop_after(4)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(
            loops.inbound_loop(
                make_cfg(alert_after_failures=2), huawei, BrokenMatrix(), FakeStore()
            )
        )

    # A dead homeserver must not add a second failure on top of the CPE outage.
    assert len(calls) == 4


def test_inbound_leaves_a_heartbeat_every_cycle_even_when_failing(stop_after):
    """The healthcheck tells a stuck loop from a failing one by this heartbeat."""
    huawei = FakeHuawei()
    huawei.list_error = RuntimeError("cpe down")
    store = FakeStore()
    stop_after(3)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(loops.inbound_loop(make_cfg(), huawei, FakeMatrix(), store))

    assert store.poll_touches == 3


def test_inbound_counts_a_hung_cpe_as_a_failure_and_alerts(stop_after):
    """A CPE call that never returns must become a reported outage, not silence."""
    release = threading.Event()

    class HungHuawei(FakeHuawei):
        def list_inbox(self):
            release.wait(0.3)  # stands for a socket that never answers
            return []

    matrix = FakeMatrix()
    gate = loops.CpeGate(min_send_interval=0.0, op_timeout=0.02)
    stop_after(2)

    try:
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(
                loops.inbound_loop(
                    make_cfg(alert_after_failures=2), HungHuawei(), matrix, FakeStore(), gate
                )
            )
    finally:
        release.set()

    assert len(matrix.notifications) == 1
    assert "CpeTimeoutError" in matrix.notifications[0]
    assert "still running after 0.02s" in matrix.notifications[0]


# --- outbound_loop -----------------------------------------------------


def test_outbound_disabled_returns_immediately():
    matrix = FakeMatrix()
    cfg = make_cfg(allow_outbound=False)
    asyncio.run(loops.outbound_loop(cfg, FakeHuawei(), matrix, FakeStore()))
    assert matrix.sync_calls == 0
    assert matrix.notifications == []


def test_outbound_fetches_initial_token_with_retry(quiet_sleep):
    matrix = FakeMatrix()
    matrix.initial_side_effects = [RuntimeError("transient"), "s1"]
    store = FakeStore(sync_token=None)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(loops.outbound_loop(make_cfg(), FakeHuawei(), matrix, store))

    assert matrix.initial_calls == 2
    assert store.sync_token == "s1"
    assert quiet_sleep == [5.0]  # one backoff during the retry


def test_outbound_processes_messages_and_advances_token(quiet_sleep):
    matrix = FakeMatrix()
    msg = MatrixMessage(event_id="$1", sender=USER, body="just chatting")
    matrix.sync_side_effects = [("s1", [msg])]
    store = FakeStore(sync_token="s0")

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(loops.outbound_loop(make_cfg(), FakeHuawei(), matrix, store))

    assert matrix.sync_calls == 2  # one that returns, one that stops
    assert store.sync_token == "s1"


def test_outbound_backs_off_on_sync_error(quiet_sleep):
    matrix = FakeMatrix()
    # First sync raises a transient error, second stops the loop.
    matrix.sync_side_effects = [RuntimeError("sync boom")]
    store = FakeStore(sync_token="s0")

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(loops.outbound_loop(make_cfg(), FakeHuawei(), matrix, store))

    assert quiet_sleep == [5.0]  # backoff after the error


def test_outbound_initial_token_propagates_cancellation(quiet_sleep):
    matrix = FakeMatrix()
    matrix.initial_side_effects = [asyncio.CancelledError()]
    store = FakeStore(sync_token=None)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(loops.outbound_loop(make_cfg(), FakeHuawei(), matrix, store))

    assert matrix.initial_calls == 1
    assert quiet_sleep == []  # cancellation is re-raised, not backed off


# --- _handle_message ---------------------------------------------------


def handle(cfg, huawei, matrix, store, body, sender=USER):
    msg = MatrixMessage(event_id="$e", sender=sender, body=body)
    asyncio.run(loops._handle_message(cfg, huawei, matrix, store, msg))


def test_handle_ignores_non_command():
    matrix, huawei = FakeMatrix(), FakeHuawei()
    handle(make_cfg(), huawei, matrix, FakeStore(), "hello room")
    assert matrix.notifications == []
    assert huawei.sent == []


def test_handle_own_message_ignored():
    matrix, huawei = FakeMatrix(), FakeHuawei()
    handle(make_cfg(), huawei, matrix, FakeStore(), "!sms +33612345678 hi", sender=BOT)
    assert huawei.sent == []


def test_handle_usage_notifies():
    matrix = FakeMatrix()
    handle(make_cfg(), FakeHuawei(), matrix, FakeStore(), "!sms")
    assert matrix.notifications
    assert "Usage" in matrix.notifications[0]


def test_handle_reply_without_previous_sender():
    matrix = FakeMatrix()
    handle(make_cfg(), FakeHuawei(), matrix, FakeStore(last_phone=None), "!reply hi")
    assert matrix.notifications == ["No previous inbound sender to reply to."]


def test_handle_reply_uses_last_inbound_phone():
    matrix, huawei = FakeMatrix(), FakeHuawei()
    handle(make_cfg(), huawei, matrix, FakeStore(last_phone="+33111111111"), "!reply on my way")
    assert huawei.sent == [("+33111111111", "on my way")]
    assert matrix.notifications and matrix.notifications[0].startswith("✅")


def test_handle_send_sms_success():
    matrix, huawei = FakeMatrix(), FakeHuawei()
    handle(make_cfg(), huawei, matrix, FakeStore(), "!sms +33612345678 Hello")
    assert huawei.sent == [("+33612345678", "Hello")]
    assert matrix.notifications[0].startswith("✅")


def test_handle_send_sms_unexpected_response():
    matrix, huawei = FakeMatrix(), FakeHuawei()
    huawei.send_result = "ERROR"
    handle(make_cfg(), huawei, matrix, FakeStore(), "!sms +33612345678 Hello")
    assert matrix.notifications[0].startswith("⚠️")


def test_handle_send_sms_failure_notifies():
    matrix, huawei = FakeMatrix(), FakeHuawei()
    huawei.send_error = RuntimeError("radio off")
    handle(make_cfg(), huawei, matrix, FakeStore(), "!sms +33612345678 Hello")
    assert huawei.sent == []
    assert matrix.notifications[0].startswith("❌")


# --- CpeGate -----------------------------------------------------------


def test_gate_serializes_concurrent_cpe_access():
    """Deux opérations concurrentes ne se recouvrent jamais sur le CPE."""
    gate = loops.CpeGate(min_send_interval=0.0)
    overlaps = []
    running = {"n": 0}

    def slow_op():
        running["n"] += 1
        overlaps.append(running["n"])
        time.sleep(0.02)
        running["n"] -= 1

    async def scenario():
        await asyncio.gather(*(gate.run(slow_op) for _ in range(4)))

    asyncio.run(scenario())
    assert overlaps == [1, 1, 1, 1]


def test_gate_spaces_consecutive_sends():
    """Le deuxième envoi attend l'écart minimal ; le premier part tout de suite."""
    gate = loops.CpeGate(min_send_interval=0.05)
    stamps = []

    def send():
        stamps.append(time.monotonic())

    async def scenario():
        await gate.send(send)
        await gate.send(send)

    started = time.monotonic()
    asyncio.run(scenario())

    assert stamps[0] - started < 0.05
    assert stamps[1] - stamps[0] >= 0.05


def test_gate_blocks_inbox_poll_while_a_send_is_pacing():
    """Pendant l'attente d'espacement, rien d'autre ne touche au CPE."""
    gate = loops.CpeGate(min_send_interval=0.05)
    order = []

    async def scenario():
        await gate.send(lambda: order.append("send-1"))
        await asyncio.gather(
            gate.send(lambda: order.append("send-2")),
            gate.run(lambda: order.append("poll")),
        )

    asyncio.run(scenario())
    # Le poll ne s'intercale pas : il attend que l'envoi espacé soit passé.
    assert order == ["send-1", "send-2", "poll"]


def test_gate_gives_up_on_a_hung_operation_and_frees_the_lock():
    """Un appel bloqué ne doit pas garder le verrou : l'opération suivante passe."""
    gate = loops.CpeGate(min_send_interval=0.0, op_timeout=0.02)
    release = threading.Event()

    async def scenario():
        with pytest.raises(CpeTimeoutError, match="still running after 0.02s"):
            await gate.run(release.wait, 0.3)
        return await gate.run(lambda: "next")

    try:
        assert asyncio.run(scenario()) == "next"
    finally:
        release.set()


def test_gate_passes_a_client_timeout_through_unchanged():
    gate = loops.CpeGate(min_send_interval=0.0, op_timeout=5.0)

    def timed_out():
        raise CpeTimeoutError("CPE did not answer within 30s")

    with pytest.raises(CpeTimeoutError, match="did not answer within 30s"):
        asyncio.run(gate.run(timed_out))


def test_gate_from_config_derives_its_deadline_from_the_cpe_timeout():
    assert loops.CpeGate.from_config(make_cfg(cpe_timeout=30.0))._op_timeout == 120.0
    # CPE_TIMEOUT=0 turns every timeout off, the gate's included.
    assert loops.CpeGate.from_config(make_cfg(cpe_timeout=0.0))._op_timeout is None


# --- envoi avec nouvel essai -------------------------------------------


class BusyHuawei(FakeHuawei):
    """Échoue les ``failures`` premiers envois, puis accepte."""

    def __init__(self, failures):
        super().__init__()
        self.failures = failures
        self.attempts = 0

    def send_sms(self, number, text):
        self.attempts += 1
        if self.attempts <= self.failures:
            raise RuntimeError("cpe busy")
        self.sent.append((number, text))
        return self.send_result


def test_handle_send_sms_retries_after_a_transient_failure():
    matrix, huawei = FakeMatrix(), BusyHuawei(failures=1)
    handle(make_cfg(), huawei, matrix, FakeStore(), "!sms +33612345678 Hello")
    assert huawei.attempts == 2
    assert huawei.sent == [("+33612345678", "Hello")]
    assert matrix.notifications[0].startswith("✅")


def test_handle_send_sms_gives_up_after_configured_retries():
    matrix, huawei = FakeMatrix(), BusyHuawei(failures=5)
    handle(make_cfg(send_retries=2), huawei, matrix, FakeStore(), "!sms +33612345678 Hi")
    assert huawei.attempts == 3
    assert huawei.sent == []
    assert matrix.notifications[0].startswith("❌")


def test_handle_send_sms_without_retries():
    matrix, huawei = FakeMatrix(), BusyHuawei(failures=1)
    handle(make_cfg(send_retries=0), huawei, matrix, FakeStore(), "!sms +33612345678 Hi")
    assert huawei.attempts == 1
    assert matrix.notifications[0].startswith("❌")


def test_send_retry_propagates_cancellation():
    """Un arrêt du service ne doit pas être avalé par le nouvel essai."""

    class Cancelling(FakeHuawei):
        def send_sms(self, number, text):
            raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(
            loops._send_with_retry(
                make_cfg(), loops.CpeGate(0.0), Cancelling(), "+33612345678", "hi"
            )
        )


def test_send_that_times_out_is_not_retried():
    """Issue inconnue : renvoyer risquerait un doublon chez le destinataire."""

    class TimingOut(FakeHuawei):
        attempts = 0

        def send_sms(self, number, text):
            self.attempts += 1
            raise CpeTimeoutError("CPE did not answer within 30s")

    matrix, huawei = FakeMatrix(), TimingOut()
    handle(make_cfg(send_retries=3), huawei, matrix, FakeStore(), "!sms +33612345678 Hi")

    assert huawei.attempts == 1
    assert len(matrix.notifications) == 1
    assert matrix.notifications[0].startswith("⏱️")
    assert "may or may not have been sent" in matrix.notifications[0]
