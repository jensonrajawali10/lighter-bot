# dYdX v4 order API: research for the XMR pair's order adapter (9 Nov 2026)

Source: a Sonnet research lane, 9 Nov 2026, reading docs.dydx.xyz, dydxprotocol/v4-clients (v4-client-py-v2),
dydxprotocol/v4-chain, PyPI JSON and the public indexers. Items marked "not verified" must be checked on testnet.

## Supply-chain warning (read first)
- Package `dydx-v4-client`, latest **1.1.6** (12 Feb 2026). PyPI lists advisory **GHSA-4f84-67cv-qrv3**: version
  **1.1.5.post1 was published from a compromised account and contains malicious code**. Never install 1.1.5.post1.
- Decision for this repo (9 Nov): the client is NOT installed on Jenson's laptop by Claude. The adapter codes
  against the client's published source (read, not executed); the real client runs only in GitHub Actions (an
  ephemeral runner, no keys) for offline order-building tests. Installing it on the trading host is Jenson's call
  (RUNBOOK), pinned to 1.1.6.

## Client
- Async only. Classes: `NodeClient`, `Wallet`, `Market`, `TxOptions`, `IndexerClient`, `IndexerSocket`.
- `place_order(wallet, order, tx_options=None)`; `cancel_order(wallet, order_id, good_til_block=None,
  good_til_block_time=None, tx_options=None)`; `batch_cancel_orders(wallet, subaccount_id, short_term_cancels,
  good_til_block, tx_options=None)`.
- Orders: `market.order_id(address, subaccount, client_id, OrderFlags.SHORT_TERM)` then
  `market.order(order_id, OrderType.LIMIT, side, size=..., price=..., time_in_force=..., reduce_only=...,
  good_til_block=...)`. IOC enum name expected `Order.TimeInForce.TIME_IN_FORCE_IOC` (from v4-proto; not verified).
- Dependencies: grpcio >= 1.76, v4-proto 9.x, bip-utils, coincurve 20, httpx 0.27, websocket-client, pycryptodome,
  bech32. Windows support undocumented.

## Orders
- Short-term: in validator memory, `good_til_block` <= current height + window (docs: 40 blocks; older docs 20;
  examples use +10..+20). Best-effort cancels. IOC and FOK are short-term only.
- Long-term (stateful): `good_til_block_time` <= +95 days; limited (example 2 per block, 20 per 100 blocks).
- OrderId = (subaccount owner + number, client_id uint32, order_flags, clob_pair_id). Short-term orders are
  replaceable by re-sending the same OrderId with a higher GTB; duplicate-rejection is not documented.
- Reduce-only on short-term IOC: accepted by the client's `order()`, not verified on chain.

## Trade-only key (permissioned keys / authenticators)
- Types: SignatureVerification, MessageFilter, SubaccountFilter, ClobPairIdFilter, AllOf, AnyOf.
- Owner adds: `node.add_authenticator(owner_wallet, Authenticator.compose(AllOf, [signature_verification(trader_pub),
  message_filter(...)]))`; bot signs with `TxOptions(authenticators=[auth_id], sequence=..., account_number=...)`.
- Needs place AND cancel allowed (MsgPlaceOrder, MsgCancelOrder; MsgBatchCancel if used): use AnyOf of two
  message filters unless the separator form is confirmed. Not verified: separator syntax, max authenticators.
- UI alternative: dydx.trade More > API Trading Keys: a key that cannot withdraw or transfer, but trades all
  cross markets with all margin.
- Limits: an authenticator cannot cap position, order size or leverage. Keep only bot capital in that account.
- With tx_options the client skips its sequence manager: the adapter manages the account sequence itself.

## Confirmation and reconciliation
- Indexer WS `v4_subaccounts` (orders, fills, positions; initial snapshot then updates); REST `/fills`,
  `/orders`, `/addresses/{address}/subaccountNumber/{n}`. REST limit 100 requests / 10 s / IP. Lag undocumented.
- Restart: positions and fills from the indexer are the truth; short-term orders expire within the window.

## XMR-USD
| | mainnet | testnet |
|---|---|---|
| clobPairId | 94 | 64 |
| atomicResolution | -8 | -8 |
| quantumConversionExponent | -9 | -9 |
| stepBaseQuantums | 1,000,000 | 1,000,000 |
| subticksPerTick | 100,000 | 1,000,000 |
| tickSize / stepSize | 0.01 / 0.01 | 0.1 / 0.01 |
| IMF / MMF | 0.2 / 0.1 | same |
Thin: ~117 trades and ~$8.9k volume a day (9 Nov snapshot). Read ids from the indexer, never hard-code them.

## Other
- Rate limits per account (subaccounts share); live values at `<REST node>/dydxprotocol/clob/block_rate`.
- Fees: tier 1 taker 5 bps, maker 1 bp (2025 table). The 2025 API fee rebate is not confirmed for 2026: plan
  on base rates.
- Testnet: chain `dydx-testnet-4`, faucet `faucet.v4testnet.dydx.exchange`, gRPC `oegs-testnet.dydx.exchange:443`;
  mainnet chain `dydx-mainnet-1`, gRPC `oegs.dydx.trade:443`.
