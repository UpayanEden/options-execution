"""Deterministic source of synthetic underlying and option quotes for one IST session."""
from datetime import datetime, timedelta, timezone

START = datetime(2026, 1, 5, 3, 45, tzinfo=timezone.utc)
MINUTES = 375


def simulated_day():
    contracts = []
    for kind in ("SPOT", "PE", "CE"):
        contract = dict(id="DEMO-" + kind, exchange="NSE" if kind == "SPOT" else "NFO",
                        underlying="DEMO", type=kind, lot=1 if kind == "SPOT" else 50,
                        tick="0.05", feed_id="SIM-" + kind)
        if kind != "SPOT":
            contract.update(expiry="2026-01-27", strike="100.00")
        contracts.append(contract)
    yield dict(kind="session", version=1, session="DEMO01-20260105", source="simulated",
               master="synthetic-v1", open=START.isoformat(),
               close=(START + timedelta(minutes=MINUTES)).isoformat(), contracts=contracts)
    seq = 0
    for minute in range(MINUTES + 1):
        at = (START + timedelta(minutes=minute)).isoformat()
        common = dict(timestamp=at, received_at=at)
        if minute in (45, 47, 120, 122):
            kind = {45: "disconnected", 47: "connected", 120: "unsubscribed", 122: "subscribed"}[minute]
            control = dict(kind=kind, seq=seq, **common)
            if minute >= 120:
                control["contract"] = "DEMO-CE"
            yield control
            seq += 1
        if 45 <= minute < 47:
            continue
        for contract in contracts:
            if contract["type"] == "CE" and 120 <= minute < 122:
                continue
            bid, ask = ("99.95", "100.05") if contract["type"] == "SPOT" else ("4.95", "5.05")
            yield dict(kind="quote", seq=seq, contract=contract["id"],
                       bid=bid, ask=ask, last="100.00" if contract["type"] == "SPOT" else "5.00",
                       bid_size=50, ask_size=75, bids=[dict(price=bid, size=50)],
                       asks=[dict(price=ask, size=75)], **common)
            seq += 1
        yield dict(kind="heartbeat", seq=seq, **common)
        seq += 1
    yield dict(kind="end", seq=seq, **common)
