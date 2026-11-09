"""A fake dYdX world for the adapter tests: an indexer (REST) and a signer (chain), no network, no real key.

The chain half records every order by OrderId (owner, client_id): a second send with the same client id is the SAME
order (it cannot create a second one). `script` entries steer the next signer call: "ok" | "timeout" |
("timeout_after_accept") | "seq" | ("reject", log).
"""
from __future__ import annotations

from lbot.dydx_signer import SequenceMismatch, ShortTermCancel, ShortTermOrder, SignerError, TxResult

OWNER = "dydx1" + "q" * 38
TRADER = "dydx1" + "p" * 38


def xmr_market(testnet=False):
    return {"ticker": "XMR-USD", "clobPairId": "64" if testnet else "94", "status": "ACTIVE",
            "atomicResolution": -8, "quantumConversionExponent": -9, "stepBaseQuantums": 1000000,
            "subticksPerTick": 1000000 if testnet else 100000, "tickSize": "0.1" if testnet else "0.01",
            "stepSize": "0.01", "initialMarginFraction": "0.2", "maintenanceMarginFraction": "0.1",
            "oraclePrice": "600.0", "nextFundingRate": "0.0001"}


class World:
    def __init__(self, testnet=False):
        self.market = xmr_market(testnet)
        self.height = 1000
        self.equity = "767.0"
        self.positions: dict = {}                 # ticker -> {"size": "-1.5", "side": "SHORT"}
        self.orders: dict[int, dict] = {}         # client_id -> indexer order row
        self.fills: list[dict] = []
        self.account = (7, 11)                    # (account_number, sequence) on chain
        self.script: list = []
        self.sent: list = []                      # every signer call: (kind, obj, sequence)
        self.fill_on_place = False
        self.fill_price = "600.5"
        self.seen_at_send: list = []              # hook results (what the adapter had recorded when a send happened)
        self.hook = None
        self.withdraw_result = TxResult(1, "unauthorized: message type not allowed", "")

    # ---------------- indexer
    async def get(self, path, params=None):
        params = params or {}
        if path == "/height":
            return {"height": str(self.height), "time": "2026-11-09T10:00:00Z"}
        if path == "/perpetualMarkets":
            return {"markets": {"XMR-USD": self.market}}
        if path.startswith("/addresses/"):
            return {"subaccount": {"equity": self.equity, "freeCollateral": self.equity,
                                   "openPerpetualPositions": dict(self.positions)}}
        if path == "/orders":
            return list(self.orders.values())
        if path == "/fills":
            return {"fills": list(self.fills)}
        if path.startswith("/orderbooks"):
            return {"bids": [{"price": "599.9", "size": "5"}], "asks": [{"price": "600.1", "size": "5"}]}
        raise AssertionError(f"unexpected GET {path}")

    # ---------------- chain
    def _order_row(self, o: ShortTermOrder, status="OPEN"):
        return {"id": f"uuid-{o.client_id}", "clientId": str(o.client_id), "status": status,
                "side": "SELL" if o.is_sell else "BUY", "size": str(o.quantums / 1e8), "price": str(o.price_f),
                "totalFilled": "0", "ticker": "XMR-USD", "goodTilBlock": str(o.good_til_block), "orderFlags": "0",
                "reduceOnly": o.reduce_only}

    def accept(self, o: ShortTermOrder):
        if o.client_id in self.orders:
            return "dup"
        if self.fill_on_place and o.tif == "ioc":
            row = self._order_row(o, "FILLED")
            row["totalFilled"] = row["size"]
            self.orders[o.client_id] = row
            size = o.quantums / 1e8
            self.fills.append({"id": f"fill-{len(self.fills) + 1}", "market": "XMR-USD", "side": row["side"],
                               "liquidity": "TAKER", "price": self.fill_price, "size": str(size),
                               "fee": f"{size * float(self.fill_price) * 0.0005:.6f}", "orderId": row["id"],
                               "createdAt": f"2026-11-09T10:00:{len(self.fills):02d}.000Z"})
            signed = -size if o.is_sell else size
            cur = float((self.positions.get("XMR-USD") or {}).get("size", 0)) + signed
            self.positions["XMR-USD"] = {"size": str(cur), "side": "SHORT" if cur < 0 else "LONG"}
            if abs(cur) < 1e-12:
                self.positions.pop("XMR-USD")
        else:
            self.orders[o.client_id] = self._order_row(o, "CANCELED" if o.tif == "ioc" else "OPEN")
        return "new"

    async def _step(self, kind, obj, sequence):
        self.sent.append((kind, obj, sequence))
        if self.hook:
            self.seen_at_send.append(self.hook(kind, obj))
        step = self.script.pop(0) if self.script else "ok"
        if step == "timeout":
            raise TimeoutError("lost")
        if step == "seq":
            raise SequenceMismatch("account sequence mismatch, expected 11, got 5", 11)
        if isinstance(step, tuple) and step[0] == "reject":
            return TxResult(int(step[2]) if len(step) > 2 else 5, step[1])
        if kind == "place":
            r = self.accept(obj)
            if step == "timeout_after_accept":
                raise TimeoutError("answer lost, order arrived")
            if r == "dup":
                return TxResult(5, "order already exists")
        elif kind == "cancel":
            row = self.orders.get(obj.client_id)
            if row:
                row["status"] = "CANCELED"
        self.account = (self.account[0], self.account[1] + 1)
        return TxResult(0, "")


class FakeSigner:
    def __init__(self, world: World, trader=TRADER):
        self.w, self._trader, self.closed = world, trader, False

    def trader_address(self):
        return self._trader

    async def connect(self):
        pass

    async def block_height(self):
        return self.w.height

    async def account(self):
        return self.w.account

    async def place(self, o, *, account_number, sequence):
        return await self.w._step("place", o, sequence)

    async def cancel(self, c, *, account_number, sequence):
        return await self.w._step("cancel", c, sequence)

    async def withdraw_probe(self, *, account_number, sequence):
        return self.w.withdraw_result

    async def close(self):
        self.closed = True


class FakeFeed:
    class _Book:
        mid = 600.0

    def __init__(self):
        self.books = {"XMR": self._Book()}


class XmrSpec:
    symbol, market_id, step, tick = "XMR", 94, 0.01, 0.01
