"""Deterministic replay ordering, dated estimated fees, closed-trade statistics."""
from collections import defaultdict
from datetime import date,datetime
from decimal import Decimal
from functools import lru_cache
import json
from pathlib import Path


@lru_cache(maxsize=1)
def schedule():
    return json.loads(Path(__file__).with_name("rates.json").read_text())


def charges(day, segment, signed_units, price):
    table=schedule()
    if not date.fromisoformat(table["valid_from"])<=day<=date.fromisoformat(table["valid_through"]):
        raise ValueError("No verified fee schedule for this date")
    if not signed_units or not price.is_finite() or price<=0 or segment not in ("options","equity_intraday"):
        raise ValueError("Unsupported execution")
    rates=table[segment]
    turnover=price*abs(signed_units)
    brokerage=Decimal(rates["brokerage_cap"])
    if rates["brokerage_rate"]:
        brokerage=min(brokerage,turnover*Decimal(rates["brokerage_rate"]))
    exchange=turnover*Decimal(rates["exchange"])
    sebi=turnover*Decimal(table["sebi"])
    return dict(brokerage=brokerage,exchange=exchange,sebi=sebi,
                gst=(brokerage+exchange+sebi)*Decimal(table["gst"]),
                stamp=turnover*Decimal(table["stamp_buy"]) if signed_units>0 else Decimal(0),
                stt=turnover*Decimal(rates["stt_sell"]) if signed_units<0 else Decimal(0))


def replay_events(events,evaluate,fill):
    pending=[]
    previous=None
    for event in events:
        at=datetime.fromisoformat(event["at"])
        if at.tzinfo is None or previous is not None and at<=previous:
            raise ValueError("Replay timestamps must increase strictly")
        for decision in pending:
            fill(decision,event)
        pending=list(evaluate(event))
        previous=at
    return pending  # Report unfilled decisions at the dataset boundary.


def metrics(trades):
    equity=peak=fall=gains=losses=cost=Decimal(0)
    wins=loss_count=0
    monthly,stock=defaultdict(Decimal),defaultdict(Decimal)
    curve=[]
    for trade in trades:
        pnl=Decimal(trade["net"])
        equity+=pnl
        cost+=Decimal(trade["cost"])
        peak=max(peak,equity)
        fall=max(fall,peak-equity)
        wins+=int(pnl>0)
        loss_count+=int(pnl<0)
        gains+=max(pnl,0)
        losses+=max(-pnl,0)
        monthly[trade["day"][:7]]+=pnl
        stock[trade["symbol"]]+=pnl
        curve.append([trade["day"],str(equity)])
    return dict(net=str(equity),drawdown=str(fall),trades=len(trades),cost=str(cost),
                win_rate=str(Decimal(wins)/len(trades)) if trades else None,
                profit_factor=str(gains/losses) if losses else None,
                average_win=str(gains/wins) if wins else None,
                average_loss=str(-losses/loss_count) if loss_count else None,
                by_month={k:str(v) for k,v in monthly.items()},by_stock={k:str(v) for k,v in stock.items()},curve=curve)
