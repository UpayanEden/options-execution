"""Validation for version 1 of the recorder's read-only feed format."""
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
import re

LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,95}")


INSTRUMENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9.&_:-]{0,95}")


def instrument_label(value):
    if not isinstance(value, str) or not INSTRUMENT.fullmatch(value):
        raise ValueError("Invalid exchange instrument identifier")
    return value


def label(value):
    if not isinstance(value, str) or not LABEL.fullmatch(value):
        raise ValueError("Invalid feed identifier")
    return value


def integer(value, minimum=0):
    if type(value) is not int or not minimum <= value < 2**63:
        raise ValueError("Invalid integer in feed")
    return value


def price(value):
    if not isinstance(value, str) or len(value) > 32:
        raise ValueError("Prices must be decimal strings")
    try:
        number = Decimal(value)
    except InvalidOperation:
        raise ValueError("Invalid price") from None
    if not number.is_finite() or number <= 0:
        raise ValueError("Price must be finite and positive")
    return number


def stamp(value):
    if not isinstance(value, str) or len(value) > 48:
        raise ValueError("Expected an ISO timestamp with UTC offset")
    instant = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if instant.tzinfo is None:
        raise ValueError("Timestamp requires UTC offset")
    return instant.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def fields(row, required, optional=()):
    if not isinstance(row, dict) or not set(required) <= row.keys() <= set(required) | set(optional):
        raise ValueError("Missing or unexpected feed fields")


def manifest(raw):
    fields(raw, ("kind", "version", "session", "source", "master", "open", "close", "contracts"))
    if raw["kind"] != "session" or integer(raw["version"]) != 1:
        raise ValueError("Expected a version 1 session header")
    for key in ("session", "source", "master"):
        label(raw[key])
    header = dict(raw, open=stamp(raw["open"]), close=stamp(raw["close"]))
    if header["open"] >= header["close"] or not isinstance(raw["contracts"], list) or not raw["contracts"]:
        raise ValueError("Invalid session window or contract universe")
    ids = set()
    feed_ids = set()
    for contract in raw["contracts"]:
        option = contract.get("type") in ("CE", "PE") if isinstance(contract, dict) else False
        required = ["id", "exchange", "underlying", "type", "lot", "tick", "feed_id"]
        if option:
            required.extend(["expiry", "strike"])
        fields(contract, required, ("freeze",))
        if "freeze" in contract and integer(contract["freeze"], 1) < integer(contract["lot"], 1):
            raise ValueError("Freeze quantity below one lot")
        for key in ("id", "underlying"):
            instrument_label(contract[key])
        for key in ("exchange", "feed_id"):
            label(contract[key])
        if contract["id"] in ids or contract["feed_id"] in feed_ids or contract["type"] not in ("SPOT", "CE", "PE"):
            raise ValueError("Duplicate or invalid contract")
        integer(contract["lot"], 1)
        price(contract["tick"])
        if option:
            if not isinstance(contract["expiry"], str):
                raise ValueError("Invalid option expiry")
            date.fromisoformat(contract["expiry"])
            price(contract["strike"])
        ids.add(contract["id"])
        feed_ids.add(contract["feed_id"])
    return header, ids


def validate_event(row, header, ids):
    if not isinstance(row, dict):
        raise ValueError("Expected a feed event")
    kind = row.get("kind")
    required = ["seq", "kind", "timestamp", "received_at"]
    if kind == "quote":
        required.extend(["contract", "bid", "ask", "bid_size", "ask_size", "last"])
        fields(row, required, ("bids", "asks"))
        if price(row["bid"]) > price(row["ask"]):
            raise ValueError("Crossed quote")
        price(row["last"])
        for side in ("bid", "ask"):
            integer(row[side + "_size"], 1)
            depth = row.get(side + "s", [])
            if not isinstance(depth, list):
                raise ValueError("Invalid depth")
            previous = None
            for i, level in enumerate(depth):
                fields(level, ("price", "size"))
                level_price = price(level["price"])
                integer(level["size"], 1)
                if i == 0 and (level_price != price(row[side]) or level["size"] != row[side + "_size"]):
                    raise ValueError("Depth disagrees with top of book")
                if previous is not None and (level_price >= previous if side == "bid" else level_price <= previous):
                    raise ValueError("Depth is out of order")
                previous = level_price
    elif kind == "spot":
        fields(row, required + ["contract", "last"])
        price(row["last"])
        if not any(c["id"] == row["contract"] and c["type"] == "SPOT" for c in header["contracts"]):
            raise ValueError("Expected spot instrument")
    elif kind in ("subscribed", "unsubscribed"):
        fields(row, required + ["contract"])
    elif kind in ("heartbeat", "connected", "disconnected", "end"):
        fields(row, required)
    else:
        raise ValueError("Unknown feed event")
    if "contract" in row and instrument_label(row["contract"]) not in ids:
        raise ValueError("Quote or subscription outside session universe")
    integer(row["seq"])
    event = dict(row, timestamp=stamp(row["timestamp"]), received_at=stamp(row["received_at"]))
    if not header["open"] <= event["timestamp"] <= header["close"]:
        raise ValueError("Event outside scheduled session")
    if kind == "end" and event["timestamp"] != header["close"]:
        raise ValueError("End marker requires scheduled close")
    return event
