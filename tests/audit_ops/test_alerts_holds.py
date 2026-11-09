"""Properties of lbot/alerts.py that HOLD on 3114a6f (regression guards for checks 1 and 3)."""
import threading
import time

from lbot import alerts
from _util import BlackHole, Srv, journal


def test_alert_never_blocks_on_a_hung_server_and_flush_is_bounded(tmp_path):
    bh = BlackHole()
    try:
        alerts.configure("b", "ch", "live", {"ALERT_LOG_DIR": str(tmp_path), "ALERT_NTFY_URL": bh.url + "/topic-abcdef",
                                             "ALERT_HEARTBEAT_URL": bh.url + "/hb-abcdef"})
        t0 = time.time()
        for i in range(50):
            alerts.alert("crit", f"k{i}", "x")
            alerts.heartbeat(ok=bool(i % 2))
        assert time.time() - t0 < 0.5
        t0 = time.time()
        alerts.flush(0.5)
        assert time.time() - t0 < 1.0
    finally:
        bh.close()


def test_dead_network_dns_failure_and_threads_never_raise(tmp_path, monkeypatch):
    monkeypatch.setattr(alerts, "TRIES", 1)
    alerts.configure("b", "ch", "live", {"ALERT_LOG_DIR": str(tmp_path), "ALERT_NTFY_URL": "http://127.0.0.1:9/t-abcdef"})
    errs = []

    def w():
        try:
            for i in range(1):
                alerts.alert("warn", f"t{threading.get_ident()}-{i}", "x")
                alerts.heartbeat()
        except BaseException as e:   # noqa: BLE001
            errs.append(e)

    ts = [threading.Thread(target=w) for _ in range(4)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    alerts.flush(20)
    alerts.alert("crit", "after-flush", "still works")
    alerts.flush(20)
    assert not errs
    assert any(r.get("key") == "after-flush" for r in journal(tmp_path / "alerts-ch.jsonl"))


def test_dns_failure_is_a_logged_error_not_an_exception(tmp_path, monkeypatch):
    monkeypatch.setattr(alerts, "TRIES", 1)
    alerts.configure("b", "ch", "live", {"ALERT_LOG_DIR": str(tmp_path), "ALERT_WEBHOOK_URL": "http://nonexistent.invalid/x"})
    alerts.alert("warn", "dns", "x")
    alerts.flush(30)
    r = [x for x in journal(tmp_path / "alerts-ch.jsonl") if x.get("key") == "dns"]
    assert r and r[0]["results"]["webhook"].startswith("error:")


def test_secrets_never_reach_the_wire_or_the_journal(tmp_path):
    s = Srv()
    try:
        tok = "123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw"
        hb = "1b2c3d4e-aaaa-bbbb-cccc-0123456789ab"
        env = {"ALERT_LOG_DIR": str(tmp_path), "ALERT_WEBHOOK_URL": s.url + "/hook-sekrit99",
               "ALERT_TELEGRAM_BOT_TOKEN": tok, "ALERT_TELEGRAM_CHAT_ID": "42",
               "ALERT_TELEGRAM_API_BASE": s.url, "ALERT_HEARTBEAT_URL": s.url + "/" + hb,
               "ALERT_NTFY_URL": s.url + "/jenson-topic-x7"}
        alerts.configure("b", "ch", "live", env)
        alerts.alert("crit", "k", f"boom {tok} {hb} jenson-topic-x7 hook-sekrit99 0x{'ab' * 32}")
        alerts.heartbeat(ok=False, note=f"halted {hb}")
        alerts.flush(5)
        bodies = b"".join(r["body"] for r in s.reqs)
        j = (tmp_path / "alerts-ch.jsonl").read_text(encoding="utf-8")
        for secret in (tok, hb, "jenson-topic-x7", "hook-sekrit99", "ab" * 32):
            assert secret.encode() not in bodies
            assert secret not in j
    finally:
        s.close()
