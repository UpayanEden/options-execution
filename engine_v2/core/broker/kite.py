"""Validate stored Condor legs against the Kite master and reconcile individual trade prints."""
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
import re
from zoneinfo import ZoneInfo


def number(raw):
    try:
        value = Decimal(str(raw))
    except InvalidOperation:
        raise ValueError("Invalid broker number") from None
    if not value.is_finite():
        raise ValueError("Nonfinite broker number")
    return value


def positive_integer(raw):
    if type(raw) is not int or raw <= 0:
        raise ValueError("Invalid broker quantity or identifier")
    return raw


@dataclass(frozen=True)
class KiteOption:
    key: str
    symbol: str
    instrument_token: int
    units: int
    limit: Decimal

    @classmethod
    def from_master(cls, step, instrument):
        spec = step["contract"]
        symbol = instrument["tradingsymbol"]
        # A recorder may use a local alias. Only an unambiguous exchange symbol
        # is acceptable on the execution boundary.
        if (not isinstance(symbol, str) or not symbol or spec["key"] not in (symbol, "NFO:" + symbol)
                or instrument["exchange"] != "NFO" or instrument["segment"] != "NFO-OPT"
                or instrument["name"] != spec["underlying"] or spec["kind"] not in ("CE", "PE")
                or instrument["instrument_type"] != spec["kind"]
                or str(instrument["expiry"]) != date.fromisoformat(spec["expiry"]).isoformat()
                or number(instrument["strike"]) != number(spec["strike"]) or number(spec["strike"]) <= 0):
            raise ValueError("Option master differs from the intended contract")
        lot = positive_integer(spec["lot"])
        freeze = positive_integer(spec["freeze"])
        tick = number(spec["tick"])
        units, limit = step["units"], number(step["limit"])
        if (lot != positive_integer(instrument["lot_size"]) or tick != number(instrument["tick_size"])
                or tick <= 0 or type(units) is not int or units == 0 or units % lot
                or abs(units) > freeze or limit <= 0 or limit % tick):
            raise ValueError("Invalid price, lot, or freeze quantity for this option")
        return cls(spec["key"], symbol, positive_integer(instrument["instrument_token"]), units, limit)


def order_parameters(leg, tag, validity):
    if not re.fullmatch("[A-Za-z0-9]{1,20}", tag) or validity not in ("DAY", "IOC"):
        raise ValueError("Invalid tag or missing order validity")
    return dict(variety="regular", exchange="NFO", tradingsymbol=leg.symbol, product="NRML",
                order_type="LIMIT", transaction_type="BUY" if leg.units > 0 else "SELL",
                quantity=abs(leg.units), price=format(leg.limit, "f"), tag=tag, validity=validity)


def confirm_execution(leg, tag, validity, order, trades, fees):
    """Confirm one saved intent using its order row, actual fills and per-fill fees in rupees."""
    expected = order_parameters(leg, tag, validity)
    for field in ("variety", "exchange", "tradingsymbol", "product", "order_type",
                  "transaction_type", "quantity", "tag", "validity"):
        if order[field] != expected[field]:
            raise ValueError("Order differs from saved intent")
    oid = order["order_id"]
    if (not isinstance(oid, str) or not oid or order["instrument_token"] != leg.instrument_token
            or number(order["price"]) != leg.limit):
        raise ValueError("Invalid order identity or limit")
    filled = order["filled_quantity"]
    status = order["status"]
    if (type(filled) is not int or not 0 <= filled <= abs(leg.units)
            or (status == "COMPLETE" and filled != abs(leg.units))
            or (status == "REJECTED" and filled != 0)
            or (status in ("COMPLETE", "CANCELLED", "REJECTED") and order["pending_quantity"] != 0)):
        raise ValueError("Inconsistent execution status")
    fills = []
    seen = set()
    for trade in trades:
        tid = trade["trade_id"]
        if (not isinstance(tid, str) or not tid or tid in seen or tid not in fees
                or trade["order_id"] != oid or trade["instrument_token"] != leg.instrument_token
                or any(trade[k] != expected[k] for k in ("exchange", "tradingsymbol", "product", "transaction_type"))):
            raise ValueError("Invalid or incomplete trade evidence")
        seen.add(tid)
        size = positive_integer(trade["quantity"]) * (1 if leg.units > 0 else -1)
        price = number(trade["average_price"])
        fee = number(fees[tid]) if fees[tid] is not None else None
        if price <= 0 or (price - leg.limit) * size > 0 or (fee is not None and fee < 0):
            raise ValueError("Invalid trade economics")
        instant = trade["fill_timestamp"]
        if not isinstance(instant, datetime):
            if not isinstance(instant, str) or not re.match(r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}", instant):
                raise ValueError("Missing execution time")
            instant = datetime.fromisoformat(instant)
        if instant.tzinfo is None:
            instant = instant.replace(tzinfo=ZoneInfo("Asia/Kolkata"))
        fills.append(dict(id=tid, units=size, price=str(price), fee=str(fee) if fee is not None else None,
                          at=instant.astimezone(timezone.utc).isoformat()))
    if sum(abs(fill["units"]) for fill in fills) != filled:
        raise ValueError("Order and trade quantities disagree")
    terminal = {"COMPLETE": "complete", "REJECTED": "rejected", "CANCELLED": "cancelled"}
    return dict(id=oid, tag=tag, contract=leg.key, units=leg.units,
                status=terminal.get(status, "working"), fills=fills)


class KiteExecutionSession:
    """Account-verified broker reads used when reviewing a saved order intent."""

    def __init__(self, api, client, generation, fill_fees):
        if not client or not callable(fill_fees) or type(generation) is not int or generation < 1:
            raise ValueError("Missing verified session or fee source")
        if api.profile().get("user_id") != client:
            raise ValueError("Broker session belongs to another account")
        self.api = api
        self.client = client
        self.generation = generation
        self.fill_fees = fill_fees

    def confirm(self, leg, tag, validity, *, before_read=lambda: None):
        before_read()
        matches = [row for row in self.api.orders() if row.get("tag") == tag]
        if len(matches) != 1:
            raise ValueError("Missing or ambiguous broker confirmation")
        order = matches[0]
        before_read()
        trades = self.api.order_trades(order["order_id"])
        fees = self.fill_fees(order["order_id"], trades) if trades else {}
        return confirm_execution(leg, tag, validity, order, trades, fees)


def verify_entry_sizing(deployment, symbol, legs):
    """Verify the complete, unsplit entry before any freeze-quantity slicing is dispatched."""
    count = deployment["entry_lots"].get(symbol)
    expiry = deployment["settings"].get("pinned")
    if symbol not in deployment["symbols"] or type(count) is not int or count < 1 or not expiry:
        raise ValueError("No saved live lot count and expiry for this stock")
    roles = set()
    for leg in legs:
        c = leg.contract
        if c.underlying != symbol or c.expiry != expiry or abs(leg.units) != count * c.lot:
            raise ValueError("Entry differs from the saved expiry or lot count")
        roles.add((c.kind, leg.units > 0))
    if (len(legs) != 4 or len({leg.contract.key for leg in legs}) != 4
            or len({leg.contract.lot for leg in legs}) != 1
            or roles != {("PE", True), ("PE", False), ("CE", True), ("CE", False)}):
        raise ValueError("Expected four distinct Condor legs of equal contract size")


@dataclass(frozen=True)
class KiteMarginPolicy:
    """V1's peak basket requirement, post-action capital headroom and per-position shift reserve."""
    min_free_fraction: Decimal
    reserve_per_position: Decimal
    entry_cash_fraction: Decimal | None = None
    entry_stock_cap: Decimal | None = None

    def __post_init__(self):
        if (not self.min_free_fraction.is_finite() or not 0 <= self.min_free_fraction < 1
                or not self.reserve_per_position.is_finite() or self.reserve_per_position < 0):
            raise ValueError("Invalid V1 margin policy")

        if (self.entry_cash_fraction is None) != (self.entry_stock_cap is None):
            raise ValueError("Both V1 entry capital limits are required")
        if self.entry_stock_cap is not None and (not self.entry_stock_cap.is_finite() or self.entry_stock_cap <= 0
                or not self.entry_cash_fraction.is_finite() or not 0 <= self.entry_cash_fraction <= 1):
            raise ValueError("Invalid V1 entry capital limits")

    def preview(self, api, legs, position_count_after_action, clock, *, before_read=lambda: None, entry=False):
        from .paper import MarketSnapshot
        if not legs or type(position_count_after_action) is not int or position_count_after_action < 1:
            raise ValueError("Missing basket or post-action position count")
        basket = [dict(exchange="NFO", tradingsymbol=leg.symbol, transaction_type="BUY" if leg.units>0 else "SELL",
                       variety="regular", product="NRML", order_type="LIMIT",
                       quantity=abs(leg.units), price=float(leg.limit)) for leg in legs]
        before_read()
        at = clock()
        preview = api.basket_order_margins(basket, consider_positions=True)
        before_read()
        equity = api.margins("equity")
        initial = number(preview["initial"]["total"])
        final = number(preview["final"]["total"])
        net = number(equity["net"])
        cash = number(equity["available"]["live_balance"])
        number(equity["available"].get("collateral", 0))
        used = number(equity.get("utilised", {}).get("debits", 0))
        if min(initial, final) < 0 or net <= 0:
            raise ValueError("Invalid basket requirement or available equity margin")
        required = max(initial, final)
        if entry:
            if self.entry_stock_cap is None or required > self.entry_stock_cap:
                raise ValueError("Missing or exceeded V1 per-stock margin cap")
            if cash < self.entry_cash_fraction * required:
                raise ValueError("Insufficient cash component for entry")
        free = net - required
        if free < position_count_after_action * self.reserve_per_position:
            raise ValueError("Insufficient margin for shift reserve")
        if free < self.min_free_fraction * (net + max(used, 0)):
            raise ValueError("Insufficient free margin headroom")
        if not 0 <= (clock() - at).total_seconds() <= 10:
            raise ValueError("Stale basket margin response")
        return MarketSnapshot(at, {}, net, required)
