from datetime import datetime,timezone,timedelta
import json
from pathlib import Path
from engine_v2.core.market_data.bridge import SharedFeed
from engine_v2.core.market_data.recorder import report
from engine_v2.simulated_session import simulated_day,START

def test_synthetic_websocket_ticks_publish_once_and_disconnect_blocks_consumers(tmp_path):
    master=next(simulated_day())
    for i,c in enumerate(master["contracts"],1):
        c["feed_id"]=str(i)
    facts={"at":START.isoformat(),"available":"80000","symbols":{"DEMO":{"required":"1000","units":50,
           "guards_verified":True,"blocked_sides":[],"freeze":{"DEMO-PE":100,"DEMO-CE":100}}}}
    snapshot=tmp_path/"snapshot.json"
    stream=SharedFeed(master,tmp_path/"prices",snapshot,lambda:facts)
    stream.connected(START)
    tick=dict(exchange_timestamp=START,last_price=5.0,depth={"buy":[{"price":4.9,"quantity":50}],
                                                             "sell":[{"price":5.1,"quantity":75}]})
    stream.ticks([dict(instrument_token=1,last_price=100,exchange_timestamp=START),
                  dict(tick,instrument_token=2),dict(tick,instrument_token=3)],START)
    data=json.loads(snapshot.read_text())
    assert data["symbols"]["DEMO"]["guards_verified"] and len(data["symbols"]["DEMO"]["contracts"])==2
    assert report(stream.db,stream.header)["quote_count"]==3
    stream.disconnected(START+timedelta(seconds=1))
    assert json.loads(snapshot.read_text())["symbols"]=={}
    stream.close()
    restarted=SharedFeed(master,tmp_path/"prices",snapshot,lambda:{})
    restarted.connected(START+timedelta(seconds=3))
    restarted.ticks([dict(tick,instrument_token=2)],START+timedelta(seconds=3))
    assert not json.loads(snapshot.read_text())["symbols"]
    restarted.close()


def test_ampersand_listed_instrument_roundtrips_but_session_remains_restricted():
    from engine_v2.core.market_data.models import manifest, validate_event
    import pytest
    master = next(simulated_day())
    for contract in master["contracts"]:
        contract["underlying"] = "M&M"
        contract["id"] = contract["id"].replace("DEMO", "M&M")
    header, ids = manifest(master)
    spot = master["contracts"][0]["id"]
    validate_event(dict(seq=1, kind="spot", contract=spot, timestamp=master["open"],
                        received_at=master["open"], last="10.0"), header, ids)
    with pytest.raises(ValueError):
        manifest(dict(master, session="unsafe&session"))
