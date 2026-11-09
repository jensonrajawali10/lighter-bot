"""Audit of the deploy kit, CI file, shortcut tools (aud-ops). Each test FAILS on 3114a6f for the reason given."""
import re
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))


def unit(name):
    return (ROOT / "deploy" / "linux" / name).read_text(encoding="utf-8")


@pytest.mark.parametrize("name", ["lbot-mm@.service", "lbot-dn@.service"])
def test_unit_gives_a_flatten_on_stop_enough_time(name):
    """The pair bot flattens on SIGTERM when flatten_on_exit is set (flatten_timeout_s default 120 s); the unit gives
    systemd 60 s before SIGKILL."""
    m = re.search(r"^TimeoutStopSec=(\d+)", unit(name), re.M)
    assert m and int(m.group(1)) >= 150, m and m.group(0)


@pytest.mark.parametrize("name", ["lbot-mm@.service", "lbot-dn@.service"])
def test_unit_start_limit_gives_up_loudly(name):
    """StartLimitBurst=5 in 900 s with RestartSec=30: a supervisor that crashes 5 times in 150 s is left dead by
    systemd with no OnFailure= hook, so nothing but the crash alert (if the network works) says so."""
    assert re.search(r"^OnFailure=", unit(name), re.M)


def test_ci_every_checkout_drops_credentials():
    wf = yaml.safe_load((ROOT / "deploy" / "ci" / "github-actions-ci.yml").read_text(encoding="utf-8"))
    bad = [(j, s.get("uses")) for j, job in wf["jobs"].items() for s in job["steps"]
           if str(s.get("uses", "")).startswith("actions/checkout") and (s.get("with") or {}).get("persist-credentials") is not False]
    assert not bad, f"checkout keeps the token in .git/config: {bad}"


def test_ci_actions_are_pinned_to_a_commit_sha():
    wf = yaml.safe_load((ROOT / "deploy" / "ci" / "github-actions-ci.yml").read_text(encoding="utf-8"))
    bad = [s["uses"] for job in wf["jobs"].values() for s in job["steps"]
           if "uses" in s and not re.search(r"@[0-9a-f]{40}$", s["uses"])]
    assert not bad, f"mutable tags: {bad}"


def test_requirements_are_pinned():
    """After the dYdX PyPI compromise: only lighter-sdk is ==; aiohttp/websockets/msgpack/pyyaml/... float, and
    install.sh runs pip install -r on a trading host."""
    loose = [ln for ln in (ROOT / "requirements.txt").read_text().splitlines()
             if ln.strip() and not ln.lstrip().startswith("#") and "==" not in ln]
    assert not loose, loose


def test_startup_copies_never_include_the_live_shortcuts(monkeypatch):
    """`make_shortcuts.py --startup` (and make_dn_shortcuts.py) copies EVERY default shortcut, lbot-live.lnk and
    dn-live.lnk included, into Startup: a live supervisor launches at every logon."""
    import make_dn_shortcuts
    import make_shortcuts
    seen = []
    monkeypatch.setattr(make_shortcuts, "make", lambda name, args, startup=False: seen.append((name, startup)) or Path(name))
    monkeypatch.setattr(make_dn_shortcuts, "make", make_shortcuts.make)
    for mod in (make_shortcuts, make_dn_shortcuts):
        monkeypatch.setattr(sys, "argv", ["x", "--startup"])
        mod.main()
    assert not [n for n, st in seen if "live" in n and st], seen


@pytest.mark.skip(reason="run_trend.py: trend is parked, no alerts wiring by decision (docs/ops-alerts.md)")
def test_trend_paper_run_has_an_outside_alert():
    """run_trend.py (weeks-long, no supervisor) never imports lbot.alerts: if it dies nobody is told."""
    assert "alerts" in (ROOT / "run_trend.py").read_text(encoding="utf-8")
