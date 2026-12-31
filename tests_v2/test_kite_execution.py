from datetime import date, datetime, timezone
from decimal import Decimal

import pytest

from engine_v2.core.broker.kite import KiteOption, order_parameters, confirm_execution

TAG = "abcdef0123456789abcd"
MASTER = dict(exchange="NFO", segment="NFO-OPT", tradingsymbol="DEMO26JAN100CE",
              name="DEMO", instrument_type="CE", expiry=date(2026, 1, 27),
              strike=100, lot_size=5, tick_size=0.05, instrument_token=17)
STEP = dict(contract=dict(key="NFO:DEMO26JAN100CE", underlying="DEMO", kind="CE",
                          expiry="2026-01-27", strike="100", lot=5, freeze=20, tick="0.05"),
            units=-10, limit="2.20")


def receipt():
    leg = KiteOption.from_master(STEP, MASTER)
    expected = order_parameters(leg, TAG, "DAY")
    order = dict(expected, order_id="sim-order", status="COMPLETE", filled_quantity=10,
                 pending_quantity=0, instrument_token=17)
    trade = dict(order_id="sim-order", trade_id="sim-trade", exchange="NFO", product="NRML",
                 tradingsymbol=MASTER["tradingsymbol"], instrument_token=17, transaction_type="SELL",
                 quantity=10, average_price=2.25, fill_timestamp=datetime(2026, 1, 5, 10))
    return leg, order, trade


def test_verified_contract_and_fill_are_translated_without_synthesizing_cash_or_time():
    leg, order, trade = receipt()
    result = confirm_execution(leg, TAG, "DAY", order, [trade], {"sim-trade": Decimal("0.51")})
    assert result["contract"] == STEP["contract"]["key"] and result["units"] == -10
    assert result["status"] == "complete" and result["id"] == "sim-order"
    assert result["fills"] == [dict(id="sim-trade", units=-10, price="2.25", fee="0.51",
                                    at="2026-01-05T04:30:00+00:00")]


@pytest.mark.parametrize("key,value", [("name","OTHER"),("segment","NFO-FUT"),("instrument_type","PE"),
    ("strike",105),("expiry","2026-02-01"),("lot_size",10),("tick_size",0.1),
    ("tradingsymbol","UNRELATED"),("instrument_token",0)])
def test_mismatched_master_fails_before_dispatch(key, value):
    with pytest.raises(ValueError):
        KiteOption.from_master(STEP, dict(MASTER, **{key:value}))


@pytest.mark.parametrize("field,value", [("units",1),("units",25),("limit","2.23"),("limit","NaN")])
def test_invalid_intent_cannot_be_translated(field, value):
    with pytest.raises(ValueError):
        KiteOption.from_master(dict(STEP, **{field:value}), MASTER)


@pytest.mark.parametrize("field,value", [("tag","another"),("price",1),("instrument_token",19),
    ("quantity",5),("transaction_type","BUY"),("filled_quantity",5),("order_type","MARKET"),
    ("product","MIS"),("validity","IOC"),("exchange","BFO"),("status","REJECTED")])
def test_inconsistent_broker_receipt_is_rejected(field, value):
    leg, order, trade = receipt()
    with pytest.raises(ValueError):
        confirm_execution(leg, TAG, "DAY", dict(order, **{field:value}), [trade], {"sim-trade":0})


def test_partial_fill_preserved_and_missing_or_duplicate_execution_evidence_rejected():
    leg, order, trade = receipt()
    partial=dict(order,status="CANCELLED",filled_quantity=5)
    one=dict(trade,quantity=5)
    result=confirm_execution(leg,TAG,"DAY",partial,[one],{"sim-trade":0})
    assert result["status"]=="cancelled" and result["fills"][0]["units"]==-5
    for trades, fees in [([one], {}), ([one,one], {"sim-trade":0}),
                         ([dict(one,average_price="1.90")], {"sim-trade":0}),
                         ([dict(one,order_id="other")], {"sim-trade":0})]:
        with pytest.raises(ValueError):
            confirm_execution(leg,TAG,"DAY",partial,trades,fees)


def test_session_checks_broker_account_and_requires_a_unique_tag():
    from engine_v2.core.broker.kite import KiteExecutionSession
    leg, row, trade = receipt()

    class OfflineKite:
        def profile(self):
            return {"user_id": "DEMO01"}

        def orders(self):
            return self.rows

        def order_trades(self, oid):
            assert oid == row["order_id"]
            return [trade]

    api = OfflineKite()
    def fees(oid, prints):
        assert oid == row["order_id"] and prints == [trade]
        return {"sim-trade": Decimal("0.51")}
    with pytest.raises(ValueError):
        KiteExecutionSession(api, "DEMO02", 1, fees)
    session = KiteExecutionSession(api, "DEMO01", 1, fees)
    assert session.client == "DEMO01" and session.generation == 1
    for rows in ([], [row, row]):
        api.rows = rows
        with pytest.raises(ValueError):
            session.confirm(leg,TAG,"DAY")
    api.rows=[row]
    assert session.confirm(leg,TAG,"DAY")["status"] == "complete"


def test_live_entry_must_match_saved_lots_and_expiry_on_all_four_legs():
    from engine_v2.core.broker.kite import verify_entry_sizing
    from types import SimpleNamespace
    from datetime import date
    deploy = dict(symbols=["DEMO"], entry_lots={"DEMO":2}, settings={"pinned":"2027-01-25"})
    legs = [SimpleNamespace(contract=SimpleNamespace(key=str(i),kind=kind,underlying="DEMO",expiry="2027-01-25",lot=50),units=qty)
            for i,(kind,qty) in enumerate([("PE",100),("PE",-100),("CE",100),("CE",-100)])]
    verify_entry_sizing(deploy, "DEMO", legs)
    for key, value in (("entry_lots",{}),("entry_lots",{"DEMO":3}),("settings",{"pinned":date(2027,2,23).isoformat()})):
        with pytest.raises(ValueError):
            verify_entry_sizing(dict(deploy, **{key:value}), "DEMO", legs)
    with pytest.raises(ValueError):
        verify_entry_sizing(deploy, "DEMO", legs[:3])


def test_kite_basket_preview_preserves_v1_reserve_and_considers_open_positions():
    from engine_v2.core.broker.kite import KiteMarginPolicy
    class QuotesOnly:
        def basket_order_margins(self, orders, consider_positions):
            assert consider_positions is True
            assert orders == [dict(exchange="NFO", tradingsymbol=MASTER["tradingsymbol"],
                    transaction_type="BUY", variety="regular", product="NRML", order_type="LIMIT",
                    quantity=5, price=2.5)]
            return {"initial":{"total":3000},"final":{"total":4000}}
        def margins(self, segment):
            assert segment=="equity"
            return {"net":10000,"available":{"live_balance":10000},"utilised":{"debits":2000}}
    leg=KiteOption("DEMO",MASTER["tradingsymbol"],17,5,Decimal("2.50"))
    clock=lambda: datetime(2026,12,31,5,0,tzinfo=timezone.utc)
    policy=KiteMarginPolicy(Decimal(".50"),Decimal("3000"))
    snap=policy.preview(QuotesOnly(),[leg],2,clock)
    assert (snap.available,snap.required,snap.at)==(Decimal(10000),Decimal(4000),clock())
    with pytest.raises(ValueError,match="reserve"):
        policy.preview(QuotesOnly(),[leg],3,clock)
    with pytest.raises(ValueError,match="headroom"):
        KiteMarginPolicy(Decimal(".51"),Decimal("0")).preview(QuotesOnly(),[leg],2,clock)


def test_verified_fill_can_explicitly_await_actual_fees():
    leg, order, trade = receipt()
    result = confirm_execution(leg, TAG, "DAY", order, [trade], {"sim-trade": None})
    assert result["fills"][0]["fee"] is None
    assert result["fills"][0]["units"] == -10
    with pytest.raises(ValueError):
        confirm_execution(leg, TAG, "DAY", order, [trade], {})


def test_production_entry_requires_v1_stock_cap_and_cash_component():
    from engine_v2.core.broker.kite import KiteMarginPolicy
    leg = KiteOption.from_master(STEP,MASTER)
    class Account:
        cash = "500"
        peak = "1000"
        def basket_order_margins(self,legs,consider_positions):
            return {"initial":{"total":self.peak},"final":{"total":self.peak}}
        def margins(self,segment):
            return {"available":{"live_balance":self.cash},"net":10000}
    api=Account()
    policy=KiteMarginPolicy(Decimal(".2"),Decimal(100),Decimal(".5"),Decimal(1000))
    now=lambda:datetime.now(timezone.utc)
    assert policy.preview(api,[leg],1,now,entry=True).required==1000
    api.cash="499.99"
    with pytest.raises(ValueError,match="cash"):
        policy.preview(api,[leg],1,now,entry=True)
    api.peak="1000.01"
    with pytest.raises(ValueError,match="stock"):
        policy.preview(api,[leg],1,now,entry=True)
