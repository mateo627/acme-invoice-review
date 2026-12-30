"""Replay the CLI against complete, partial, edited and invalid inventories."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile

from main import SAMPLES, audit
from replay_workflow import ARTIFACTS, EXPECTED, ROOT, run

SEED = {"WidgetA": 15, "WidgetB": 10, "GadgetX": 5, "FakeItem": 0}


def inventory(path):
    with closing(sqlite3.connect(path)) as db:
        return db.execute("SELECT rowid, item, stock FROM inventory ORDER BY rowid").fetchall()


def subsets(work):
    """Every subset, including an empty table, must be authoritative on both runs."""
    for mask in range(16):
        rows = [(100+i, key, qty) for i, (key, qty) in enumerate(SEED.items()) if mask & (1 << i)]
        supplied = {key: qty for _, key, qty in rows}
        path = work/f"subset-{mask}.db"
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE Inventory (id INTEGER PRIMARY KEY, item TEXT UNIQUE, stock INTEGER)")
            db.executemany("INSERT INTO Inventory VALUES (?,?,?)", rows)
        expected = set(EXPECTED) if {"WidgetA", "WidgetB"} <= supplied.keys() else set()
        if "GadgetX" not in supplied:
            expected.difference_update({"INV-1010", "INV-1015"})
        first = run(work, db=path)
        assert len(first) == 16 and inventory(path) == rows
        assert first == run(work, db=path) and inventory(path) == rows
        assert {r["id"] for r in first if r["payment"]} == expected
        with closing(sqlite3.connect(path)) as db:
            payments = dict(db.execute("SELECT invoice,receipt FROM mock_payments"))
            assert payments == {r["id"]: r["payment"]["reference"] for r in first if r["payment"]}
        for case in first:
            unknown = [i["message"] for i in case["issues"] if i["code"] == "unknown_item"]
            for item in case["stock"]:
                sku = item["sku"]
                assert item["available"] == supplied.get(sku)
                assert any(f"'{sku}'" in msg for msg in unknown) == (sku not in supplied)
            if case["id"] in EXPECTED and case["id"] not in expected:
                assert case["approval"]["outcome"] == "rejected"


def lifecycle(work):
    path = work/"lifecycle.db"
    source = SAMPLES/"invoice_1001.txt"
    first, = run(work, db=path, invoice=source)
    baseline = inventory(path)
    assert dict((key, qty) for _, key, qty in baseline) == SEED
    assert [first] == run(work, db=path, invoice=source) and inventory(path) == baseline
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE inventory SET stock=0 WHERE item='WidgetA'")
        db.execute("DELETE FROM inventory WHERE item='WidgetB'")
    edited = inventory(path)
    rejected, = run(work, db=path, invoice=source)
    assert not rejected["payment"] and rejected["prior_payments"] == [first["payment"]]
    assert {"unknown_item", "out_of_stock"} <= {i["code"] for i in rejected["issues"]}
    assert inventory(path) == edited

    # Also check the inference path, which plans against a private SQLite copy.
    class OfflineReviewer:
        label = "Inventory replay"

        def choose(self, role, task, evidence, choices, *, simulation):
            return simulation

    reviewed, = audit(SAMPLES, path, focus=source.name, backend=OfflineReviewer())
    assert reviewed["approval"]["outcome"] == "rejected" and inventory(path) == edited


def invalid_inputs(work):
    # Missing schema, broken views and bad item/stock data must never trigger seeding.
    fixtures = [
        "CREATE TABLE products (item TEXT, stock INTEGER)",
        "CREATE TABLE inventory (sku TEXT, qty INTEGER)",
        "CREATE VIEW inventory AS SELECT * FROM absent",
        "CREATE TABLE inventory AS SELECT 'A' item, '15' stock",
        "CREATE TABLE inventory AS SELECT 'A' item, 1 stock UNION ALL SELECT 'A', 0",
    ]
    for item, stock in [(v,"5") for v in ("NULL","''","'  '","char(0)","X'01'")] + [
        ("'A'", v) for v in ("NULL","'bad'","1.5","X'02'")
    ]:
        fixtures.append(f"CREATE TABLE inventory AS SELECT {item} item, {stock} stock")
    fixtures.append(None)  # Non-SQLite file supplied as the stock database.
    for i, sql in enumerate(fixtures):
        path, report = work/f"bad-{i}.db", work/f"bad-{i}.html"
        if sql is None:
            path.write_bytes(b"not SQLite" * 48)
        else:
            with closing(sqlite3.connect(path)) as db, db:
                db.execute(sql)
        before = path.read_bytes()
        result = subprocess.run([sys.executable, "-B", str(ROOT/"main.py"), "--offline",
                                 "--database", str(path), "--report", str(report)],
                                capture_output=True, encoding="utf-8", timeout=45)
        assert result.returncode and result.stderr and "Traceback" not in result.stderr, sql
        assert path.read_bytes() == before and not report.exists() and not result.stdout
    return len(fixtures)


if __name__ == "__main__":
    ARTIFACTS.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=ARTIFACTS) as temp:
        work = Path(temp)
        subsets(work)
        lifecycle(work)
        result = {"subsets": 16, "invoice_reviews": 512, "stock_edits_preserved": True,
                  "invalid_inputs_stopped": invalid_inputs(work)}
        text = json.dumps(result, indent=2)
        (ARTIFACTS/"inventory.json").write_text(text+"\n", encoding="utf-8")
        print(text)
