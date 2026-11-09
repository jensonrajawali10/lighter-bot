import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from lbot import alerts


class Srv:
    def __init__(self):
        self.reqs = []
        self.statuses = {}          # path prefix -> list of statuses to return (last repeats)
        self.delay = 0.0
        outer = self

        class H(BaseHTTPRequestHandler):
            def _do(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n) if n else b""
                outer.reqs.append({"m": self.command, "path": self.path, "body": body,
                                   "h": {k.lower(): v for k, v in self.headers.items()}})
                if outer.delay:
                    time.sleep(outer.delay)
                st = 200
                for pre, lst in outer.statuses.items():
                    if self.path.startswith(pre):
                        st = lst.pop(0) if len(lst) > 1 else lst[0]
                try:
                    self.send_response(st)
                    self.send_header("Content-Length", "2")
                    self.end_headers()
                    self.wfile.write(b"ok")
                except OSError:
                    pass

            do_GET = do_POST = _do

            def log_message(self, *a):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.httpd.server_port}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def srv():
    s = Srv()
    yield s
    s.close()


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    monkeypatch.setattr(alerts, "BACKOFF_S", (0.01, 0.01))
    yield
    alerts._reset()


def cfg(tmp_path, **kw):
    env = {"ALERT_LOG_DIR": str(tmp_path)}
    env.update(kw)
    alerts.configure("lbot", "ch1", "paper", env=env)


def journal(tmp_path):
    alerts.flush(5)
    p = tmp_path / "alerts-ch1.jsonl"
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines()] if p.exists() else []


def test_noop_when_unconfigured(tmp_path):
    alerts._reset()
    alerts.heartbeat()
    alerts.alert("crit", "k", "x")
    alerts.flush(0.1)
    assert not list(tmp_path.iterdir())


def test_configured_without_destination_journals_only(tmp_path):
    cfg(tmp_path)
    alerts.alert("warn", "k", "hello")
    alerts.heartbeat(note="n")
    j = journal(tmp_path)
    assert [r["kind"] for r in j] == ["alert", "heartbeat"]
    assert all(r["result"] == "no-destination" for r in j)


def test_heartbeat_get_post_and_fail(tmp_path, srv):
    cfg(tmp_path, ALERT_HEARTBEAT_URL=srv.url + "/ping/abc")
    alerts.heartbeat(True)
    alerts.flush(5)
    assert srv.reqs[0]["m"] == "GET" and srv.reqs[0]["path"] == "/ping/abc"
    alerts.heartbeat(False, "halted: daily loss")        # state change bypasses the rate limit
    alerts.flush(5)
    r = srv.reqs[1]
    assert r["m"] == "POST" and r["path"] == "/ping/abc/fail" and b"halted" in r["body"]


def test_heartbeat_rate_limit_and_summary(tmp_path, srv):
    cfg(tmp_path, ALERT_HEARTBEAT_URL=srv.url + "/p", ALERT_HEARTBEAT_EVERY_S="60")
    for _ in range(50):
        alerts.heartbeat(True)
    alerts.flush(5)
    assert len(srv.reqs) == 1
    j = [r for r in journal(tmp_path) if r["kind"] == "heartbeat"]
    assert len(j) == 1 and j[0]["results"] == {"heartbeat": "200"}


def test_heartbeat_sends_again_after_interval(tmp_path, srv, monkeypatch):
    t = [1000.0]
    monkeypatch.setattr(alerts, "_mono", lambda: t[0])
    cfg(tmp_path, ALERT_HEARTBEAT_URL=srv.url + "/p", ALERT_HEARTBEAT_EVERY_S="60")
    alerts.heartbeat()
    alerts.flush(5)                                       # (a second call while one is still queued is coalesced)
    t[0] += 61
    alerts.heartbeat()
    alerts.flush(5)
    assert len(srv.reqs) == 2
    assert journal(tmp_path)[1]["calls"] == 1


def test_ntfy_request_shape(tmp_path, srv):
    cfg(tmp_path, ALERT_NTFY_URL=srv.url + "/topic")
    alerts.alert("crit", "naked:XMR", "naked leg on XMR")
    alerts.flush(5)
    r = srv.reqs[0]
    assert r["m"] == "POST" and r["path"] == "/topic"
    assert b"naked leg on XMR" in r["body"] and b"[CRIT]" in r["body"]
    assert r["h"]["priority"] == "urgent" and r["h"]["tags"] == "rotating_light" and "CRIT" in r["h"]["title"]
    alerts.alert("warn", "w", "w")
    alerts.alert("info", "i", "i")
    alerts.flush(5)
    assert srv.reqs[1]["h"]["priority"] == "high" and srv.reqs[2]["h"]["priority"] == "default"


def test_telegram_request_shape(tmp_path, srv):
    tok = "123456789:" + "AbCdEf0123456789" * 2
    cfg(tmp_path, ALERT_TELEGRAM_BOT_TOKEN=tok, ALERT_TELEGRAM_CHAT_ID="42", ALERT_TELEGRAM_API_BASE=srv.url)
    alerts.alert("warn", "k", "careful")
    alerts.flush(5)
    r = srv.reqs[0]
    assert r["path"] == f"/bot{tok}/sendMessage" and r["m"] == "POST"
    body = json.loads(r["body"])
    assert body["chat_id"] == "42" and "careful" in body["text"]
    assert tok not in (tmp_path / "alerts-ch1.jsonl").read_text(encoding="utf-8")


def test_telegram_needs_both_values(tmp_path, srv):
    cfg(tmp_path, ALERT_TELEGRAM_BOT_TOKEN="1234567:x" * 5, ALERT_TELEGRAM_API_BASE=srv.url)
    alerts.alert("warn", "k", "careful")
    alerts.flush(5)
    assert srv.reqs == []


def test_webhook_has_content_and_text(tmp_path, srv):
    cfg(tmp_path, ALERT_WEBHOOK_URL=srv.url + "/hook")
    alerts.alert("info", "k", "hi there")
    alerts.flush(5)
    body = json.loads(srv.reqs[0]["body"])
    assert body["content"] == body["text"] and "hi there" in body["content"]
    assert srv.reqs[0]["h"]["content-type"] == "application/json"


def test_dedupe_cooldown_and_escalation(tmp_path, srv, monkeypatch):
    t = [0.0]
    monkeypatch.setattr(alerts, "_mono", lambda: t[0])
    cfg(tmp_path, ALERT_WEBHOOK_URL=srv.url + "/h", ALERT_COOLDOWN_S="900", ALERT_CRIT_COOLDOWN_S="300")
    alerts.alert("warn", "k", "a")
    alerts.alert("warn", "k", "a")
    t[0] += 100
    alerts.alert("warn", "k", "a")
    alerts.flush(5)
    assert len(srv.reqs) == 1
    alerts.alert("crit", "k", "now critical")             # escalation passes
    alerts.alert("crit", "k", "again")                    # deduped
    t[0] += 301
    alerts.alert("crit", "k", "crit repeat after 300 s")
    t[0] += 700                                           # 901 s after the warn: warn key cooled down too
    alerts.alert("warn", "other", "different key")
    alerts.flush(5)
    assert len(srv.reqs) == 4
    res = [r["result"] for r in journal(tmp_path) if r["kind"] == "alert"]
    assert res.count("deduped") == 3


def test_global_cap_then_one_suppressed_note(tmp_path, srv):
    cfg(tmp_path, ALERT_WEBHOOK_URL=srv.url + "/h", ALERT_MAX_PER_HOUR="5")
    for i in range(12):
        alerts.alert("warn", f"k{i}", f"msg {i}")
    alerts.flush(5)
    texts = [json.loads(r["body"])["text"] for r in srv.reqs]
    assert len(texts) == 6 and sum("alerts suppressed" in x for x in texts) == 1
    assert [r["result"] for r in journal(tmp_path)].count("capped") == 7


def test_connection_refused_never_raises_and_is_journaled(tmp_path):
    cfg(tmp_path, ALERT_NTFY_URL="http://127.0.0.1:9/x", ALERT_HEARTBEAT_URL="http://127.0.0.1:9/p")
    alerts.alert("crit", "k", "x")
    alerts.heartbeat()
    alerts.flush(10)
    j = journal(tmp_path)
    assert j[0]["results"]["ntfy"].startswith("error:") and j[1]["results"]["heartbeat"].startswith("error:")


def test_timeout_never_raises(tmp_path, srv, monkeypatch):
    monkeypatch.setattr(alerts, "TIMEOUT_S", 0.2)
    monkeypatch.setattr(alerts, "TRIES", 1)
    srv.delay = 1.0
    cfg(tmp_path, ALERT_WEBHOOK_URL=srv.url + "/h")
    t0 = time.time()
    alerts.alert("warn", "k", "x")                        # returns at once
    assert time.time() - t0 < 0.1
    alerts.flush(5)
    assert journal(tmp_path)[0]["results"]["webhook"].startswith("error:")


def test_retries_5xx_then_succeeds_but_not_4xx(tmp_path, srv):
    srv.statuses["/a"] = [503, 503, 200]
    srv.statuses["/b"] = [404]
    cfg(tmp_path, ALERT_NTFY_URL=srv.url + "/a")
    alerts.alert("warn", "k", "x")
    alerts.flush(5)
    assert len(srv.reqs) == 3 and journal(tmp_path)[0]["results"]["ntfy"] == "200"
    srv.reqs.clear()
    cfg(tmp_path, ALERT_NTFY_URL=srv.url + "/b")
    alerts.alert("warn", "k", "x")
    alerts.flush(5)
    assert len(srv.reqs) == 1


def test_redaction(tmp_path, srv):
    cfg(tmp_path, ALERT_WEBHOOK_URL=srv.url + "/h")
    key = "ab" * 40
    alerts.alert("crit", "k", f"LIGHTER_API_PRIVATE_KEY={key} and token 0x{'cd' * 32} and "
                 f"Bearer abcdefghijklmnop and zZ9{'q' * 40}")
    alerts.flush(5)
    body = srv.reqs[0]["body"].decode()
    for leak in (key, "cd" * 32, "abcdefghijklmnop", "q" * 40):
        assert leak not in body
    assert leak not in (tmp_path / "alerts-ch1.jsonl").read_text(encoding="utf-8")
    assert "naked" in alerts.redact("naked leg XMR short 12.5 @ 3.2")


def test_destination_url_secret_never_journaled(tmp_path):
    cfg(tmp_path, ALERT_NTFY_URL="http://127.0.0.1:9/mysecrettopic")
    alerts.alert("warn", "k", "topic is mysecrettopic")
    alerts.flush(10)
    assert "mysecrettopic" not in (tmp_path / "alerts-ch1.jsonl").read_text(encoding="utf-8")


def test_queue_overflow_does_not_block(tmp_path, srv, monkeypatch):
    srv.delay = 0.3
    monkeypatch.setattr(alerts, "QUEUE_MAX", 3)
    monkeypatch.setattr(alerts, "RESERVE", 1)
    cfg(tmp_path, ALERT_WEBHOOK_URL=srv.url + "/h", ALERT_MAX_PER_HOUR="1000")
    t0 = time.time()
    for i in range(50):
        alerts.alert("warn", f"k{i}", "x")
    assert time.time() - t0 < 2.0


def test_reconfigure_is_safe(tmp_path, srv):
    cfg(tmp_path, ALERT_WEBHOOK_URL=srv.url + "/h")
    cfg(tmp_path, ALERT_WEBHOOK_URL=srv.url + "/h2")
    alerts.alert("warn", "k", "x")
    alerts.flush(5)
    assert [r["path"] for r in srv.reqs] == ["/h2"]


def test_cli_test_prints_statuses(tmp_path, srv, monkeypatch, capsys):
    monkeypatch.setenv("ALERT_NTFY_URL", srv.url + "/t")
    monkeypatch.setenv("ALERT_HEARTBEAT_URL", srv.url + "/hb")
    monkeypatch.setenv("ALERT_LOG_DIR", str(tmp_path))
    assert alerts._cli(["test", "--channel", "ch1"]) == 0
    out = capsys.readouterr().out
    assert "ntfy" in out and "heartbeat" in out and "200" in out
    srv.statuses["/t"] = [403]
    assert alerts._cli(["test"]) == 1


def test_cli_test_without_destination(monkeypatch, capsys):
    for k in ("ALERT_NTFY_URL", "ALERT_HEARTBEAT_URL", "ALERT_WEBHOOK_URL", "ALERT_TELEGRAM_BOT_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(alerts, "_load_env", lambda env: {})
    assert alerts._cli(["test"]) == 2


def test_heartbeat_url_channel_placeholder_gives_each_bot_its_own_check(tmp_path, srv):
    """Bots sharing a checkout share one .env: "{channel}" must give each its own dead-man check, or a live bot's
    pings would hide a dead one."""
    env = {"ALERT_LOG_DIR": str(tmp_path), "ALERT_HEARTBEAT_URL": srv.url + "/pk/{channel}?create=1"}
    alerts.configure("lbot.dn", "dn-Live", "live", env=env)
    alerts.heartbeat(True)
    alerts.flush(5)
    assert srv.reqs[0]["path"].startswith("/pk/dn-live")


def test_notify_cli_sends_one_alert(tmp_path, srv, monkeypatch, capsys):
    monkeypatch.setattr(alerts, "_load_env", lambda e: {"ALERT_NTFY_URL": srv.url + "/t", "ALERT_LOG_DIR": str(tmp_path)})
    assert alerts._cli(["notify", "--level", "crit", "--key", "unit-failed", "--text", "unit X failed"]) == 0
    assert b"unit X failed" in srv.reqs[0]["body"] and srv.reqs[0]["h"]["priority"] == "urgent"


def test_crit_has_its_own_cap_and_notes_when_it_is_hit(tmp_path, srv):
    cfg(tmp_path, ALERT_WEBHOOK_URL=srv.url + "/h", ALERT_MAX_PER_HOUR="2", ALERT_MAX_CRIT_PER_HOUR="3")
    for i in range(5):
        alerts.alert("crit", f"c{i}", "boom")
    alerts.flush(5)
    texts = [json.loads(r["body"])["text"] for r in srv.reqs]
    assert sum("boom" in t for t in texts) == 3 and sum("crit alerts suppressed" in t for t in texts) == 1
