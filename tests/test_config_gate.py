import copy
import logging
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

from lbot import config as cfgmod
from lbot import singleton
from lbot.config import (ConfigError, Creds, SecretFilter, check_creds_match, check_live_gate, load_config,
                         load_creds, scrub)
from lbot.envs import ENVS, EnvError, check_sentinels
from lbot.journal import Journal

ROOT = Path(__file__).resolve().parent.parent


def cfg_for(env, live=False):
    c = copy.deepcopy(cfgmod.DEFAULTS)
    c["_root"] = "."
    c["env"] = env
    c["live"] = live
    return c


# ------------------------------------------------------------------ the live gate (two keys)
@pytest.mark.parametrize("env", sorted(ENVS))
def test_paper_never_needs_a_gate(env):
    check_live_gate(cfg_for(env), "paper", False)


def test_testnet_mode_needs_a_test_env_and_rejects_the_live_flag():
    check_live_gate(cfg_for("testnet"), "testnet", False)
    check_live_gate(cfg_for("rh_testnet"), "testnet", False)
    for real in ("rh", "mainnet"):
        with pytest.raises(EnvError):
            check_live_gate(cfg_for(real, live=True), "testnet", True)
        with pytest.raises(EnvError):
            check_live_gate(cfg_for(real), "testnet", False)           # real env never reachable as 'testnet'
    with pytest.raises(EnvError):
        check_live_gate(cfg_for("testnet"), "testnet", True)


@pytest.mark.parametrize("env", ["rh", "mainnet"])
def test_live_needs_both_keys(env):
    with pytest.raises(EnvError, match="live: true"):
        check_live_gate(cfg_for(env, live=False), "live", True)         # flag only: refused
    with pytest.raises(EnvError, match="--live"):
        check_live_gate(cfg_for(env, live=True), "live", False)         # config only: refused
    check_live_gate(cfg_for(env, live=True), "live", True)              # both: allowed


@pytest.mark.parametrize("env", ["testnet", "rh_testnet"])
def test_live_mode_on_a_test_env_is_refused(env):
    with pytest.raises(EnvError):
        check_live_gate(cfg_for(env, live=True), "live", True)


def test_live_must_be_the_boolean_true():
    for v in ("true", "yes", 1, "True"):
        with pytest.raises(EnvError):
            check_live_gate(cfg_for("rh", live=v), "live", True)


@pytest.mark.asyncio
async def test_app_build_refuses_before_any_network_or_credentials(tmp_path):
    from lbot.app import App
    c = cfg_for("rh", live=False)
    c["_root"] = str(tmp_path)
    app = App(c, "live", True)
    with pytest.raises(EnvError, match="live: true"):
        await app.build()
    app2 = App({**c, "live": True}, "live", False)
    with pytest.raises(EnvError, match="--live"):
        await app2.build()


def test_default_config_is_paper_and_not_live():
    assert cfgmod.DEFAULTS["mode"] == "paper" and cfgmod.DEFAULTS["live"] is False


def test_paper_import_chain_never_loads_the_signer_sdk():
    code = ("import sys, lbot.app, lbot.engine, lbot.paper, lbot.console, lbot.report;"
            "assert 'lighter' not in sys.modules, 'SDK imported'; assert 'lbot.lighter_exchange' not in sys.modules;"
            "assert 'lbot.signer_port' not in sys.modules")
    r = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


# ------------------------------------------------------------------ credentials and env agreement
def write_env(path, **kv):
    path.write_text("\n".join(f"{k}={v}" for k, v in kv.items()), encoding="utf-8")


def test_creds_roundtrip_and_mask(tmp_path):
    write_env(tmp_path / ".env", LIGHTER_ENV="testnet", LIGHTER_ACCOUNT_INDEX=12, LIGHTER_API_KEY_INDEX=5,
              LIGHTER_API_PRIVATE_KEY="ab" * 40)
    c = load_creds(tmp_path)
    assert (c.env, c.account_index, c.api_key_index) == ("testnet", 12, 5)
    assert "ab" * 40 not in repr(c) and "ab" * 40 not in str(c)
    import os
    assert "LIGHTER_API_PRIVATE_KEY" not in os.environ              # .env is never exported to the process env


def test_creds_validation(tmp_path):
    with pytest.raises(ConfigError, match="missing"):
        load_creds(tmp_path)
    write_env(tmp_path / ".env", LIGHTER_ENV="testnet", LIGHTER_ACCOUNT_INDEX=12, LIGHTER_API_KEY_INDEX=2,
              LIGHTER_API_PRIVATE_KEY="x" * 20)
    with pytest.raises(ConfigError, match="4..254"):
        load_creds(tmp_path)
    write_env(tmp_path / ".env", LIGHTER_ENV="nowhere", LIGHTER_ACCOUNT_INDEX=12, LIGHTER_API_KEY_INDEX=5,
              LIGHTER_API_PRIVATE_KEY="x" * 20)
    with pytest.raises(ConfigError):
        load_creds(tmp_path)


def test_credentials_must_match_the_configured_exchange():
    c = Creds("testnet", 1, 5, "k" * 20)
    check_creds_match(cfg_for("testnet"), c)
    with pytest.raises(EnvError):
        check_creds_match(cfg_for("rh", live=True), c)             # testnet keys can never reach the real RH exchange
    with pytest.raises(EnvError):
        check_creds_match(cfg_for("rh_testnet"), c)                # nor the other test exchange


def test_sentinel_markets_tell_the_exchanges_apart():
    rh = ENVS["rh"]
    good = [{"symbol": "BTC", "market_id": 1}, {"symbol": "ETH", "market_id": 0}, {"symbol": "SOL", "market_id": 3}]
    check_sentinels(rh, good)
    mainnet_like = [{"symbol": "BTC", "market_id": 1}, {"symbol": "ETH", "market_id": 0}, {"symbol": "SOL", "market_id": 2}]
    with pytest.raises(EnvError, match="SOL"):
        check_sentinels(rh, mainnet_like)                          # mainnet's SOL id on an RH url
    with pytest.raises(EnvError):
        check_sentinels(ENVS["testnet"], good)
    with pytest.raises(EnvError, match="not listed"):
        check_sentinels(rh, good[:2])


def test_chain_ids_and_urls_belong_together():
    assert ENVS["rh"].chain_id == 466324 and "api.rh.lighter.xyz" in ENVS["rh"].rest
    assert ENVS["mainnet"].chain_id == 304 and "mainnet.zklighter" in ENVS["mainnet"].rest
    assert ENVS["testnet"].chain_id == 300 and "testnet.zklighter" in ENVS["testnet"].rest
    assert ENVS["rh_testnet"].chain_id == 300 and "rh-testnet" in ENVS["rh_testnet"].rest
    assert ENVS["rh"].real_money and ENVS["mainnet"].real_money
    assert not ENVS["testnet"].real_money and not ENVS["rh_testnet"].real_money
    assert ENVS["txflow"].chain_id == 869 and ENVS["txflow"].eip712_name == "TxFlow-Mainnet"
    assert ENVS["txflow_testnet"].chain_id == 2511 and ENVS["txflow_testnet"].eip712_name == "TxFlow-Testnet"
    assert ENVS["txflow"].real_money and not ENVS["txflow_testnet"].real_money
    assert "txflow-testnet" in ENVS["txflow_testnet"].rest and ENVS["txflow"].rest == "https://rpc.txflow.com"
    for e in ENVS.values():
        suffix = "/ws" if e.venue == "txflow" else "/stream"
        assert e.ws.startswith("wss://") and e.ws.replace("wss", "https").rsplit(suffix, 1)[0] == e.rest


# ------------------------------------------------------------------ config sanity
def test_leverage_cap_cannot_exceed_three():
    c = cfg_for("rh")
    c["risk"]["leverage_cap"] = 3.5
    with pytest.raises(ConfigError):
        cfgmod.validate(c)


def test_gross_exposure_cannot_exceed_leverage_times_capital():
    c = cfg_for("rh")
    c["capital_usd"], c["risk"]["leverage_cap"], c["risk"]["max_gross_usd"] = 500, 2.0, 1200
    with pytest.raises(ConfigError, match="leverage_cap"):
        cfgmod.validate(c)


def test_load_config_merges_yaml(tmp_path):
    (tmp_path / "config.yaml").write_text("risk: {daily_loss_usd: 7}\nquote: {by_market: {BTC: {half_spread_bps: 9}}}",
                                          encoding="utf-8")
    c = load_config(root=tmp_path)
    assert c["risk"]["daily_loss_usd"] == 7 and c["risk"]["max_inventory_usd"] == 200.0
    assert cfgmod.quote_params(c, "BTC")["half_spread_bps"] == 9
    assert cfgmod.quote_params(c, "ETH")["half_spread_bps"] == pytest.approx(4.4)      # ETH scale 1.1


def test_variant_overrides():
    c = cfg_for("rh")
    q = cfgmod.quote_params(c, "SOL", {"quote": {"half_spread_bps": 2.0}})
    assert q["half_spread_bps"] == pytest.approx(2.8) and "by_market" not in q       # SOL scale 1.4


# ------------------------------------------------------------------ secrets
def test_secret_filter_redacts_log_records(caplog):
    secret = "s3cr3t-" + uuid.uuid4().hex
    SecretFilter.register(secret)
    log = logging.getLogger("lbot.test-secret")
    flt = SecretFilter()
    rec = log.makeRecord("lbot.test-secret", logging.ERROR, __file__, 1, "boom %s", (secret,), None)
    flt.filter(rec)
    assert secret not in rec.getMessage() and "<redacted>" in rec.getMessage()
    rec2 = log.makeRecord("lbot.test-secret", logging.ERROR, __file__, 1, f"x {secret} y", (), None)
    flt.filter(rec2)
    assert secret not in rec2.getMessage()


def test_journal_and_console_scrub_secrets(tmp_path):
    secret = "journal-secret-" + uuid.uuid4().hex
    SecretFilter.register(secret)
    j = Journal(tmp_path, prefix="s")
    j.write("error", err=f"failed with key {secret}")
    j.close()
    text = "".join(p.read_text(encoding="utf-8") for p in tmp_path.glob("s-*.jsonl"))
    assert secret not in text and "<redacted>" in text
    assert secret not in scrub(f"reply {secret}")


def test_no_source_file_logs_or_prints_the_private_key():
    """Static check: nothing in lbot/ formats `private_key()` into a string, log or journal."""
    for p in (ROOT / "lbot").glob("*.py"):
        src = p.read_text(encoding="utf-8")
        for i, line in enumerate(src.splitlines(), 1):
            if "private_key()" in line:
                # the two places that hand the key to a signer (Lighter SDK, TxFlow AgentSigner)
                assert p.name in ("config.py", "signer_port.py", "txflow_exchange.py", "dydx_exchange.py"), \
                    f"{p.name}:{i} touches the key: {line.strip()}"
                assert not any(w in line for w in ("log.", "print(", "journal", "f\"", "f'")), \
                    f"{p.name}:{i}: {line.strip()}"


# ------------------------------------------------------------------ singleton mutex
@pytest.mark.skipif(sys.platform != "win32", reason="named mutex is Windows-only")
def test_singleton_second_acquire_fails():
    name = f"Global\\lbot-test-{uuid.uuid4().hex}"
    assert singleton.acquire(name) is True
    assert singleton.held_elsewhere(name) is True
    code = ("import sys; sys.path.insert(0, %r); from lbot import singleton; "
            "sys.exit(0 if singleton.acquire(%r) else 3)" % (str(ROOT), name))
    r = subprocess.run([sys.executable, "-c", code])
    assert r.returncode == 3


def test_rh_reserved_api_key_index_157_is_refused(tmp_path):
    (tmp_path / ".env").write_text("LIGHTER_ENV=rh\nLIGHTER_ACCOUNT_INDEX=7\nLIGHTER_API_KEY_INDEX=157\n"
                                   "LIGHTER_API_PRIVATE_KEY=" + "ab" * 40 + "\n", encoding="utf-8")
    with pytest.raises(cfgmod.ConfigError, match="157"):
        cfgmod.load_creds(tmp_path)
    (tmp_path / ".env").write_text("LIGHTER_ENV=testnet\nLIGHTER_ACCOUNT_INDEX=7\nLIGHTER_API_KEY_INDEX=157\n"
                                   "LIGHTER_API_PRIVATE_KEY=" + "ab" * 40 + "\n", encoding="utf-8")
    assert cfgmod.load_creds(tmp_path).api_key_index == 157              # only Robinhood reserves it
