"""Audit of lbot/alerts.py (aud-ops). Each test FAILS on 3114a6f for the reason in its docstring."""
import time

import pytest

from lbot import alerts
from _util import BlackHole, Srv, journal


@pytest.fixture
def srv():
    s = Srv()
    yield s
    s.close()


def cfg(tmp_path, **kw):
    e = {"ALERT_LOG_DIR": str(tmp_path / "alog")}
    e.update(kw)
    return e


def test_crit_is_not_swallowed_by_the_hourly_cap(srv, tmp_path):
    """The cap counts info noise and then drops a NEW crit (naked position, flatten-incomplete) to the journal
    only; one 'alerts suppressed' warn goes out. A crit must bypass (or have its own) cap."""
    alerts.configure("b", "ch", "live", cfg(tmp_path, ALERT_WEBHOOK_URL=srv.url + "/hook", ALERT_MAX_PER_HOUR="3"))
    for i in range(3):
        alerts.alert("info", f"noise{i}", "noise")
    alerts.alert("crit", "naked:XMR", "NAKED XMR $900 for 120 s")
    alerts.flush(5)
    assert any(b"NAKED XMR" in r["body"] for r in srv.reqs), [r["body"][:80] for r in srv.reqs]


def test_heartbeat_flapping_bypasses_the_rate_limit(srv, tmp_path):
    """The limit is skipped whenever `ok` differs from the last call, so a loop whose health flips every tick
    (200 ms) sends ~5 pings/s, fills the shared queue and starves crit alerts behind it (single worker)."""
    alerts.configure("b", "ch", "live", cfg(tmp_path, ALERT_HEARTBEAT_URL=srv.url + "/uuid-1234567890"))
    for i in range(100):
        alerts.heartbeat(ok=bool(i % 2))
    alerts.flush(10)
    assert len(srv.reqs) <= 4, f"{len(srv.reqs)} pings in one second with a 60 s limit"


def test_journal_only_records_must_not_evict_a_crit_from_the_queue(tmp_path, monkeypatch):
    """Deduped/capped repeats are queued like sends. While one HTTP call hangs (5 s x 3 tries x 3 destinations in
    production) a chatty key fills the 500-slot queue and the next crit is dropped: not sent, not journaled."""
    bh = BlackHole()
    try:
        monkeypatch.setattr(alerts, "TIMEOUT_S", 0.6)
        monkeypatch.setattr(alerts, "TRIES", 1)
        alerts.configure("b", "ch", "live", cfg(tmp_path, ALERT_WEBHOOK_URL=bh.url + "/h"))
        alerts.alert("warn", "chatty", "x")                      # the worker is now stuck on the hung server
        time.sleep(0.1)
        for _ in range(800):
            alerts.alert("warn", "chatty", "x")                 # deduped: journal-only items
        alerts.alert("crit", "fatal", "FATAL: bot stops")
        alerts.flush(10)
        j = journal(tmp_path / "alog" / "alerts-ch.jsonl")
        assert any(r.get("key") == "fatal" for r in j), "the crit never reached the worker (queue full)"
    finally:
        bh.close()


def test_heartbeat_url_with_a_query_string_still_reaches_fail(srv, tmp_path):
    """'<url>?x=1' + '/fail' becomes '?x=1/fail' = the SUCCESS endpoint, so ok=False reports healthy."""
    alerts.configure("b", "ch", "live", cfg(tmp_path, ALERT_HEARTBEAT_URL=srv.url + "/uuid-1234567890?rid=abc"))
    alerts.heartbeat(ok=False, note="halted")
    alerts.flush(5)
    assert srv.reqs and srv.reqs[0]["path"].split("?")[0].endswith("/fail"), srv.reqs[0]["path"]
