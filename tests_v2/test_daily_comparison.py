from copy import deepcopy
import pytest
from engine_v2.daily_comparison import compare

def journal(mode):
    return {"date":"2026-12-29","mode":mode,"complete":True,"strategy_version":"baseline",
            "actions":[{"symbol":"DEMO","expiry":"2026-12-31","cycle":"2026-12-01/1","action":"adjust",
                        "occurrence":1,"at":"2026-12-29T05:10:00+00:00","state":"DONE","sequence":[
                            {"kind":"PE","strike":"100","units":5,"price":"4.20"}],"realized":"-15","fees":"2"}]}

def test_shift_difference_and_independent_pnl_totals():
    live,paper=journal("live"),journal("paper")
    paper["actions"][0].update(realized="-20",at="2026-12-29T05:10:04+00:00")
    paper["actions"][0]["sequence"][0]["strike"]="95"
    r=compare(live,paper)
    assert r["rows"][0]["differences"]==["legs","realized"]
    assert r["rows"][0]["delay_seconds"]==4
    assert r["v1_live_net"]=="-17" and r["v2_paper_net"]=="-22" and r["paper_minus_live"]=="-5"

def test_unknown_pnl_coverage_and_ambiguous_keys():
    live,paper=journal("live"),journal("paper")
    paper["actions"]=[]
    assert compare(live,paper)["rows"][0]["status"]=="V1 only"
    paper["complete"]=False
    assert compare(live,paper)["paper_minus_live"] is None
    live["actions"].append(deepcopy(live["actions"][0]))
    with pytest.raises(ValueError):
        compare(live,paper)
