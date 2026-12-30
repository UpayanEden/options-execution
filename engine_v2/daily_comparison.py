"""Read two sanitized daily journals and compare independently observed V1 live and V2 paper events."""
import argparse
from datetime import date,datetime
from decimal import Decimal
import json
from pathlib import Path
import re
from zoneinfo import ZoneInfo

IST=ZoneInfo("Asia/Kolkata")
KEY=("symbol","expiry","cycle","action","occurrence")
FIELDS=set(KEY)|{"at","state","sequence","realized","fees"}
STATES={"DONE","NEEDS_RECON","REJECTED","SKIPPED","ACTIVE","SIDE_FLAT","HOLD_OPERATOR"}
ACTIONS={"enter","adjust","exit"}


def amount(value):
    if not isinstance(value,str) or not re.fullmatch(r"-?\d{1,16}(?:\.\d{1,18})?",value):
        raise ValueError("Invalid money")
    return Decimal(value)


def validate(source,mode):
    if set(source)!={"date","mode","complete","strategy_version","actions"} or source["mode"]!=mode:
        raise ValueError("Wrong journal schema or mode")
    day=date.fromisoformat(source["date"])
    if type(source["complete"]) is not bool or not re.fullmatch(r"[a-zA-Z0-9._-]{1,64}",source["strategy_version"]):
        raise ValueError("Invalid provenance")
    indexed={}
    for r in source["actions"]:
        if set(r)!=FIELDS or not re.fullmatch(r"[A-Z0-9&.-]{1,40}",r["symbol"]) or r["state"] not in STATES:
            raise ValueError("Invalid decision")
        date.fromisoformat(r["expiry"])
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}/[1-9]\d{0,3}",r["cycle"]) or r["action"] not in ACTIONS:
            raise ValueError("Invalid position cycle")
        if type(r["occurrence"]) is not int or r["occurrence"]<1:
            raise ValueError("Invalid occurrence")
        at=datetime.fromisoformat(r["at"])
        if at.tzinfo is None or at.astimezone(IST).date()!=day:
            raise ValueError("Event outside observation day")
        for leg in r["sequence"]:
            if (set(leg)!={"kind","strike","units","price"} or leg["kind"] not in {"PE","CE"}
                or amount(leg["strike"])<=0 or type(leg["units"]) is not int or not leg["units"]
                or leg["price"] is not None and amount(leg["price"])<=0):
                raise ValueError("Invalid leg")
        if r["realized"] is not None:
            amount(r["realized"])
        if r["fees"] is not None and amount(r["fees"])<0:
            raise ValueError("Invalid charges")
        if not any(leg["price"] is not None for leg in r["sequence"]):
            if any(r[f] is not None and amount(r[f])!=0 for f in ("realized","fees")):
                raise ValueError("Nonzero accounting requires fill evidence")
        key=tuple(r[k] for k in KEY)
        if key in indexed:
            raise ValueError("Duplicate cycle/action identity")
        indexed[key]=r
    return indexed


def compare(live,paper):
    books=[validate(live,"live"),validate(paper,"paper")]
    if live["date"]!=paper["date"]:
        raise ValueError("Different comparison days")
    rows=[]
    for key in sorted(books[0].keys()|books[1].keys()):
        a,b=(book.get(key) for book in books)
        common=dict(zip(KEY,key))
        diff=[]
        delay=None
        if a and b:
            def sequence(r):
                return [(l["kind"],amount(l["strike"]),l["units"]) for l in r["sequence"]]
            if sequence(a)!=sequence(b):
                diff.append("legs")
            if [amount(x["price"]) if x["price"] is not None else None for x in a["sequence"]]!=[
                    amount(x["price"]) if x["price"] is not None else None for x in b["sequence"]]:
                diff.append("fill prices")
            if a["state"]!=b["state"]:
                diff.append("state")
            for field in ("realized","fees"):
                if a[field] is None or b[field] is None or amount(a[field])!=amount(b[field]):
                    diff.append(field)
            delay=(datetime.fromisoformat(b["at"])-datetime.fromisoformat(a["at"])).total_seconds()
        status=("Different" if diff else "Matched") if a and b else ("V1 only" if a else "V2 only")
        rows.append(dict(**common,status=status,differences=diff,delay_seconds=delay,v1=a,v2=b))
    def total(book,complete):
        if not complete or any(r["realized"] is None or r["fees"] is None for r in book.values()):
            return None
        return sum((amount(r["realized"])-amount(r["fees"]) for r in book.values()),Decimal(0))
    v1,v2=(total(books[0],live["complete"]),total(books[1],paper["complete"]))
    return dict(date=live["date"],v1_version=live["strategy_version"],v2_version=paper["strategy_version"],
        complete=live["complete"] and paper["complete"],rows=rows,v1_live_net=None if v1 is None else str(v1),
        v2_paper_net=None if v2 is None else str(v2),paper_minus_live=None if None in (v1,v2) else str(v2-v1))


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--v1",required=True,type=Path)
    parser.add_argument("--v2",required=True,type=Path)
    parser.add_argument("--output",required=True,type=Path)
    args=parser.parse_args()
    try:
        read=lambda p:json.loads(p.read_text())
        report=compare(read(args.v1),read(args.v2))
        with args.output.open("x") as dest:
            json.dump(report,dest,indent=2)
            dest.write("\n")
    except (ValueError,ArithmeticError,OSError,KeyError,TypeError):
        parser.exit(1,"Comparison unavailable. Check sanitized inputs, dates, coverage and output path.\n")
    print(f"{len(report['rows'])} comparison row(s); coverage {'complete' if report['complete'] else 'incomplete'}.")


if __name__=="__main__":
    main()
