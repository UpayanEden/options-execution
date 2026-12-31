from datetime import date
from decimal import Decimal as D

import pytest

from engine_v2.core.broker.fake import FakeBroker
from engine_v2.core.orders.gateway import OrderGateway
from engine_v2.core.orders.reviewed_entry import reviewed_entry_prices
from engine_v2.strategies.iron_condor.policy import Settings
from test_live_market_guard import NOW, snapshot


def example():
    snap = snapshot()
    symbol = snap["symbols"]["DEMO"]
    symbol["strike_universe"] = {"2027-01-25": {"PE": [85,90,95,100], "CE": [100,105,110,115]}}
    steps = []
    quotes = []
    for seq, (kind,strike,units,bid,ask) in enumerate((
            ("PE",90,10,"1","1.05"), ("CE",110,10,"1.95","2"),
            ("PE",95,-10,"3","3.05"), ("CE",105,-10,"3","3.05"))):
        key = f"DEMO{strike}{kind}"
        spec = dict(key=key, underlying="DEMO", kind=kind, expiry="2027-01-25",
                    strike=str(strike), tick="0.05", lot=5, freeze=20)
        steps.append(dict(seq=seq,state="FILLED" if seq==0 else "NOT_SENT",
                          spec=dict(contract=spec,units=units,limit="1.00"),tag=f"DEMO{seq}"))
        quotes.append(dict(spec,at=NOW.isoformat(),bid=bid,ask=ask,last=bid,bid_size=10,ask_size=10))
    symbol["contracts"] = quotes
    fills = [dict(tag="DEMO0", contract="DEMO90PE",units=5,price=D("1.30")),
             dict(tag="DEMO0", contract="DEMO90PE",units=5,price=D("1.40"))]
    return snap,steps,fills,Settings(wing_points=D(5), pinned=date(2027,1,25))


def test_reprice_only_verified_unsent_legs_and_count_original_cash():
    snap,steps,fills,settings = example()
    rest,credit = reviewed_entry_prices(snap,steps,fills,settings,NOW,units=10,credit_floor=D("26.50"))
    assert [x["contract"]["key"] for x in rest]==["DEMO110CE","DEMO95PE","DEMO105CE"]
    assert [x["units"] for x in rest]==[10,-10,-10]
    assert credit == D("26.50")
    assert all(x["spec"]["limit"]=="1.00" for x in steps)
    with pytest.raises(ValueError,match="credit floor"):
        reviewed_entry_prices(snap,steps,fills,settings,NOW,units=10,credit_floor=D("26.51"))


@pytest.mark.parametrize("changed",["strikes","unconfirmed","fill","stale","quantity"])
def test_failed_repricing_precheck_never_submits_to_fake_broker(changed):
    snap,steps,fills,settings = example()
    if changed=="strikes": snap["symbols"]["DEMO"]["spot"]="110"
    if changed=="unconfirmed": steps[1]["state"]="SENDING"
    if changed=="fill": fills.pop()
    if changed=="stale": snap["symbols"]["DEMO"]["contracts"][1]["at"]="2026-12-31T05:58:00+00:00"
    if changed=="quantity":steps[2]["spec"]["units"]=-5
    broker=FakeBroker()
    gateway=OrderGateway(broker)
    with pytest.raises(ValueError):
        rest,_=reviewed_entry_prices(snap,steps,fills,settings,NOW,units=10,credit_floor=D(20))
        for spec in rest:
            gateway.submit("paper",spec["contract"]["key"],spec["units"],D(spec["limit"]))
    assert not broker.orders


def test_retry_expires_on_approval_day_and_requires_size_at_each_limit():
    from datetime import timedelta
    from engine_v2.core.orders.reviewed_entry import retry_prices
    snap,steps,fills,settings = example()
    terms = dict(contracts=[s["spec"]["contract"]["key"] for s in steps], units=10,
                 credit_floor=D("26.50"), session_day=NOW.date())
    assert retry_prices(snap, steps, fills, settings, NOW, **terms)[1] == D("26.50")
    for at in (NOW.replace(hour=9, minute=10), NOW + timedelta(days=1)):
        with pytest.raises(ValueError, match="window"):
            retry_prices(snap, steps, fills, settings, at, **terms)
    snap["symbols"]["DEMO"]["contracts"][2]["bid_size"] = 5
    with pytest.raises(ValueError, match="size"):
        retry_prices(snap, steps, fills, settings, NOW, **terms)


def test_retry_refuses_changed_or_acknowledged_orders():
    from engine_v2.core.orders.reviewed_entry import retry_prices
    snap,steps,fills,settings = example()
    terms = dict(contracts=[s["spec"]["contract"]["key"] for s in steps], units=10,
                 credit_floor=D("26.50"), session_day=NOW.date())
    steps[1]["broker_id"] = "DEMO-ACK"
    with pytest.raises(ValueError, match="acknowledgement"):
        retry_prices(snap, steps, fills, settings, NOW, **terms)
    steps[1]["broker_id"] = None
    terms["contracts"][1] = "DEMO-OTHER"
    with pytest.raises(ValueError, match="contracts"):
        retry_prices(snap, steps, fills, settings, NOW, **terms)


def test_broker_evidence_must_identify_only_the_reviewed_hedge():
    from engine_v2.core.orders.retry import verify_broker_evidence
    _, steps, fills, _ = example()
    held = steps[0]["spec"]["contract"]["key"]
    steps[0]["broker_id"] = "DEMO-ORDER"
    orders = [dict(order_id="DEMO-ORDER", tag=steps[0]["tag"], tradingsymbol=held, status="COMPLETE")]
    for index, fill in enumerate(fills):
        fill.update(trade_id=f"DEMO{index}", broker_id="DEMO-ORDER", at_time=NOW)
    confirmation = dict(id="DEMO-ORDER", tag=steps[0]["tag"], contract=held, status="complete", units=10,
                        fills=[dict(id=f["trade_id"], units=f["units"], price=str(f["price"]), at=NOW.isoformat()) for f in fills])
    verify_broker_evidence(steps, fills, orders, confirmation)
    for changed in (dict(status="OPEN"), dict(tag=steps[2]["tag"]), dict(tradingsymbol=held)):
        extra = dict(order_id="DEMO-OTHER", tag="DEMO-NEW", tradingsymbol="OTHER", status="CANCELLED")
        extra.update(changed)
        with pytest.raises(ValueError):
            verify_broker_evidence(steps, fills, orders+[extra], confirmation)
    confirmation["fills"][0]["price"] = "0.50"
    with pytest.raises(ValueError):
        verify_broker_evidence(steps, fills, orders, confirmation)


def test_explicit_later_cutoff_is_exclusive_and_never_rolls_to_another_day():
    from datetime import time, timedelta
    from engine_v2.core.orders.reviewed_entry import retry_prices, retry_window
    snap, steps, fills, settings = example()
    at = NOW.replace(hour=9,minute=44,second=59)  # 15:14:59 IST
    assert not retry_window(at, at.date())
    assert retry_window(at, at.date(), time(15,15))
    assert not retry_window(at+timedelta(seconds=1), at.date(), time(15,15))
    assert not retry_window(at+timedelta(days=1), at.date(), time(15,15))
    assert not retry_window(at, at.date(), time(15,30))
    snap["at"]=snap["symbols"]["DEMO"]["spot_at"]=at.isoformat()
    for quote in snap["symbols"]["DEMO"]["contracts"]:
        quote["at"]=at.isoformat()
    terms=dict(contracts=[s["spec"]["contract"]["key"] for s in steps],units=10,credit_floor=D("26.50"),session_day=at.date())
    with pytest.raises(ValueError,match="window"):
        retry_prices(snap,steps,fills,settings,at,**terms)
    assert retry_prices(snap,steps,fills,settings,at,cutoff=time(15,15),**terms)[1] == D("26.50")


def test_fixed_retry_prices_the_original_contracts_when_spot_selects_others():
    from engine_v2.core.orders.reviewed_entry import retry_prices
    snap,steps,fills,settings = example()
    snap["symbols"]["DEMO"]["spot"]="110"
    terms=dict(contracts=[s["spec"]["contract"]["key"] for s in steps], units=10,
               credit_floor=D("26.50"), session_day=NOW.date())
    with pytest.raises(ValueError,match="selects"):
        retry_prices(snap,steps,fills,settings,NOW,**terms)
    rest,gross=retry_prices(snap,steps,fills,settings,NOW,**terms,fixed_strikes=True)
    assert [s["contract"]["key"] for s in rest] == terms["contracts"][1:]
    assert gross == D("26.50")
    with pytest.raises(ValueError,match="credit floor"):
        retry_prices(snap,steps,fills,settings,NOW,**dict(terms, credit_floor=D("26.51")),fixed_strikes=True)
    snap["symbols"]["DEMO"]["contracts"][1]["ask_size"]=5
    with pytest.raises(ValueError,match="size"):
        retry_prices(snap,steps,fills,settings,NOW,**terms,fixed_strikes=True)
    snap["symbols"]["DEMO"]["strike_universe"]["2027-01-25"]["CE"].remove(110)
    with pytest.raises(ValueError,match="listed"):
        retry_prices(snap,steps,fills,settings,NOW,**terms,fixed_strikes=True)
