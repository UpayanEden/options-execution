"""Offline handover exercise. All state, positions, writer proofs and fills are synthetic."""
from contextlib import closing,contextmanager
from decimal import Decimal
from pathlib import Path
import sqlite3
import tempfile

STEPS=("freeze","snapshot","prove-fence","import-owned","reconcile","manage-only","allow-entries")
WRITERS=("v1-runner","premium-exit","service-restarter","scheduled-job","manual-order-sheet","manual-recovery",
         "standalone-runner","v1-session-delivery")
# Rupees per unit, signed NSE contract units.
OPENING=(("PE90",5,"2"),("CE110",5,"2"),("PE95",-5,"6"),("CE105",-5,"6"))
CLOSING=(("PE95",5,"3"),("CE105",5,"3"),("PE90",-5,"1"),("CE110",-5,"1"))


class Rehearsal:
    def __init__(self,root):
        self.root=Path(root)
        self.path=self.root/"synthetic-state.sqlite"
        self.archive=self.root/"synthetic-v1-backup.sqlite"

    @contextmanager
    def connect(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            yield db

    def initialize(self):
        if self.path.exists():
            raise ValueError("Rehearsal requires a new directory")
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE state(singleton INTEGER PRIMARY KEY,step INTEGER NOT NULL,v1 INTEGER NOT NULL,
                    v2 INTEGER NOT NULL,entries INTEGER NOT NULL, reconciled INTEGER NOT NULL,
                    CHECK(v1+v2<=1),CHECK(entries=0 OR v2=1 AND reconciled=1));
                INSERT INTO state VALUES(1,0,1,0,0,0);
                CREATE TABLE writers(name TEXT PRIMARY KEY,fenced INTEGER NOT NULL);
                CREATE TABLE book(system TEXT NOT NULL,contract TEXT NOT NULL,units INTEGER NOT NULL,owner TEXT,
                                  PRIMARY KEY(system,contract));
                CREATE TABLE cash(system TEXT NOT NULL,seq INTEGER NOT NULL,contract TEXT NOT NULL,units INTEGER NOT NULL,
                                  price TEXT NOT NULL,PRIMARY KEY(system,seq));
                CREATE TABLE audit(seq INTEGER PRIMARY KEY,action TEXT NOT NULL);
                CREATE TABLE uncertain(contract TEXT PRIMARY KEY);
            """)
            db.executemany("INSERT INTO writers VALUES(?,0)",[(w,) for w in WRITERS])
            for system in ("v1","broker"):
                for seq,(k,q,p) in enumerate(OPENING):
                    db.execute("INSERT INTO book VALUES(?,?,?,?)",(system,k,q,"iron_condor" if system=="v1" else None))
                    db.execute("INSERT INTO cash VALUES(?,?,?,?,?)",(system,seq,k,q,p))

    @staticmethod
    def _book(db,system):
        return dict(db.execute("SELECT contract,units FROM book WHERE system=? AND units<>0 ORDER BY contract",(system,)))

    @staticmethod
    def _flows(db,system):
        return db.execute("SELECT seq,contract,units,price FROM cash WHERE system=? ORDER BY seq",(system,)).fetchall()

    @staticmethod
    def _copy(db,src,dst):
        # Rollback keeps history. New observations replace current inventory and append immutable fills.
        for k,u in db.execute("SELECT contract,units FROM book WHERE system=?",(src,)).fetchall():
            db.execute("""INSERT INTO book VALUES(?,?,?,'iron_condor') ON CONFLICT(system,contract)
                       DO UPDATE SET units=excluded.units,owner=excluded.owner""",(dst,k,u))
        for seq,k,u,p in Rehearsal._flows(db,src):
            db.execute("INSERT OR IGNORE INTO cash VALUES(?,?,?,?,?)",(dst,seq,k,u,p))
        if Rehearsal._flows(db,src)!=Rehearsal._flows(db,dst):
            raise ValueError("Conflicting execution evidence")

    def advance(self,stage):
        if stage=="snapshot" and not self.archive.exists():
            with self.connect() as source, closing(sqlite3.connect(self.archive)) as backup:
                source.backup(backup)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            step,=db.execute("SELECT step FROM state").fetchone()
            if step>=len(STEPS) or STEPS[step]!=stage:
                raise ValueError("Invalid handover sequence")
            if stage=="freeze":
                db.execute("UPDATE state SET v1=0")
                db.execute("UPDATE writers SET fenced=1")
            elif stage=="snapshot":
                with closing(sqlite3.connect(self.archive)) as restored:
                    if restored.execute("PRAGMA integrity_check").fetchone()!=("ok",) or self._flows(restored,"v1")!=self._flows(db,"broker"):
                        raise ValueError("Backup could not be verified")
            elif stage=="prove-fence":
                if set(db.execute("SELECT name FROM writers WHERE fenced=1"))!={(w,) for w in WRITERS}:
                    raise ValueError("Unfenced V1 writer detected")
            elif stage=="import-owned":
                if self._book(db,"v1")!=dict((k,u) for k,u,_ in OPENING) or self._flows(db,"v1")!=self._flows(db,"broker"):
                    raise ValueError("Missing original fill basis or ambiguous quantities")
                self._copy(db,"v1","v2")
            elif stage=="reconcile":
                if self._book(db,"v2")!=self._book(db,"broker") or db.execute("SELECT 1 FROM uncertain").fetchone():
                    raise ValueError("Inventory mismatch or unsettled order")
                db.execute("UPDATE state SET reconciled=1")
            elif stage=="manage-only":
                if db.execute("SELECT reconciled FROM state").fetchone()!=(1,) or db.execute("SELECT 1 FROM writers WHERE fenced=0").fetchone():
                    raise ValueError("Verified exclusive ownership required")
                db.execute("UPDATE state SET v2=1")
            elif stage=="allow-entries":
                if self._book(db,"v2")!=self._book(db,"broker"):
                    raise ValueError("New entries require current broker match")
                db.execute("UPDATE state SET entries=1")
            db.execute("UPDATE state SET step=step+1")
            db.execute("INSERT INTO audit(action) VALUES(?)",(stage,))
        self.assert_exclusive()

    def assert_exclusive(self):
        with self.connect() as db:
            a,b,entries,matched=db.execute("SELECT v1,v2,entries,reconciled FROM state").fetchone()
            if (a and b) or (entries and not (b and matched)) or (b and db.execute("SELECT 1 FROM writers WHERE fenced=0").fetchone()):
                raise AssertionError("Overlapping simulated order authority")

    def observe_simulated_exit(self):
        with self.connect() as db:
            if db.execute("SELECT v2 FROM state").fetchone()!=(1,):
                raise ValueError("Not managing synthetic open positions")
            for system in ("v2","broker"):
                for seq,(k,q,p) in enumerate(CLOSING,len(OPENING)):
                    db.execute("UPDATE book SET units=units+? WHERE system=? AND contract=?",(q,system,k))
                    db.execute("INSERT INTO cash VALUES(?,?,?,?,?)",(system,seq,k,q,p))

    def rollback(self):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            step,=db.execute("SELECT step FROM state").fetchone()
            db.execute("UPDATE state SET entries=0,v2=0,reconciled=0,v1=0")
            db.execute("INSERT INTO audit(action) VALUES('revoke-v2')")
            # This transaction commits the fence even if the subsequent comparison cannot complete.
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM uncertain").fetchone():
                raise ValueError("Both writers must stay fenced until the uncertainty is resolved")
            if step>=STEPS.index("manage-only")+1:
                if self._book(db,"v2")!=self._book(db,"broker") or self._flows(db,"v2")!=self._flows(db,"broker"):
                    raise ValueError("Unmatched post-cutover evidence")
                self._copy(db,"v2","v1")
            if self._book(db,"v1")!=self._book(db,"broker") or self._flows(db,"v1")!=self._flows(db,"broker"):
                raise ValueError("V1 cannot resume without reconciled inventory and cash")
            db.execute("UPDATE state SET step=0,v1=1")
            db.execute("UPDATE writers SET fenced=0")
            db.execute("INSERT INTO audit(action) VALUES('restore-v1-management')")

    def assert_restored(self):
        self.assert_exclusive()
        with self.connect() as db:
            if db.execute("SELECT v1,v2,entries FROM state").fetchone()!=(1,0,0):
                raise AssertionError("Rollback did not restore exclusive V1 authority")
            if self._book(db,"v1")!=self._book(db,"broker") or self._flows(db,"v1")!=self._flows(db,"broker"):
                raise AssertionError("Rollback lost inventory or execution cash")


def main():
    for boundary in range(1,len(STEPS)+1):
        with tempfile.TemporaryDirectory() as directory:
            r=Rehearsal(directory)
            r.initialize()
            for s in STEPS[:boundary]:
                r.advance(s)
            if boundary==len(STEPS):
                r.observe_simulated_exit()
            r=Rehearsal(directory)
            r.rollback()
            r.assert_restored()
    print("7 handover boundaries rehearsed; 7 rollbacks restored exclusive simulated V1 ownership.")
    print("Post-cutover close retained: 8 executions, flat broker inventory.")


if __name__=="__main__":
    main()
