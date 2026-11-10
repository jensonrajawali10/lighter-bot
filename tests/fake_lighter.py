"""A small simulated Lighter account venue for end-to-end tests of the live code path.

FakeLighter plays the exchange behind LighterExchange: it implements the SignerPort (signing is a JSON
echo, sending applies the txs to a simulated own-order book with the real rules that matter here:
consecutive nonces, post-only crossing, unknown-order cancels), the REST calls the adapter makes, and it
pushes account-feed messages (orders, positions, trades) back into the adapter like the WebSocket would.
"""
from __future__ import annotations

import json

from lbot.signer_port import SendError, Signed


class FakeLighter:
    def __init__(self, feed, specs, account_index=7, clock=None, push=None):
        self.feed, self.specs, self.account = feed, specs, account_index
        self.clock = clock
        self.by_id = {sp.market_id: s for s, sp in specs.items()}
        self.orders: dict[int, dict] = {}       # client_order_index -> order dict
        self.nonce = 100
        self.positions: dict[str, float] = {s: 0.0 for s in specs}
        self.equity = 500.0
        self.trade_id = 1000
        self.sent: list[list[dict]] = []
        self.push = push                         # callable(msg) -> adapter.handle_account_msg
        self.fail_next: list = []                # exceptions / dicts to return from the next send()
        self.fail_after_apply: list = []         # exceptions raised AFTER the txs landed (a timeout on the reply)
        self.native_cancel_all_works = True
        self.modify_is_total = True
        self.leverage: dict[int, float] = {}

    # ------------------------------------------------------------------ SignerPort
    def check_client(self): return None

    def _s(self, kind, **kw):
        return Signed(14, json.dumps({"kind": kind, **kw}), f"h{kw.get('nonce')}-{kind}")

    def create_order(self, **kw): return self._s("create", **kw)
    def modify_order(self, **kw): return self._s("modify", **kw)
    def cancel_order(self, **kw): return self._s("cancel", **kw)
    def cancel_all(self, **kw): return self._s("cancel_all", **kw)
    def update_leverage(self, **kw): return self._s("leverage", **kw)
    def auth_token(self, ttl_s): return "tok"
    async def close(self): pass

    async def send(self, signed):
        if self.fail_next:
            f = self.fail_next.pop(0)
            if isinstance(f, Exception):
                raise f
            return f
        txs = [json.loads(s.tx_info) for s in signed]
        # the sequencer's rule: consecutive nonces starting at nextNonce
        for k, tx in enumerate(txs):
            if tx["nonce"] != self.nonce + k:
                raise SendError(400, 21104, "invalid nonce")
        self.nonce += len(txs)
        self.sent.append(txs)
        updates = []
        for tx in txs:
            u = self._apply(tx)
            if u:
                updates.append(u)
        if updates and self.push and not self.fail_after_apply:
            self.push({"type": "update/account_all_orders", "orders": {"0": updates}})
        if self.fail_after_apply:                # the sequencer took the txs, the caller never hears
            raise self.fail_after_apply.pop(0)
        return {"code": 200, "message": "ok", "tx_hash": [s.tx_hash for s in signed],
                "predicted_execution_time_ms": 50, "volume_quota_remaining": 1000}

    # ------------------------------------------------------------------ order rules
    def _apply(self, tx) -> dict | None:
        k = tx["kind"]
        if k == "create":
            sym = self.by_id[tx["market_index"]]
            sp = self.specs[sym]
            price, size = sp.px_f(tx["price"]), sp.sz_f(tx["base_amount"])
            bk = self.feed.books[sym]
            o = {"market_index": tx["market_index"], "client_order_index": tx["cid"], "is_ask": tx["is_ask"],
                 "price": f"{price}", "remaining_base_amount": f"{size}", "initial_base_amount": f"{size}",
                 "status": "open", "order_index": 10_000 + tx["cid"] % 1000, "reduce_only": tx["reduce_only"],
                 "time_in_force": "post-only" if tx["post_only"] else "immediate-or-cancel"}
            if tx["post_only"]:
                crosses = ((not tx["is_ask"] and bk.best_ask is not None and price >= bk.best_ask) or
                           (tx["is_ask"] and bk.best_bid is not None and price <= bk.best_bid))
                if crosses:
                    o["status"] = "canceled-post-only"
                    return o
                self.orders[tx["cid"]] = o
            else:
                o["status"] = "filled"                  # IOC: the tests drive fills explicitly
                self._fill_market(sym, tx["is_ask"], size, price)
            return o
        if k == "modify":
            o = self.orders.get(tx["cid"])
            if not o:
                return None
            sp = self.specs[self.by_id[o["market_index"]]]
            o["price"] = f"{sp.px_f(tx['price'])}"
            new = sp.sz_f(tx["base_amount"])
            o["remaining_base_amount"] = f"{new}"
            return dict(o)
        if k == "cancel":
            o = self.orders.pop(tx["cid"], None)
            if not o:
                return None
            return {**o, "status": "canceled"}
        if k == "cancel_all":
            if not self.native_cancel_all_works:
                return None
            mi = tx.get("market_index")
            sel = [c for c, o in self.orders.items() if mi is None or o["market_index"] == mi]
            gone = [{**self.orders[c], "status": "canceled"} for c in sel]
            for c in sel:
                del self.orders[c]
            if gone and self.push:
                self.push({"type": "update/account_all_orders", "orders": {"0": gone}})
            return None
        if k == "leverage":
            self.leverage[tx["market_index"]] = tx["leverage"]
        return None

    # ------------------------------------------------------------------ the world acting on us
    def _fill_market(self, sym, is_ask, size, price):
        sign = -1 if is_ask else 1
        self.positions[sym] += sign * size
        self._push_account(sym, is_ask, price, size, maker=False)

    def trade_through(self, sym, taker_buy: bool, size=None):
        """A real trade hits our resting order on the opposite side (we are the maker)."""
        for cid, o in list(self.orders.items()):
            if self.by_id[o["market_index"]] != sym or o["is_ask"] != taker_buy:
                continue
            sp = self.specs[sym]
            qty = float(o["remaining_base_amount"]) if size is None else min(size, float(o["remaining_base_amount"]))
            price = float(o["price"])
            sign = -1 if o["is_ask"] else 1
            self.positions[sym] += sign * qty
            rem = float(o["remaining_base_amount"]) - qty
            if rem < sp.step / 2:
                self.orders.pop(cid)
                o2 = {**o, "status": "filled", "remaining_base_amount": "0"}
            else:
                o["remaining_base_amount"] = f"{rem}"
                o2 = dict(o)
            self._push_account(sym, o["is_ask"], price, qty, maker=True, cid=cid)
            if self.push:
                self.push({"type": "update/account_all_orders", "orders": {"0": [o2]}})
            return cid
        return None

    def _push_account(self, sym, sold, price, size, maker, cid=0):
        self.trade_id += 1
        t = {"trade_id": self.trade_id, "market_id": self.specs[sym].market_id, "price": str(price),
             "size": str(size), "ask_account_id": self.account if sold else 99,
             "bid_account_id": 99 if sold else self.account, "is_maker_ask": (sold if maker else not sold),
             "maker_fee": 0, "taker_fee": 0, "ask_client_id": cid if sold else 5, "bid_client_id": 5 if sold else cid}
        pos = {str(self.specs[sym].market_id): {"market_id": self.specs[sym].market_id,
                                                "position": str(abs(self.positions[sym])),
                                                "sign": 1 if self.positions[sym] >= 0 else -1,
                                                "liquidation_price": "0"}}
        if self.push:
            self.push({"type": "update/account_all", "positions": pos, "trades": {"0": [t]}})

    # ------------------------------------------------------------------ REST
    async def get(self, path, params=None, headers=None):
        if path == "/":
            return {"status": 200, "network_id": 1, "timestamp": int(self.clock()) if self.clock else 0}
        if path == "/api/v1/nextNonce":
            return {"code": 200, "nonce": self.nonce}
        if path == "/api/v1/account":
            return {"accounts": [{"total_asset_value": str(self.equity), "collateral": str(self.equity),
                                  "l1_address": "0x1234567890abcdef1234567890abcdef12345678",
                                  "positions": [{"market_id": self.specs[s].market_id, "position": str(abs(q)),
                                                 "sign": 1 if q >= 0 else -1, "liquidation_price": "0"}
                                                for s, q in self.positions.items() if q]}]}
        if path == "/api/v1/orderBookOrders":
            bk = getattr(self, "rest_book", {}).get(self.by_id[params["market_id"]])
            return {"bids": [{"price": str(bk[0])}], "asks": [{"price": str(bk[1])}]} if bk else {"bids": [], "asks": []}
        if path == "/api/v1/accountActiveOrders":
            return {"orders": [dict(o) for o in self.orders.values()]}
        raise AssertionError(path)
