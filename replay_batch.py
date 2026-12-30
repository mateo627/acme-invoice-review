"""Repeatable throughput replay with real inference and isolated invoice identities."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
from time import perf_counter

from main import audit, write_report, render
from reasoning import load_engine
from setup_model import MODELS

ROOT = Path(__file__).resolve().parent


def generate(folder, size):
    expected = {}
    for n in range(size):
        invoice = f"INV-{20000 + n}"
        which = n % 5
        qty = 20 if which == 2 else 2
        part = "WidgetB" if which == 4 else "WidgetA"
        cost = 25 + (n * 13) % 301
        order = dict(invoice_number=invoice, vendor=f"Example Supply {n} LLC", date="2026-02-08",
                     due_date="2026-03-08", currency="EUR" if which == 1 else "USD",
                     total=cost*qty + int(which == 3),
                     line_items=[dict(item=part, quantity=qty, unit_price=cost)])
        expected[invoice] = ("approved", "held", "rejected", "rejected", "approved")[which], cost*qty*100
        (folder / f"source{n}.json").write_text(json.dumps(order), encoding="utf-8")
    return expected


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--device", default="auto")
    selection = p.add_mutually_exclusive_group()
    selection.add_argument("--weights", type=Path)
    selection.add_argument("--model", choices=MODELS)
    p.add_argument("--compare", type=Path, help="Require identical decisions and routes to a previous replay.")
    p.add_argument("--size", type=int, default=160)
    p.add_argument("--no-cache", action="store_true")
    args = p.parse_args()
    root = ROOT / "artifacts"
    root.mkdir(exist_ok=True)
    start = perf_counter()
    backend = load_engine("local", args.weights, args.device, model=args.model)
    backend.cache_enabled = not args.no_cache
    startup = perf_counter() - start
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        work = Path(tmp)
        folder = work / "invoices"
        folder.mkdir()
        expected = generate(folder, args.size)
        db = work / "invoices.db"
        start = perf_counter()
        rows = audit(folder, db, backend=backend)
        write_report(work / "report.html", render(rows))
        elapsed = perf_counter() - start
        assert len(rows) == len(expected)
        payments = {}
        trace = {}
        for row in rows:
            ident = row["id"]
            decision, amount = expected[ident]
            a = row["approval"]
            assert a["outcome"] == decision, (ident, a["outcome"], decision)
            assert (row["payment"] is not None) == (decision == "approved")
            if row["payment"]:
                assert row["payment"]["cents"] == amount
                assert row["payment"]["vendor"] == row["vendor"]
                assert row["payment"]["invoice"] == ident
                payments[ident] = row["payment"]["reference"]
            trace[ident] = [a["recommendation"], a["outcome"], [e["tool"] for e in a["handoffs"]]]
        assert set(trace) == set(expected)
        assert len(set(payments.values())) == len(payments)
        with closing(sqlite3.connect(db)) as conn:
            assert conn.execute("SELECT count(*) FROM decisions").fetchone()[0] == len(rows)
            assert dict(conn.execute("SELECT invoice, receipt FROM mock_payments")) == payments
        metrics = dict(invoices=len(rows), receipts=len(payments), engine=backend.label,
                       generations=backend.calls, reused=getattr(backend, "hits", 0),
                       startup_seconds=round(startup, 3), review_seconds=round(elapsed, 3))
        if args.compare:
            before = json.loads(args.compare.read_text(encoding="utf-8"))
            assert before["metrics"]["engine"] == backend.label
            assert trace == before["trace"], "The agent routes or recommendations changed"
            metrics["matched_traces"] = len(trace)
            metrics["fewer_decodes_factor"] = round(before["metrics"]["generations"]/backend.calls, 2)
            metrics["speedup"] = round(before["metrics"]["review_seconds"]/elapsed, 2)
        print(metrics)
        filename = "batch-uncached.json" if args.no_cache else "batch.json"
        if args.model:
            filename = args.model + "-" + filename
        (root / filename).write_text(json.dumps(dict(metrics=metrics, trace=trace), indent=2)+"\n", encoding="utf-8")


if __name__ == "__main__":
    main()
