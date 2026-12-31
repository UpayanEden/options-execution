from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D

import pytest

from engine_v2.strategies.iron_condor.policy import (
    Condor, Context, Position, Quote, Settings, choose_expiry, entry_strikes
)
from engine_v2.core.orders.plan import Instrument

DAY=date(2026,1,5)
EXP=date(2026,1,27)
NOW=datetime(2026,1,5,4,0,tzinfo=timezone.utc)


def ctx():
    quotes={}
    for kind in ("PE","CE"):
        for k in (85,90,95,100,105,110,115):
            c=Instrument(f"{kind}{k}","DEMO",kind,EXP.isoformat(),D(k),5,50,D(".05"))
            price=D(6) if k in (95,105) else D(2)
            quotes[c.key]=Quote(c,price,price+D(".05"),50,50,NOW)
    return Context("DEMO",NOW,D(100),NOW,quotes,Settings(wing_points=D(5)),
                   eligible=True,units=5,trading_day=True,pre_expiry=date(2026,1,26))


def held():
    return Position("OPEN",EXP,5,"PE95","PE90","CE105","CE110",D(40),D(40))


def test_monthly_dates_group_before_dte_and_pinned_bypasses_window():
    dates=[date(2026,1,13),EXP]
    assert choose_expiry(DAY,dates,5,15,"monthly",None) is None
    assert choose_expiry(DAY,dates,5,15,"weekly",None)==dates[0]
    assert choose_expiry(DAY,dates,5,15,"monthly",EXP)==EXP


def test_strikes_and_credit_use_packaged_entry_sequence():
    c=ctx()
    result=Condor().evaluate(c)
    assert len(result)==1
    assert result[0].operation=="enter"
    assert [(x.contract.key,x.units) for x in result[0].legs]==[("PE90",5),("CE110",5),("PE95",-5),("CE105",-5)]
    assert not Condor().evaluate(replace(c,settings=replace(c.settings,wing_points=D(3))))
    assert not Condor().evaluate(replace(c,eligible=False))
    assert not Condor().evaluate(replace(c,at=NOW+timedelta(seconds=11)))
    assert not Condor().evaluate(replace(c,spot_at=NOW+timedelta(seconds=1)))


def test_shift_preserves_unthreatened_side_and_profit_has_priority():
    c=replace(ctx(),spot=D(95),position=held())
    shift,=Condor().evaluate(c)
    assert shift.operation=="adjust" and all(x.contract.kind=="PE" for x in shift.legs)
    assert [x.contract.key for x in shift.legs]==["PE95","PE85","PE90","PE90"]
    # Favourable close economics using fresh, positive marks and a previous-session calendar.
    for key,q in list(c.quotes.items()):
        if key in ("PE95","CE105"):
            c.quotes[key]=replace(q,bid=D("2.25"),ask=D("2.30"))
    exit_,=Condor().evaluate(replace(c,pre_expiry=DAY))
    assert exit_.operation=="exit"
    assert [x.units for x in exit_.legs]==[5,5,-5,-5]
    assert not Condor().evaluate(replace(c,position=replace(held(),state="NEEDS_RECON")))


def test_shift_cutoff_and_failed_margin_hold():
    c=replace(ctx(),spot=D("95.5"),position=held())
    assert not Condor().evaluate(replace(c,eligible=False))
    cutoff=NOW.replace(hour=9,minute=50)
    assert not Condor().evaluate(replace(c,at=cutoff,spot_at=cutoff))


def test_fixed_wing_and_percentage_wing_from_unsnapped_target():
    settings=Settings(put_distance=D(4),call_distance=D(4),wing_pct=D(3))
    puts=calls=[D(x) for x in range(80,121,5)]
    assert entry_strikes(D(100),settings,puts,calls)==(D(95),D(90),D(105),D(110))


def test_original_credit_must_come_from_all_entry_fills():
    from engine_v2.strategies.iron_condor.premium import original_premium
    fills=[("long_put",5,D(2)),("long_call",5,D(2)),("short_put",-2,D(5)),("short_put",-3,D(5)),("short_call",-5,D(7))]
    assert original_premium(fills,5)==D(40)
    assert original_premium(fills[:-1],5) is None


def test_server_sizing_and_exact_margin_boundaries():
    from engine_v2.strategies.iron_condor.capital import entry_units, margin_allows
    assert entry_units(2,3,5,D(100),D(500),D(300),D(1000))==10
    assert entry_units(0,0,5,D(100),D(500),D(300),D(1000))==15
    assert margin_allows(D(80),D(70),D(100),D(0),2,D(10),D(".2"))
    assert not margin_allows(D(80),D(70),D(100),D(1),2,D(10),D(".2"))


@pytest.mark.parametrize("spot,short_strike,kind,captured,expected", [
    ("100","95","PE","20","exit"),       # 50% on an ordinary session
    ("100","95","PE","19.95",None),
    ("100","97","PE","10","exit"),       # exactly 3% and exactly 25%
    ("100","103","CE","10","exit"),
    ("100","96.95","PE","10",None),
    ("100","103.05","CE","10",None),
    ("100","102","PE","10","exit"),      # already breached, before the put shift
    ("100","98","CE","10","exit"),
    ("100","97","PE","9.95",None),
])
def test_confirmed_exit_thresholds(spot,short_strike,kind,captured,expected):
    c=ctx()
    key="PE95" if kind=="PE" else "CE105"
    c.quotes[key]=replace(c.quotes[key],contract=replace(c.quotes[key].contract,strike=D(short_strike)))
    # At these quotes the close costs 40.50 for five units of all four legs.
    p=replace(held(),running_cash=D("40.50")+D(captured),opening_cash=D(40))
    actions=Condor().evaluate(replace(c,spot=D(spot),position=p))
    assert [a.operation for a in actions]==([expected] if expected else [])


def test_daily_exit_values_full_depth_and_ignores_flat_side():
    c=ctx()
    # Remaining call spread costs 2*6.05 + 3*7 - 5*2 = 23.10.
    c.quotes["CE105"]=replace(c.quotes["CE105"],ask_size=2,asks=((D("6.05"),2),(D(7),3)))
    p=replace(held(),flat_side="PUT",state="SIDE_FLAT",opening_cash=D(40),running_cash=D("43.10"))
    actions=Condor().evaluate(replace(c,position=p))
    assert [leg.limit for leg in actions[0].legs]==[D(7),D(2)]
    assert not Condor().evaluate(replace(c,position=replace(p,running_cash=D("43.09"))))
    # The retired short put is breached, but the active call is far away.
    assert not Condor().evaluate(replace(c,spot=D(94),position=replace(p,running_cash=D("33.10"))))


def test_unverified_exit_inputs_hold_before_shift_and_after_expiry():
    c=replace(ctx(),spot=D(95),position=held())
    assert not Condor().evaluate(replace(c,position=replace(c.position,opening_cash=None)))
    c.quotes["CE105"]=replace(c.quotes["CE105"],ask_size=1)
    assert not Condor().evaluate(c)
    assert not Condor().evaluate(replace(c,position=replace(c.position,expiry=DAY-timedelta(days=1))))


def test_expiry_session_evaluates_profit_exit_after_shift_cutoff():
    c=ctx()
    late=NOW.replace(hour=9,minute=55)  # 15:25 IST
    for key,q in c.quotes.items():
        c.quotes[key]=replace(q,at=late)
    p=replace(held(),expiry=DAY,opening_cash=D(40),running_cash=D("60.50"))
    for key,q in c.quotes.items():
        c.quotes[key]=replace(q,contract=replace(q.contract,expiry=DAY.isoformat()))
    c=replace(c,at=late,spot_at=late,pre_expiry=None,position=p,eligible=False)
    exit_,=Condor().evaluate(c)
    assert exit_.operation=="exit" and "50%" in exit_.reason
    assert not Condor().evaluate(replace(c,trading_day=False))


def test_missing_quote_for_exact_listed_short_never_substitutes_a_neighbour():
    c=ctx()
    grid={EXP.isoformat():{kind:tuple(q.contract.strike for q in c.quotes.values() if q.contract.kind==kind)
                            for kind in ("PE","CE")}}
    assert Condor().evaluate(replace(c,strike_universe=grid))
    missing=dict(c.quotes)
    missing.pop("PE95")
    assert not Condor().evaluate(replace(c,quotes=missing,strike_universe=grid))
