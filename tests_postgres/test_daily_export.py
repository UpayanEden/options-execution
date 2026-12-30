from test_trading import AT,ENTRY,setup_gateway
from engine_v2.export_paper_day import export
from engine_v2.daily_comparison import compare
from copy import deepcopy
import json


def test_actual_gateway_ledger_to_comparison(tmp_path):
    gw,_,inst=setup_gateway(tmp_path)
    plan=gw.plan(inst,"entry","enter","DEMO",ENTRY)
    gw.drain(plan.id)
    paper=export(gw.dsn,gw.client,inst,AT.date(),"test",True)
    assert gw.client not in json.dumps(paper)
    assert len(paper["actions"][0]["sequence"])==4
    observed=deepcopy(paper)
    observed["mode"]="live"
    observed["actions"][0]["sequence"][0]["price"]="2.05"
    result=compare(observed,paper)
    assert result["rows"][0]["differences"]==["fill prices"]
