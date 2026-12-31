from datetime import datetime, timezone
from decimal import Decimal
import pytest
from engine_v2.core.orders.market_guard import validate_quote

NOW=datetime(2026,12,31,6,tzinfo=timezone.utc)
SPEC={"units":-10,"limit":"10.00","contract":{"key":"DEMO27JAN110CE","underlying":"DEMO","kind":"CE",
       "strike":"110","expiry":"2027-01-25","lot":5,"freeze":25,"tick":"0.05"}}

def snapshot():
    q=dict(**SPEC["contract"],at=NOW.isoformat(),bid="10",ask="10.05",last="10.05",bid_size=10,ask_size=10)
    ref=dict(day="2026-12-31",open="2026-12-31T09:15:00+05:30",close="2026-12-31T15:30:00+05:30",
             ban=[],ban_sha256="a"*64,freeze_sha256="b"*64,master="c"*20)
    return {"reference":ref,"at":NOW.isoformat(),"trading_day":True,"symbols":{"DEMO":{"spot":"100","spot_at":NOW.isoformat(),
            "strike_universe":{"2027-01-25":{"CE":["110"]}},"contracts":[q]}}}

@pytest.mark.parametrize("change",["stale","unverified","freeze","last","side","price"])
def test_stale_or_unsupported_quote_cannot_advance_order(change):
    data=snapshot()
    raw=data["symbols"]["DEMO"]
    if change=="stale": raw["contracts"][0]["at"]="2026-12-31T05:59:48+00:00"
    if change=="unverified": data["reference"]["ban"]=["DEMO"]
    if change=="freeze": raw["contracts"][0]["freeze"]=10
    if change=="last": raw["contracts"][0]["last"]="7"
    if change=="side": raw["contracts"][0]["kind"]="PE"
    if change=="price": raw["contracts"][0]["ask"]="9.80"
    with pytest.raises(ValueError):
        validate_quote(data,SPEC,"enter",NOW)

def test_live_quote_checks_allow_valid_order_and_require_a_real_observation():
    validate_quote(snapshot(),SPEC,"enter",NOW)
    with pytest.raises(ValueError):
        validate_quote(dict(snapshot(),trading_day=False),SPEC,"enter",NOW)


def test_whole_basket_requires_saved_strikes_and_premium_even_when_all_legs_are_fresh():
    from datetime import date
    from engine_v2.strategies.iron_condor.policy import Settings
    from engine_v2.core.orders.market_guard import check_entry_basket
    data=snapshot()
    raw=data["symbols"]["DEMO"]
    raw["contracts"]=[]
    grid={"PE":[85,90,95,100],"CE":[100,105,110,115]}
    raw["strike_universe"]={"2027-01-25":grid}
    steps=[]
    for kind,strike,units,price in (("PE",90,10,"2"),("CE",110,10,"2"),("PE",95,-10,"4"),("CE",105,-10,"4")):
        c=dict(SPEC["contract"],kind=kind,strike=str(strike),key=kind+str(strike))
        step=dict(contract=c,units=units,limit=price)
        raw["contracts"].append(dict(c,at=NOW.isoformat(),bid=price,ask=price,last=price,bid_size=20,ask_size=20))
        steps.append(step)
    good=Settings(wing_points=Decimal(5),pinned=date(2027,1,25))
    check_entry_basket(data,steps,good,NOW)
    from dataclasses import replace
    with pytest.raises(ValueError,match="premium"):
        check_entry_basket(data,steps,replace(good,minimum_credit_width=Decimal(".85")),NOW)
    with pytest.raises(ValueError,match="strikes"):
        check_entry_basket(data,steps,replace(good,put_distance=Decimal(10)),NOW)


def test_saved_buy_limit_below_new_bid_has_specific_pre_submission_reason():
    from engine_v2.core.orders.market_guard import EntryLimitOutsideQuote
    data = snapshot()
    step = dict(SPEC, units=10, limit="10.00")
    quote = data["symbols"]["DEMO"]["contracts"][0]
    quote.update(bid="10.05", ask="10.10", last="10.10")
    with pytest.raises(EntryLimitOutsideQuote, match="10.00.*10.05.*10.10"):
        validate_quote(data, step, "enter", NOW)
