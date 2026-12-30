from datetime import date, datetime, timezone, timedelta
from decimal import Decimal as D
import pytest
from engine_v2.backtest.analytics import charges, metrics, replay_events


def test_options_costs_match_independent_hand_example():
    # Sell 100 options at 100. Brokerage 20, STT 15, exchange 3.553, SEBI .01,
    # GST on 23.563 at 18% = 4.24134. Total rupees 42.80434.
    fees=charges(date(2026,12,30),"options",-100,D(100))
    assert sum(fees.values())==D("42.80434")
    assert fees["stamp"]==0
    assert charges(date(2026,12,30),"options",100,D(100))["stamp"]==D(".3")
    with pytest.raises(ValueError):
        charges(date(2020,1,1),"options",5,D(1))


def test_close_signal_cannot_fill_on_same_or_future_observation():
    now=datetime(2026,12,30,4,tzinfo=timezone.utc)
    data=[{"at":(now+timedelta(seconds=n)).isoformat(),"price":str(p)} for n,p in ((0,10),(1,13),(2,15))]
    seen=[]
    def evaluate(row):
        seen.append(row["price"])
        return [row["price"]]
    results=[]
    replay_events(iter(data),evaluate,lambda old,current: results.append((old,current["price"])))
    assert seen==["10","13","15"] and results==[("10","13"),("13","15")]
    with pytest.raises(ValueError):
        replay_events([data[0],data[0]],evaluate,lambda *_:None)


def test_metrics_count_completed_positions_and_holdout_separately():
    trades=[dict(day="2026-12-01",symbol="A",net="12",cost="1"),
            dict(day="2026-12-02",symbol="B",net="-5",cost="2")]
    result=metrics(trades)
    assert result["net"]=="7" and result["drawdown"]=="5"
    assert result["profit_factor"]=="2.4" and result["by_stock"]=={"A":"12","B":"-5"}
