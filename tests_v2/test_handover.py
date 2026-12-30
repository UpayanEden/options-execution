from pathlib import Path
import sqlite3
import pytest
from engine_v2.handover_rehearsal import Rehearsal, STEPS


@pytest.mark.parametrize("after",range(1,len(STEPS)+1))
def test_reopen_after_each_cutover_boundary_and_rollback(tmp_path,after):
    state=Rehearsal(tmp_path)
    state.initialize()
    for n in range(after):
        state.advance(STEPS[n])
        state=Rehearsal(tmp_path)
        state.assert_exclusive()
    state.rollback()
    state.assert_restored()


def test_gate_refuses_missing_writer_and_inventory_delta(tmp_path):
    r=Rehearsal(tmp_path)
    r.initialize()
    r.advance("freeze")
    r.advance("snapshot")
    with r.connect() as db:
        db.execute("UPDATE writers SET fenced=0 WHERE name='premium-exit'")
    with pytest.raises(ValueError,match="writer"):
        r.advance("prove-fence")
    r.rollback()
    r.assert_restored()


def test_changed_inventory_rolls_back_from_post_cutover_evidence(tmp_path):
    r=Rehearsal(tmp_path)
    r.initialize()
    for step in STEPS:
        r.advance(step)
    r.observe_simulated_exit()
    r.rollback()
    r.assert_restored()
    with r.connect() as db:
        assert db.execute("SELECT count(*) FROM book WHERE system='v1' AND units<>0").fetchone()[0]==0
        assert db.execute("SELECT count(*) FROM cash WHERE system='v1'").fetchone()[0]==8


def test_unmatched_position_and_missing_origin_stop_rehearsal(tmp_path):
    r=Rehearsal(tmp_path)
    r.initialize()
    for stage in STEPS[:3]:
        r.advance(stage)
    with r.connect() as db:
        db.execute("UPDATE cash SET units=0 WHERE system='v1' AND contract='PE90'")
    with pytest.raises(ValueError,match="original"):
        r.advance("import-owned")


def test_rollback_failure_keeps_both_writers_fenced(tmp_path):
    r=Rehearsal(tmp_path)
    r.initialize()
    for stage in STEPS:
        r.advance(stage)
    with r.connect() as db:
        db.execute("INSERT INTO uncertain VALUES('PE95')")
    with pytest.raises(ValueError,match="uncertainty"):
        r.rollback()
    with r.connect() as db:
        assert db.execute("SELECT v1,v2,entries FROM state").fetchone()==(0,0,0)
