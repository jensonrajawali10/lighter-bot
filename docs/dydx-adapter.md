# dYdX v4 order adapter (primary leg of the XMR premium pair)

Built 9 Nov 2026 on branch `wp-dydx`. **Nothing here has ever sent an order**: it was built and tested offline against
a fake chain/indexer and against the real client's source (read, not run). First real contact is the testnet selftest.

## Files

| File | What |
|---|---|
| `lbot/dydx_exchange.py` | `DydxExchange(Exchange)`: taker IOC adapter, `MarketParams` (quantums/subticks), `ClientIds`, reconcile |
| `lbot/dydx_signer.py` | `DydxSigner` port + `RealDydxSigner`: the ONLY module that imports `dydx_v4_client` (lazily) |
| `lbot/dydx_creds.py` | `.env` loading; refuses any mnemonic/owner key; registers the trader key with the log filter |
| `lbot/dydx_selftest.py` | testnet-only selftest (`python -m lbot.dydx_selftest`) |
| `lbot/dydx.py` | `DydxEnv` gained `node_grpc`, `chain_id`, `fee_denom`, `chain_denom` |
| `lbot/strategies/dn_config.py` | `check_pair_gate` rules, `check_dydx_taker_only`, `check_lighter_mainnet_hedge` |
| `lbot/dn_app.py` | `_dydx_exchange()`, dYdX creds branch in `build()` (non-paper), `DYDX_TRADER_PRIVATE_KEY` in `TRADING_KEYS` |
| `requirements-dydx.txt` | `dydx-v4-client` from github.com/dydxprotocol/v4-clients at commit `e761be3e` (declares 1.1.5), `v4-proto==9.6.1` |
| `tests/test_dydx_exchange.py` (+ `tests/dydx_fakes.py`), `tests/audit_dydx/` | offline tests (audit repros included) |
| `tests/test_dydx_client_real.py` | runs only where the real client imports (CI) |

## Design

**Taker only.** Entries and reduce-only exits are short-term IOC limit orders (`good_til_block = height + 15`),
cancels are short-term cancels. Post-only/resting orders, modifies and long-term orders get `dydx-taker-only: ...`.
The gate and `build()` refuse a dYdX primary whose `dn.entry.mode` (or `dn.exit_mode`) is not `taker`.

**Encoding** (never hard-coded per network, read from the indexer at start): `quantums = floor(size x 10^-atomicResolution
/ stepBaseQuantums) x stepBaseQuantums`; `subticks = round(price x 10^(atomicRes - quantumConversionExp + 6) / subticksPerTick)
x subticksPerTick` (buy limits round down, sell limits up). XMR mainnet: 1.23 XMR = 123,000,000 quantums; 300.25 = 3,002,500,000
subticks (tick 0.01). Testnet tick 0.1: 300.25 buys as 3,002,000,000. A size under one step is refused (the client would round
it UP to the minimum). The real client re-derives quantums from floats; the signer hands it floats centred in the step/tick so
float error cannot move the integer (tested 800 random cases in CI).

**Idempotent client ids.** dYdX `OrderId = (owner, subaccount, client_id uint32, flags, clob pair)`. Each bot `cid` gets one
uint32 (`seconds-since-epoch (22 bits) << 10 | counter`), starting two seconds ahead of now and never below the last id saved in
`state/<channel>-dydx-clientid-*.json` (saved BEFORE use; covers many restarts in one second). `(client_id, GTB)` is recorded and
logged BEFORE the send. A timeout, a sequence mismatch or a repeated submit of the same cid re-sends the IDENTICAL OrderId + GTB.
An order the indexer never shows becomes `expired` only after `GTB x 1 s + 8 s` AND a reconcile read taken after that moment.
Until then `unsettled(sym)` is true.

**Truth = the indexer.** A CheckTx pass only means "in the mempool". Positions/equity/fills/order status come from REST
`/addresses/{a}/subaccountNumber/{n}`, `/orders`, `/fills` (every 5 s, 2 s while an order is in flight) and WS `v4_subaccounts`.
Fills de-duplicate by fill id and go out once through `on_fill`; fills before start are history. Position disagreement: the
indexer wins after 3 quiet seconds (60 s at most). `healthy()` is false when the WS is down, the last good indexer read is
older than 20 s, the indexer's `/height` is more than `dydx.max_indexer_lag_blocks` (default 20) behind the node, or the chain refused the key. An order is declared expired only when the wall clock AND the node height (>= GTB + 2) agree. REST budget 90 / 10 s (limit 100); at most 4 signed sends per second.

**Reconcile.** `start()`: market params, signer connect, trader != owner (else refuse), account + sequence from chain, subaccount
read (must exist), history marked seen, our open short-term orders cancelled (long-term/conditional orders are only reported:
`foreign_orders`). `resync()` (for the stall handler after a laptop sleep): sequence, height, full indexer read.
`stop()` cancels what is left. `liq_distance_pct`: single cross position, `short: (E + |s| p0) / (|s| (1 + mmf))`,
`long: (|s| p0 - E) / (|s| (1 - mmf))` from the oracle (XMR short 1.668 at 600 with 767 equity: 60.6%, the audit's figure).

**Sequence.** With `TxOptions(authenticators=...)` the client skips its sequence manager. The adapter keeps the OWNER's
sequence: read at start, +1 per accepted tx, re-read on a mismatch (the node's "expected N" is used), identical order re-sent once.

## Gate (`check_pair_gate`, dYdX primary)

| Mode | Needs |
|---|---|
| paper | nothing |
| testnet | taker config; `dydx_testnet` + a test hedge; **and every market must exist on the hedge testnet** (XMR does not exist on Lighter testnet, so a testnet XMR pair run is refused: use the selftest) |
| live | `live: true`, `--live`, `dydx.eligibility_confirmed: true` + `dydx.eligibility_reference`, hedge on Lighter **mainnet**, and `lighter.eligibility_confirmed: true` + `lighter.eligibility_reference` + `lighter.account_allocation: xmr-hedge` |

The Lighter-mainnet rule also applies to a TxFlow-primary pair that hedges on mainnet. Every flag is false/absent in every shipped config
(a test pins it). `DydxExchange.__init__` re-checks real-money/live_ok/eligibility (second lock).

## Key setup for Jenson (trade-only key)

The bot holds only a TRADER key + an authenticator id + your PUBLIC address. Never a mnemonic or owner key: the bot refuses to start.

1. **UI route**: dydx.trade > More > API Trading Keys: creates a key that cannot withdraw or transfer, but trades every market with all
   margin. Record the key (hex) and the authenticator id it shows.
2. **Script route** (`add_authenticator`, run on a machine you trust, owner key only there): register
   `Authenticator.compose(AuthenticatorType.AllOf, [Authenticator.signature_verification(trader_pubkey), Authenticator.compose(AuthenticatorType.AnyOf, [Authenticator.message_filter("/dydxprotocol.clob.MsgPlaceOrder"), Authenticator.message_filter("/dydxprotocol.clob.MsgCancelOrder")])])`
   then read the id with `get_authenticators(address)` (the last entry). The client also has `clob_pair_id_filter` / `subaccount_filter`
   helpers that could pin the key to XMR and subaccount 0; how they compose inside `AllOf` on cancels is NOT verified: try on testnet first.
3. **An authenticator cannot cap order size, position or leverage.** A leaked trader key can still trade the whole account badly
   (not withdraw). Keep ONLY bot capital in that dYdX account/subaccount.
4. Selftest step 8 proves the key cannot withdraw (the chain must reject).

## What is verified where

| | Offline (here) | Testnet (selftest) | CI (real client, pinned commit) |
|---|---|---|---|
| quantums/subticks math, rounding, client ids, idempotent resend, sequence-retry logic, expiry, dedupe, gate, creds, taker-only | yes (fake world) | | |
| the signer's use of `Market`, `TxOptions`, `Wallet`, proto fields, constants, offline signing with an authenticator extension | no | | yes (`test_dydx_client_real.py`) |
| a real CheckTx accepts a short-term IOC / reduce-only / cancel signed by a trader key | no | steps 4-7 | |
| the sequence behaviour of short-term orders (do they consume it?) | no | `seq mismatches` in step 4 | |
| authenticator rejects withdraw | no | step 8 | |
| fills/positions/orders JSON shapes of the indexer, `clientId` as a string, `/orders` list shape, lag | assumed from the docs | steps 4-7 | |
| `NodeClient.broadcast_message(..., tx_options=)` for the withdraw probe, `message.withdraw` args | no | step 8 | signature checked |

CI workflow suggestion (not added): a job on `ubuntu-latest`, `pip install -r requirements-dydx.txt pytest pytest-asyncio aiohttp websockets python-dotenv pyyaml`,
`pytest tests/test_dydx_client_real.py`. No secrets.

## Supply chain

PyPI advisory **GHSA-4f84-67cv-qrv3**: `dydx-v4-client` **1.1.5.post1** was published from a compromised account and contains malicious
code. The advisory's range also lists PyPI **1.1.6**, and the official repository still declares 1.1.5 at every commit since, so PyPI
1.1.6 cannot be traced to the official source. This repo therefore installs the client from **github.com/dydxprotocol/v4-clients at
commit e761be3e** (`requirements-dydx.txt`; CI asserts the source and commit), and only `lbot/dydx_signer.py` imports it, lazily: paper mode never loads it
(`test_paper_and_the_adapter_never_import_dydx_v4_client`). Do not install it on the laptop; use CI and, if you decide so, the trading host
(a venv of its own, hashes reviewed first).

## Runbook

`.env` on the trading host (testnet first):
```
DYDX_ENV=dydx_testnet
DYDX_ADDRESS=dydx1...            # the owner's public address
DYDX_SUBACCOUNT=0
DYDX_TRADER_PRIVATE_KEY=<hex trader key>
DYDX_AUTHENTICATOR_ID=<id>
```
Testnet funds: faucet.v4testnet.dydx.exchange (USDC to the subaccount). Then:
```
pip install -r requirements.txt -r requirements-dydx.txt
python -m lbot.dydx_selftest            # testnet only; refuses DYDX_ENV=dydx; PASS/FAIL table
```
(`python -m lbot.dn selftest` remains the Lighter/TxFlow pair selftest.) For live: `DYDX_ENV=dydx`, `dn.primary_env: dydx`, `mode: live`,
`live: true`, all flags above, then `python -m lbot.dn --config config.dn-xmr.yaml run --mode live --live`.

## Real-client calls NOT confirmed from source (the CI job settles each; `tests/test_dydx_client_real.py`)

| Call | Test |
|---|---|
| `NodeConfig(channel=grpc.aio.secure_channel(...))` (aio vs plain grpc channel) | `test_confirm_nodeconfig_takes_a_grpc_aio_secure_channel_and_nodeclient_keeps_it_for_close` |
| `NodeClient` keeping `config.channel` (used by `RealDydxSigner.close()`) | same test |
| `Order.Side.SIDE_BUY`, `Order.TIME_IN_FORCE_IOC` vs `Order.TimeInForce.TIME_IN_FORCE_IOC` attribute paths | `test_confirm_enum_attribute_paths` |
| `dydx_v4_client.indexer.rest.constants.OrderType.LIMIT` | same test |
| `KeyPair.from_hex` | `test_confirm_keypair_from_hex` |
| `broadcast_message` with a raw `MsgWithdrawFromSubaccount` + `TxOptions` (the selftest's step 8) | `test_confirm_a_raw_withdraw_message_signs_offline...` |
| gas/fee without simulation (`Builder.build` gives `fee.gas_limit > 0` offline) | same test; if it fails the signer must simulate first |
| `AllOf(signature, AnyOf(PlaceOrder, CancelOrder))` composes and passes the client's own validators | `test_confirm_the_anyof_place_cancel_authenticator_composes_and_validates` |

Until CI has run, treat every one of these as unproven.

## Open risks

- Short-term IOC + reduce-only + authenticators together are unverified on chain; the chain's short-term GTB window (older docs 20 blocks,
  newer 40) is assumed >= 15.
- Whether a sequence is consumed by short-term orders decides how often the mismatch-refresh path runs (harmless, one extra read).
- Indexer lag is unmeasured: the 8 s expiry margin and the 20 s staleness bound are guesses to tune after the selftest.
- Cross-margin account with other positions: `liq_distance_pct` ignores them.
- The pair bot's stall handler must call `resync()` (not wired here: that file belongs to another lane).
- The chain's per-block order limits are not read; the local cap (4/s) is far below any documented value.
