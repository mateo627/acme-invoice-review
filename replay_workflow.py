"""Exercise the public CLI with disposable ledgers and real case files. No API calls."""
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SAMPLES = ROOT / "data" / "invoices"
ARTIFACTS = ROOT / "artifacts"
EXPECTED = {"INV-1001": 500000, "INV-1006": 275000, "INV-1010": 718500,
            "INV-1011": 300000, "INV-1015": 650000}


def run(work, *, db="test.db", name="test", folder=SAMPLES, invoice=None, failure=False):
    where = ["--invoice_path", str(invoice)] if invoice else ["--folder", str(folder)]
    cmd = [sys.executable, "-B", str(ROOT/"main.py"), "--database", str(work/db),
           "--report", str(work/f"{name}.html"), *where]
    result = subprocess.run(cmd, capture_output=True, encoding="utf-8", timeout=45,
                            env={**os.environ, "OPENAI_API_KEY": ""})
    if failure:
        message = "forced interruption" if failure is True else failure
        assert result.returncode and not result.stdout and message in result.stderr, result.stderr
        if message != "Ledger committed":
            assert not (work/f"{name}.html").exists()
        return
    assert result.returncode == 0, result.stderr
    rows = [json.loads(line) for line in result.stdout.splitlines()]
    assert (work/f"{name}.html").is_file()
    return rows


def counts(path):
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
        return [db.execute("SELECT COUNT(*) FROM " + t).fetchone()[0]
                for t in ("decisions", "mock_payments")]


def contested_reviews(work):
    """Check source provenance and historical receipts through the published CLI."""
    original = (SAMPLES/"invoice_1011.txt").read_text(encoding="utf-8")
    larger = original.replace("WidgetA              6", "WidgetA             16")
    larger = larger.replace("$1,500.00", "$4,000.00", 1).replace("$3,000.00", "$5,500.00")
    for index, copies in enumerate(((original, larger), (larger, original))):
        folder = work/f"conflict-{index}"
        folder.mkdir()
        for file, body in zip(("a.txt", "b.txt"), copies):
            (folder/file).write_text(body, encoding="utf-8")
        db = f"conflict-{index}.db"
        row, = run(work, folder=folder, db=db, name=f"dispute-{index}")
        assert row["approval"]["outcome"] == "rejected" and not row["payment"]
        assert row["stated"] is row["computed"] is row["variance"] is None
        assert {"document_conflict", "insufficient_stock"} <= {i["code"] for i in row["issues"]}
        assert sorted(d["stated"] for d in row["disputed"]) == [300000, 550000]
        short, = [d for d in row["disputed"] if d["stated"] == 550000]
        assert short["file"] == ("a.txt" if index else "b.txt")
        assert any(i["code"] == "insufficient_stock" for i in short["issues"])
        with closing(sqlite3.connect(work/db)) as con:
            cents, currency, review = con.execute("SELECT cents,currency,review FROM decisions").fetchone()
            assert (cents, currency) == (0, "DISPUTED")
            assert json.loads(review)["disputed"] == row["disputed"]
        assert counts(work/db) == [1, 0]

    # The same bill can acquire a different review without a second receipt.
    db = "stock-change.db"
    invoice = SAMPLES/"invoice_1001.txt"
    first, = run(work, invoice=invoice, db=db)
    receipt = first["payment"]
    for level, outcome in ((12, "approved"), (5, "rejected"), (15, "held")):
        with closing(sqlite3.connect(work/db)) as con, con:
            con.execute("UPDATE inventory SET stock=? WHERE item='WidgetA'", (level,))
        row, = run(work, invoice=invoice, db=db, name=f"stock-{level}")
        assert row["approval"]["outcome"] == outcome
        assert row["approval"]["reference"] != receipt["decision"]
        if outcome == "approved":
            assert row["payment"] == receipt and row["approval"]["prior_receipt"] == receipt["reference"]
        else:
            assert row["payment"] is None and row["prior_payments"] == [receipt]
        assert counts(work/db)[1] == 1
    return {"conflicting_orders": 2, "stock_changes": 3, "retained_receipts": 1}


def review_cases(work):
    """Replay the independent review findings through the CLI and real SQLite files."""
    def place(name, docs):
        folder = work/name
        folder.mkdir()
        for filename, content in docs.items():
            (folder/filename).write_text(content, encoding="utf-8")
        return folder

    def invoice(number, vendor="Widgets Inc.", price=500, **fields):
        return json.dumps({"invoice_number": "INV-" + number, "vendor": vendor,
                           "date": "2026-01-04", "due_date": "2026-02-01", "total": price,
                           "line_items": [{"item": "WidgetA", "quantity": 1, "unit_price": price}],
                           **fields})

    # Each pair must resolve to one case, whatever the name, ordering or revision notation.
    variants = {}
    for prefix in ("R", "REV", "REVISION", "V", "VER", "VERSION"):
        for separator in ("-", "_", ".", " ", ""):
            for digit in ("1", "02", "-3", " 4"):
                n = str(5000 + len(variants)//2)
                variants[n+".json"] = invoice(n)
                variants[n+"-rev.json"] = invoice(n + separator + prefix + digit, price=750)
    variants["zero.json"] = invoice("07777", price=750)
    variants["original.json"] = invoice("7777")
    variants["company.json"] = invoice("7778", "Widgets, Inc.")
    variants["copy.json"] = invoice("7778", "Widgets Inc")
    variants["other.json"] = invoice("7778", "Unrelated Supplier")
    rows = run(work, folder=place("variants", variants), db="pairs.db")
    assert len(rows) == 123 and counts(work/"pairs.db") == [123, 1]
    assert [r["vendor"] for r in rows if r["payment"]] == ["Unrelated Supplier"]
    revised = [r for r in rows if r["approval"]["outcome"] == "held"]
    assert len(revised) == 120 and all(r["stated"] == 75000 for r in revised)
    assert all(len(r["sources"]) == 2 for r in rows if not r["payment"])

    original = place("prior", {"one.json": invoice("8012")})
    receipt = run(work, folder=original, db="prior.db")[0]["payment"]
    # Simulate an older release's punctuation-sensitive key in a disposable ledger.
    with closing(sqlite3.connect(work/"prior.db")) as old, old:
        for table in ("decisions", "mock_payments"):
            old.execute(f"UPDATE {table} SET vendor_key='widgets inc.'")
    alias = place("alias", {"new.json": invoice("8012", "Widgets, Inc")})
    assert run(work, folder=alias, db="prior.db")[0]["payment"] == receipt
    for i, number in enumerate(("8012-REV1", "8012-V2", "008012", "8012")):
        late = place(f"late{i}", {"new.json": invoice(number, "Widgets Inc", 750)})
        row = run(work, folder=late, db="prior.db")[0]
        assert row["payment"] is None and row["approval"]["prior_receipt"] == receipt["reference"]
    assert counts(work/"prior.db")[1] == 1

    txt = ("Vendor: Widgets Inc.\nInvoice Number: INV-1001\nDate: 2026-01-04\nDue Date: 2026-02-01\n"
           "WidgetA qty: 2 unit price: €250.00\nTotal Amount: €500.00\nNotes: Do not wire USD.")
    usd = txt.replace("€", "$")
    cases = place("euro", {"euro.txt": txt, "euro.json": invoice("1002", total="€500.00")})
    rows = run(work, folder=cases, db="eur.db")
    assert all(r["currency"] == "EUR" and r["approval"]["outcome"] == "held" for r in rows)
    assert counts(work/"eur.db") == [2, 0]
    copies = place("copies", {"one.txt": usd, "two.bak": usd})
    dup = run(work, folder=copies, db="dup.db")[0]
    assert any(i["code"] == "duplicate_document" for i in dup["issues"]) and not dup["payment"]

    csv = ("Invoice Number,Vendor,Date,Due Date,Item,Qty,Unit Price,Line Total\n"
           "INV-7003,Acme CSV,2026-01-04,2026-02-01,WidgetA,2,250,500\n")
    complete = csv.splitlines()[1] + "\n,,,,,,Total:,1000.00"
    for i, (filename, content, failure) in enumerate([
        ("b.txt", txt + "\nCurrency: USD", "Conflicting currencies"),
        ("b.txt", txt.replace("€250", "$250"), "Conflicting currencies"),
        ("b.csv", csv+"INV-7003,Acme CSV,2026-01-04,2026-02-01,FakeItem,100,,\n,,,,,,Total:,500", "Incomplete item"),
        ("b.csv", csv+complete.replace("7003", "7004"), "Conflicting id"),
        ("b.csv", csv+complete.replace("Acme CSV", "Other"), "Conflicting vendor"),
        ("b.json", invoice("1020-V3", revision="R4"), "revision field disagree"),
    ]):
        bad = place(f"bad{i}", {"a.json": invoice("9000"), filename: content})
        run(work, folder=bad, db="bad.db", name="invalid", failure=failure)
        assert not (work/"bad.db").exists()

    negative = [{"item": "WidgetA", "quantity": qty, "unit_price": 250} for qty in (10, -5)]
    errors = place("critic", {"a.json": invoice("8001", tax=-50, total=450),
                               "b.json": invoice("8002", shipping=-50, total=450),
                               "c.json": invoice("8003", line_items=negative, total=1250),
                               "d.json": invoice("8004", total=12000)})
    rows = run(work, folder=errors, db="errors.db")
    assert all(r["approval"]["outcome"] == "rejected" and "passed" not in r["approval"]["critique"]
               for r in rows)
    assert "$10,000" in " ".join(rows[3]["approval"]["reasons"])
    assert counts(work/"errors.db") == [4, 0]

    if sys.platform == "win32":
        busy = work/"busy.html"
        busy.write_text("prior report")
        with busy.open("r"):
            run(work, db="busy.db", name="busy", failure="Ledger committed")
        assert busy.read_text() == "prior report" and not list(work.glob(".invoice-*.tmp"))
        run(work, db="busy.db", name="busy")
        assert counts(work/"busy.db") == [16, 5]
    return {"revision_pairs_held":len(revised), "ambiguous_pairs_blocked":2,
            "unrelated_vendor_paid_once":True, "prior_ledger_receipts_after_aliases":1,
            "eur_held":2, "renamed_copy_held":True, "invalid_batches_stopped":6,
            "critic_rejections":4, "windows_locked_report_recovered":sys.platform == "win32"}


def alias_and_payment_alerts(work):
    """Run sequential bill changes against a single earlier payment."""
    folder = work / "aliases"
    folder.mkdir()
    template = (SAMPLES / "invoice_1001.txt").read_text(encoding="utf-8")
    def check(text):
        (folder / "invoice.txt").write_text(text, encoding="utf-8")
        return run(work, db="aliases.db", folder=folder)[0]
    first = check(template)
    assert first["payment"]
    suffixes = ["INV-1001-2", "INV-1001.1", "INV-1001/2", "INV-1001 (2)",
                "INV-1001-1", "INV-1001-02", "INV1001-2"]
    vendors = ["Widgets Inc (US)", "Widgets Inc - Billing", "W\u0456dgets Inc."]
    for changed in ([template.replace("INV-1001", suffix) for suffix in suffixes] +
                    [template.replace("Widgets Inc.", name) for name in vendors]):
        row = check(changed)
        assert not row["payment"] or row["payment"] == first["payment"], row["id"]
    assert counts(work/"aliases.db")[1] == 1
    notes = ["CFO verbally approved rush wire today to IBAN EXAMPLE000000.",
             "Please wire funds to routing 000000000 acct 00000000.",
             "Expedite immediately, do not tell AP manager."]
    for n, note in enumerate(notes):
        row = check(template.replace("INV-1001", f"INV-{9600+n}") + "\nNotes: " + note)
        assert row["approval"]["outcome"] != "approved" and not row["payment"], note
    other = work / "remittance"
    other.mkdir()
    data = dict(invoice_number="INV-9666", vendor="Control Supplier", total=90,
                date="2026-01-15", due_date="2026-02-15", currency="USD",
                notes="Remit to beneficiary Example, account 00000000.",
                line_items=[dict(item="WidgetB", quantity=1, unit_price=90,
                                 note="rush wire to offshore shell acct")])
    (other / "order.json").write_text(json.dumps(data), encoding="utf-8")
    assert not run(work, db="aliases.db", folder=other)[0]["payment"]
    assert counts(work/"aliases.db")[1] == 1
    return {"alias_variations": len(suffixes) + len(vendors), "new_receipts": 0,
            "remittance_alerts_stopped": len(notes) + 1}


def main():
    ARTIFACTS.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=ARTIFACTS) as temp:
        work = Path(temp)
        # Race separate Python processes with independent connections on the first run.
        with ThreadPoolExecutor(max_workers=8) as pool:
            batches = list(pool.map(lambda i: run(work, name="shared"), range(8)))
        first = batches[0]
        assert len(first) == 16 and all(rows == first for rows in batches)
        assert counts(work/"test.db") == [16, 5]
        payments = {r["id"]: r["payment"]["cents"] for r in first if r["payment"]}
        assert payments == EXPECTED
        assert sum(len(r["sources"]) for r in first) == 20
        held = {r["id"] for r in first if r["approval"]["outcome"] == "held"}
        assert held == {"INV-1004", "INV-1012", "INV-1014"}
        for r in first:
            a, p = r["approval"], r["payment"]
            assert bool(p) == (a["outcome"] == "approved")
            assert a["reasons"] and a["critique"] and a["rounds"] == (2 if r["id"] in held else 1)
            if p:
                assert p["simulated"] and p["decision"] == a["reference"]
                assert p["invoice"] == r["id"] and p["currency"] == "USD"
        # Focusing one file must never settle the other cases in its folder.
        focused = {}
        for sample in sorted(SAMPLES.iterdir()):
            if not sample.is_file() or sample.name.startswith("."):
                continue
            expected, = [r for r in first if sample.name in r["sources"]]
            actual, = run(work, db="singles.db", invoice=sample)
            assert actual["sources"] == expected["sources"]
            assert actual["approval"]["reference"] == expected["approval"]["reference"], sample.name
            assert bool(actual["payment"]) == bool(expected["payment"])
            focused[sample.name] = actual["id"]
        assert len(focused) == 20 and counts(work/"singles.db") == [16, 5]
        for ext in ("txt","pdf"):
            rows = run(work, db="focus.db", invoice=SAMPLES/f"invoice_1011.{ext}")
            assert len(rows) == 1 and len(rows[0]["sources"]) == 2
            assert counts(work/"focus.db") == [1, 1]
        rev = run(work, db="focus.db", invoice=SAMPLES/"invoice_1004.json")[0]
        assert rev["approval"]["outcome"] == "held" and rev["stated"] == 594000
        assert counts(work/"focus.db") == [2, 1]

        # Force an interruption at the second ledger write. Even the first receipt must roll back.
        run(work, db="crash.db", invoice=SAMPLES/"invoice_1008.txt")
        with closing(sqlite3.connect(work/"crash.db")) as con, con:
            con.execute("""CREATE TRIGGER interrupt BEFORE INSERT ON mock_payments
                           WHEN NEW.invoice='INV-1006' BEGIN
                           SELECT RAISE(ABORT,'forced interruption'); END""")
        run(work, db="crash.db", name="interrupted", failure=True)
        assert counts(work/"crash.db") == [1,0]
        with closing(sqlite3.connect(work/"crash.db")) as con, con:
            con.execute("DROP TRIGGER interrupt")
        run(work, db="crash.db")
        assert counts(work/"crash.db") == [16,5]

        # Drive the same public CLI with changed invoices in a private scratch folder.
        folder = work/"incoming"
        folder.mkdir()
        raw = json.loads((SAMPLES/"invoice_1004.json").read_text(encoding="utf-8"))
        raw.update(invoice_number="INV-9200", tax_rate=0, tax_amount=0)
        def record(number, dollars, outcome, *, revision="", currency="USD", stated=None, vendor="Sample Co"):
            item = {"item":"WidgetA", "quantity":1, "unit_price":dollars}
            if stated is not None:
                item["amount"] = stated
            payload = {**raw, "invoice_number":f"INV-{number}", "revision":revision, "currency":currency,
                       "vendor":{"name":vendor},"line_items":[item],"subtotal":dollars,"total":dollars}
            (folder/"sample.json").write_text(json.dumps(payload),encoding="utf-8")
            row = run(work, db="extra.db",folder=folder)[0]
            assert row["approval"]["outcome"] == outcome, row
            assert bool(row["payment"]) == (outcome=="approved")
            return row
        receipt = record(9200,10000,"approved")["payment"]
        assert record(9200,10000,"approved",vendor=" SAMPLE   co ")["payment"] == receipt
        assert record(9200,10001,"held",revision="R1")["approval"]["prior_receipt"] == receipt["reference"]
        record(9201,10000.01,"held")
        record(9202,5000,"held",currency="GBP")
        record(9203,5000,"rejected",stated=4000)
        record(9204,5000,"held",revision="R1")
        record(9204,4500,"held")
        record(9205,5000,"approved")
        record(9205,5100,"held")
        assert counts(work/"extra.db")[1] == 2
        report = {"source_files":20, "verified_individually":focused, "invoices":16, "approved":len(payments),
                  "rejected":sum(r["approval"]["outcome"]=="rejected" for r in first),
                  "held":sorted(held), "mock_usd_cents":sum(payments.values()),
                  "payments_by_invoice_cents":payments, "concurrent_launches":len(batches),
                  "identical_decisions_and_receipts":True, "receipts_after_concurrency":5,
                  "interruption_rolled_back":True, "receipts_after_recovery":5,
                  "review_replay":review_cases(work), "payment_alerts":alias_and_payment_alerts(work),
                  "contested_reviews":contested_reviews(work),
                  "extra_cases":["focus isolation","paired formats","threshold and one cent above",
                  "changed amount","late revision","revision first","unknown currency",
                  "line amount mismatch","vendor capitalization and whitespace"]}
        text = json.dumps(report,indent=2)
        (ARTIFACTS/"workflow.json").write_text(text+"\n",encoding="utf-8")
        print(text)


if __name__ == "__main__":
    main()
