"""Re-audit (merge a4b8be6): variants on the fixes and regressions the fixes introduced."""
import pytest

from dydx_fakes import OWNER, World
from test_dydx_exchange import mk, place, KEY
from lbot.dydx_creds import check_raw_env_text, check_no_owner_key, raw_secret_lines
from lbot.envs import EnvError


@pytest.mark.parametrize("text", ["ErrOrderFullyFilled", "Replacement order is not a valid replacement", "weird 42"])
async def test_variant_any_rejection_wording_after_unknown_send_stays_tracked(text):
    ex, w, clock = mk()
    await ex.start(background=False)
    w.script = ["timeout_after_accept", ("reject", text, 11)]
    rep = await ex.submit([place(9, clock=clock)])
    assert rep.results[0].ok and ex.unsettled("XMR")


async def test_variant_resubmit_of_a_filled_cid_rejected_must_not_forget_the_record():
    """cid filled and seen on the indexer (rec.unknown False); a re-submit of the same cid is rejected with an
    unrecognised wording: _forget() drops the record, so the NEXT submit of that cid mints a fresh client id."""
    ex, w, clock = mk()
    await ex.start(background=False)
    w.fill_on_place = True
    await ex.submit([place(9, clock=clock)])
    await ex.reconcile()
    cid_client = ex._sent[9].client_id
    w.script = [("reject", "order has already been fully filled", 11)]
    await ex.submit([place(9, clock=clock)])
    assert 9 in ex._sent and ex._sent[9].client_id == cid_client


def test_a_plain_twelve_word_comment_is_not_a_seed_phrase(tmp_path):
    """False positive: a comment of 12+ lowercase words is refused as a seed phrase and blocks every start."""
    p = tmp_path / ".env"
    p.write_text("# the testnet account needs some usdc from the faucet before running the selftest\n"
                 f"DYDX_TRADER_PRIVATE_KEY={KEY}\n", encoding="utf-8")
    check_raw_env_text(p, {"DYDX_TRADER_PRIVATE_KEY"})


def test_commented_old_trader_key_with_spaces_is_still_caught():
    assert raw_secret_lines(f"#   export   DYDX_TRADER_PRIVATE_KEY = 0x{KEY}\n", {"DYDX_TRADER_PRIVATE_KEY"}) == [1]


async def test_lag_check_fails_closed_when_height_can_never_be_read():
    """/height permanently failing leaves indexer_lag_blocks None = 'never measured' = healthy: the fix is silently off."""
    ex, w, clock = mk()
    await ex.start(background=False)
    ex._ws_connected = True
    inner = w.get

    async def nohgt(path, params=None):
        if path == "/height":
            raise RuntimeError("404")
        return await inner(path, params)
    ex.rest = type("R", (), {"get": staticmethod(nohgt)})()
    for _ in range(10):
        clock.advance(10)
        await ex.reconcile()
    assert not ex.healthy()
