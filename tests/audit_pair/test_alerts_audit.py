"""Alerts: the hourly cap is shared by every level, so a flood of warn alerts silences the next crit one."""
from lbot import alerts


def test_a_crit_alert_is_not_dropped_by_the_hourly_cap_filled_with_warnings(monkeypatch):
    sent = []

    def fake_http(method, url, body, headers):
        sent.append(body)
        return 200, ""

    monkeypatch.setattr(alerts, "_http", fake_http)
    alerts.configure("dn", "audit", "paper", env={"ALERT_WEBHOOK_URL": "http://127.0.0.1:9/hook-abcdef", "ALERT_MAX_PER_HOUR": "30",
                                                 "ALERT_LOG_DIR": str(__import__("tempfile").mkdtemp())})
    try:
        for i in range(30):
            alerts.alert("warn", f"stall{i}", f"warn number {i}")
        alerts.flush(5.0)
        n = len(sent)
        alerts.alert("crit", "fatal", "FATAL: safety loop silent 99 s")
        alerts.flush(5.0)
        assert any(b'FATAL' in (x or b'') for x in sent[n:]), "the FATAL alert was only journaled ('capped'), never sent"
    finally:
        alerts._reset()
