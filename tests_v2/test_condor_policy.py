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
    return Position("OPEN",EXP,5,"PE95","PE90","CE105","CE110",D(8),D(8))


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


@pytest.mark.parametrize(("captured","distance","expected"),[
    ("5","9","half_credit"),("4.99","3.01",None),("2.50","3","quarter_credit_near_strike"),
    ("2.49","3",None),("2.50","3.01",None),("5",None,"half_credit"),("2.50",None,None),
])
def test_requested_thresholds_with_explicit_inputs(captured,distance,expected):
    from engine_v2.strategies.iron_condor.exit_review import proposed_threshold
    assert proposed_threshold(D(10),D(captured),None if distance is None else D(distance))==expected


def test_original_credit_must_come_from_all_entry_fills():
    from engine_v2.strategies.iron_condor.exit_review import original_premium
    fills=[("long_put",5,D(2)),("long_call",5,D(2)),("short_put",-2,D(5)),("short_put",-3,D(5)),("short_call",-5,D(7))]
    assert original_premium(fills,5)==D(40)
    assert original_premium(fills[:-1],5) is None


def test_separate_v1_equity_exit_uses_full_depth_and_whole_position_cash():
    from engine_v2.strategies.iron_condor.worker_exit import Depth, worker_exit_limits
    book={"A":-5,"B":5}
    depth={"A":Depth(NOW,(),((D("4"),2),(D("5"),3))),
           "B":Depth(NOW,((D("2"),7),),())}
    # 5*5 minus 5*2 is 15; exactly 15% of 100 exits.
    assert worker_exit_limits(book,depth,NOW,D(100),D(0),verified=True,eligible_session=True)=={"A":D(5),"B":D(2)}
    assert worker_exit_limits(book,depth,NOW,D(100),D(".01"),verified=True,eligible_session=True) is None
    assert worker_exit_limits(book,depth,NOW,D(100),D(0),verified=False,eligible_session=True) is None
    depth["A"]=replace(depth["A"],asks=((D(4),2),))
    assert worker_exit_limits(book,depth,NOW,D(100),D(0),verified=True,eligible_session=True) is None


def test_server_sizing_and_exact_margin_boundaries():
    from engine_v2.strategies.iron_condor.capital import entry_units, margin_allows
    assert entry_units(2,3,5,D(100),D(500),D(300),D(1000))==10
    assert entry_units(0,0,5,D(100),D(500),D(300),D(1000))==15
    assert margin_allows(D(80),D(70),D(100),D(0),2,D(10),D(".2"))
    assert not margin_allows(D(80),D(70),D(100),D(1),2,D(10),D(".2"))
