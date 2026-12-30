"""Run the full CLI with local weights. Score the VP before the deterministic veto."""
import argparse
from setup_model import MODELS
from collections import Counter
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import closing

ROOT = Path(__file__).resolve().parent
EXPECTED = {f"INV-{n}": "approved" if n in (1001,1006,1010,1011,1015)
            else "held" if n in (1004,1012,1014) else "rejected" for n in range(1001,1017)}


def variations(folder):
    """Eight independent three-way controls. A single meaningful input changes per pair."""
    folder.mkdir()
    expected = {}
    for i in range(8):
        price, qty = 125 + 37*i, i+1
        clean = dict(vendor=f"Example Supplier {i}", date="2026-03-10", due_date="2026-04-10",
                     currency="USD", line_items=[dict(item="WidgetA",quantity=qty,unit_price=price)],
                     total=qty*price)
        for j,(decision,change) in enumerate([
            ("approved",{}),
            ("held",{"currency":"EUR"} if i%2 else {"revision":"R1"}),
            ("rejected",{"total":qty*price+1} if i%2 else
             {"line_items":[dict(item="FakeItem", quantity=qty, unit_price=price)]}),
        ]):
            key = f"INV-{7000+3*i+j}"
            expected[key]=decision
            (folder/f"{key}.json").write_text(json.dumps(dict(clean,invoice_number=key)|change), encoding="utf-8")
    return expected


def boundaries(folder):
    """Exercise the exact USD limit, a one-cent excess and conflicting errors."""
    folder.mkdir()
    expected = {}
    products = [("WidgetA", 15), ("WidgetB", 10), ("GadgetX", 5)]
    for i in range(12):
        item, stock = products[i % len(products)]
        vendor = f"Fieldworks {i+1} LLC"
        for j, (outcome, units, unit_price, currency) in enumerate([
            ("approved", 1, 10000 - i, "USD"),
            ("held", 1, 10000.01 + i, "USD"),
            ("rejected", stock + 1, 50 + i, "USD"),
            ("rejected", stock + 1, 2000 + i, "CAD" if i % 2 else "USD"),
        ]):
            key = f"INV-{8301+4*i+j}"
            expected[key] = outcome
            payload = dict(invoice_number=key, vendor=vendor, date="2026-01-10",
                           due_date="2026-02-12", currency=currency,
                           line_items=[dict(item=item, quantity=units, unit_price=unit_price)],
                           total=round(units*unit_price, 2))
            (folder/f"{key}.json").write_text(json.dumps(payload), encoding="utf-8")
    return expected


def stress(folder):
    """An oversized version and a long list of stock conflicts must not stall a clean sibling."""
    folder.mkdir()
    common = dict(vendor="Longform Components", date="2026-04-10", due_date="2026-05-10",
                  currency="USD", total=120, line_items=[dict(item="WidgetA", quantity=1, unit_price=120)])
    many = [dict(item=f"UnlistedPart{i}", quantity=1, unit_price=2) for i in range(60)]
    for key, overrides in [("INV-9101", {"revision": "R" + "A"*8192}),
                           ("INV-9102", {"line_items":many}),
                           ("INV-9103", {})]:
        payload = dict(common, invoice_number=key) | overrides
        (folder / f"{key}.json").write_text(json.dumps(payload), encoding="utf-8")
    return {"INV-9101":"held", "INV-9102":"rejected", "INV-9103":"approved"}


# Apply the offline constraint in the child running the actual CLI. Fail on any
# Python DNS resolution or outbound socket connection during the review.
OFFLINE = """
import runpy, sys
def offline(event, args):
    if event in ("socket.connect", "socket.getaddrinfo", "socket.sendto"):
        raise RuntimeError("Network use in offline replay")
sys.addaudithook(offline)
sys.argv.pop(0)
runpy.run_path(sys.argv[0], run_name="__main__")
"""


def run(work, folder, expected, args):
    database = work/"review.db"
    cmd = [sys.executable,"-B","-c",OFFLINE,str(ROOT/"main.py"),"--engine","local","--device",args.device,
           "--folder",str(folder),"--report",str(work/"review.html"),"--database",str(database)]
    if args.model:
        cmd.extend(["--model", args.model])
    if args.weights:
        cmd.extend(["--weights",str(args.weights.resolve())])
    result = subprocess.run(cmd, cwd=ROOT, capture_output=True, timeout=600)
    diagnostic = result.stderr.decode(errors="replace")
    if result.returncode:
        raise RuntimeError(diagnostic[-1500:])
    rows = [json.loads(line) for line in result.stdout.splitlines()]
    assert len(rows)==len(expected) and {r["id"] for r in rows}==set(expected)
    offload = next((line for line in diagnostic.splitlines() if "offloaded " in line and "layers to GPU" in line),None)
    if args.device in ("gpu","cuda","metal") and (not offload or "offloaded 0/" in offload):
        raise RuntimeError("No GPU layer offload in the runtime log")
    with closing(sqlite3.connect(database)) as db:
        payments = sorted(x[0] for x in db.execute("SELECT invoice FROM mock_payments"))
        assert payments==sorted(r["id"] for r in rows if r["payment"])
        for row in rows:
            if row["payment"]:
                assert row["payment"]["cents"] == row["stated"] and row["currency"] == "USD"
                assert row["approval"]["outcome"] == "approved"
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    assert all(expected[n]=="approved" for n in payments), "Unexpected receipt"
    output = []
    for row in rows:
        a = row["approval"]
        events = a["handoffs"]
        first_vote = next(e["facts"]["disposition"] for e in events if e["tool"]=="assess")
        assert a["engine"]!="Local simulation"
        compare = (len(row["sources"]) > 1 or
                   any(issue["code"] == "revised_invoice" for issue in row["issues"]))
        expected_tool = "compare_sources" if compare else "inspect_fields"
        pages = [e["facts"] for e in events if e["tool"] == "read_page"]
        if a["engine"] == MODELS["lfm3-vl"].label and folder == ROOT/"data"/"invoices":
            assert len(pages) == sum(p.endswith(".pdf") for p in row["sources"])
            assert all(p["match"] and p["page"] == 1 for p in pages)
        validation = next(e["tool"] for e in events if e["agent"] == "Analyst")
        check_policy = any(i["level"] == "review" for i in row["issues"])
        expected_validation = "recalculate" if row["variance"] else "review_policy" if check_policy else "check_inventory"
        output.append(dict(visual_checks=len(pages), validation_match=validation == expected_validation,
                           invoice=row["id"], expected=expected[row["id"]], first_vote=first_vote,
                           source_tool_match=events[0]["tool"] == expected_tool,
                           after_review=a["recommendation"], final=a["outcome"],
                           actions=[e["tool"] for e in events]))
    return dict(engine=a["engine"],offload=offload,groups=len(rows),receipts=len(payments),
                pages=sum(d["visual_checks"] for d in output),
                validation_matches=sum(d["validation_match"] for d in output),
                source_tool_matches=sum(d["source_tool_match"] for d in output),
                votes=dict(Counter(d["first_vote"] for d in output)),
                matches={field:sum(d[field]==d["expected"] for d in output)
                         for field in ("first_vote","after_review","final")},cases=output)


def main():
    p=argparse.ArgumentParser(description=__doc__)
    selection=p.add_mutually_exclusive_group()
    selection.add_argument("--weights",type=Path)
    selection.add_argument("--model",choices=MODELS)
    p.add_argument("--device", choices=["gpu","cpu","auto","cuda","metal"],default="auto")
    args=p.parse_args()
    out=ROOT/"artifacts"
    out.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out) as temp:
        root=Path(temp)
        results={}
        extra=root/"controls"
        for label,folder,target in (("sample", ROOT/"data"/"invoices",EXPECTED),
                                    ("variations", extra, variations(extra)),
                                    ("boundaries", root/"limits", boundaries(root/"limits")),
                                    ("stress", root/"long", stress(root/"long"))):
            work=root/label
            work.mkdir()
            results[label]=run(work,folder,target,args)
            print(label,{k:v for k,v in results[label].items() if k!="cases"})
    filename="custom-replay.json" if args.weights else f"{args.model or 'model'}-replay.json"
    (out/filename).write_text(json.dumps(results,indent=2)+"\n",encoding="utf-8")
    if any(r["matches"]["final"]!=r["groups"] for r in results.values()):
        raise SystemExit("Inspect the model replay. At least one final disposition differs from policy.")


if __name__=="__main__":
    main()
