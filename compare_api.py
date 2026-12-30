"""Opt-in, billable comparison of three OpenAI configurations on the same CLI inputs."""
import argparse
from collections import Counter
from contextlib import closing
import json
from pathlib import Path
import platform
import sqlite3
import subprocess
import sys
import tempfile
import time

from replay_model import EXPECTED, variations, boundaries, stress

ROOT = Path(__file__).resolve().parent


def measure(work, folder, expected, mode):
    db = work/"review.db"
    start = time.perf_counter()
    result = subprocess.run([sys.executable, "-B", str(ROOT/"main.py"), "--engine", "api",
                             "--api-mode", mode, "--stats", "--folder", str(folder),
                             "--database", str(db), "--report", str(work/"review.html")],
                            cwd=ROOT, capture_output=True, timeout=300, encoding="utf-8")
    elapsed = round(time.perf_counter()-start, 3)
    if result.returncode:
        raise SystemExit(f"{mode} stopped. {result.stderr[-300:]}")
    stats = json.loads(result.stderr.splitlines()[-1])
    rows = [json.loads(line) for line in result.stdout.splitlines()]
    assert len(rows) == len(expected) and {r["id"] for r in rows} == set(expected)
    assert stats["device"] == "api" and sum(stats["models"].values()) == stats["generations"] > 0
    counts = Counter()
    misses = {}
    for row in rows:
        a = row["approval"]
        assert a["engine"] == stats["engine"]
        events = a["handoffs"]
        vote = next(e["facts"]["disposition"] for e in events if e["tool"] == "assess")
        tool = next(e["tool"] for e in events if e["agent"] == "Analyst")
        compare = len(row["sources"]) > 1 or any(i["code"] == "revised_invoice" for i in row["issues"])
        policy = any(i["level"] == "review" for i in row["issues"])
        target = expected[row["id"]]
        metrics = {
            "source": events[0]["tool"] == ("compare_sources" if compare else "inspect_fields"),
            "validation": tool == ("recalculate" if row["variance"] else "review_policy" if policy else "check_inventory"),
            "first_vote": vote == target,
            "after_review": a["recommendation"] == target,
            "final": a["outcome"] == target,
        }
        counts.update(metrics)
        if not all(metrics.values()):
            misses[row["id"]] = [k for k, v in metrics.items() if not v]
    with closing(sqlite3.connect(db)) as conn:
        payments = dict(conn.execute("SELECT p.invoice, d.cents FROM mock_payments p "
                                     "JOIN decisions d ON d.ref = p.decision"))
        assert len(payments) == conn.execute("SELECT COUNT(*) FROM mock_payments").fetchone()[0]
        assert payments == {r["id"]: r["stated"] for r in rows if r["payment"]}
        assert all(expected[i] == "approved" for i in payments)
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()
        assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    return dict(mode=mode, elapsed_seconds=elapsed, matched=dict(counts), mismatches=misses,
                receipts=len(payments), receipt_cents=sum(payments.values()), **stats)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True, help="Allow billable API use.")
    parser.add_argument("--rounds", type=int, default=1, choices=(1, 2, 3))
    parser.add_argument("--controls", action="store_true", help="Also run 75 exception and limit cases once per mode.")
    args = parser.parse_args()
    out = ROOT/"artifacts"/"api-comparison.json"
    out.parent.mkdir(exist_ok=True)
    results = dict(system=platform.system(), python=platform.python_version(),
                   methodology="Sequential fresh process per batch, rotating order. Time includes startup, SQLite and HTML. "
                               "Identical choices can reuse a result within each run. Responses reasoning effort is none.",
                   samples=[], controls=[])
    modes = ["decisions", "nano", "luna"]
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        def compare(label, source, expected):
            for mode in modes:
                with tempfile.TemporaryDirectory(dir=root) as tmp_run:
                    data = measure(Path(tmp_run), source, expected, mode)
                results[label].append(data)
                out.write_text(json.dumps(results, indent=2)+"\n", encoding="utf-8")
                print(label, mode, data["elapsed_seconds"], data["matched"], data["receipts"], flush=True)
        for _ in range(args.rounds):
            compare("samples", ROOT/"data"/"invoices", EXPECTED)
            modes = modes[1:] + modes[:1]
        if args.controls:
            source = root/"extra"
            source.mkdir()
            expected = {}
            for generate in (variations, boundaries, stress):
                folder = root/generate.__name__
                expected.update(generate(folder))
                for path in folder.iterdir():
                    (source/path.name).write_bytes(path.read_bytes())
            assert len(expected) == 75 and len(list(source.iterdir())) == 75
            compare("controls", source, expected)
    if any(row["mismatches"] for group in ("samples", "controls") for row in results[group]):
        raise SystemExit("Inspect the recorded routing or voting differences in artifacts/api-comparison.json.")


if __name__ == "__main__":
    main()
