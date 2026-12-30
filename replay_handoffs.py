"""Drive the invoice workflow across edits, vetoes, reruns and supplier aliases."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile

from main import audit, ROOT
from replay_guards import ScriptedReview


def check(root):
    results = {}
    bill = dict(invoice_number="INV-5400", vendor="Northwind LLC", date="2026-01-10", due_date="2026-02-10",
                currency="USD", total=500, line_items=[dict(item="WidgetA", quantity=1, unit_price=500)])
    def prepare(name):
        folder = root / name
        folder.mkdir()
        return folder, root / (name + ".sqlite")

    def write(folder, record, filename="invoice.json", encoding="utf-8"):
        (folder / filename).write_text(json.dumps(record, ensure_ascii=False), encoding=encoding)

    def vote(action, callback=None):
        return ScriptedReview(("inspect_fields", "check_inventory", action, "verify_policy", action), callback)

    for operation in ("replace", "add", "rename"):
        folder, db = prepare(operation)
        write(folder, bill)
        def change():
            if operation == "rename":
                (folder / "invoice.json").rename(folder / "changed.json")
            else:
                write(folder, dict(bill, total=900), "new.json" if operation == "add" else "invoice.json")
        try:
            audit(folder, db, backend=vote("approve", change))
        except SystemExit as exc:
            results[operation] = str(exc)
        else:
            results[operation] = "unsafe commit"

    folder, db = prepare("history")
    write(folder, bill)
    veto, = audit(folder, db, backend=vote("hold"))
    released, = audit(folder, db, backend=vote("approve"))
    (folder/"invoice.json").rename(folder/"renamed.json")
    replay, = audit(folder, db)
    write(folder, dict(bill, total=550, line_items=[dict(item="WidgetA", quantity=1, unit_price=550)]), "renamed.json")
    changed, = audit(folder, db)
    results["history"] = [c["approval"]["outcome"] for c in (veto, released, replay, changed)]
    results["reused_receipt"] = bool(released["payment"] and released["payment"] == replay["payment"])
    results["changed_vote"] = changed["approval"]["recommendation"]
    results["changed_issues"] = [i["code"] for i in changed["issues"]]
    with closing(sqlite3.connect(db)) as conn:
        results["receipts"] = conn.execute("SELECT count(*) FROM mock_payments").fetchone()[0]
    for name, vendor, alias, other in (
        ("unicode", "株式会社アーク", "株式会社アーク", "INV-5400-2"),
        ("generic", "Global Services Inc.", "Global Services LLC", "INV-5400"),
    ):
        folder, db = prepare(name)
        write(folder, dict(bill, vendor=vendor))
        write(folder, dict(bill, vendor=alias, invoice_number=other), "other.json")
        results[name] = sum(bool(c["payment"]) for c in audit(folder, db))
    for name, amount in (("decimal", "$50,00"), ("limit", "$12.500,00")):
        folder, db = prepare(name)
        write(folder, dict(bill, total=amount, line_items=[dict(item="WidgetA", quantity=1, unit_price=amount)]))
        case, = audit(folder, db)
        results[name] = [case["docs"][0]["total"], case["approval"]["outcome"]]
    for encoding in ("utf-16", "cp1252"):
        folder, db = prepare(encoding)
        text = ("Invoice Number: INV-8100\nVendor: Müller GmbH\nDate: 2026-01-10\nDue Date: 2026-02-10\n"
                "Items:\nWidgetA qty: 1 unit price: €500.00\nTotal Amount: €500.00\n")
        source = folder / "Invoice.txt"
        source.write_bytes(text.encode(encoding))
        focus = "INVOICE.TXT" if (folder / "INVOICE.TXT").is_file() else source.name
        ledger = folder / "ledger.sqlite"
        with closing(sqlite3.connect(ledger)) as wal:
            assert wal.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
            case, = audit(folder, ledger, focus=focus)
        assert case["vendor"] == "Müller GmbH"
        results[encoding] = [case["docs"][0]["currency"], case["approval"]["outcome"], bool(case["payment"])]
    return results


if __name__ == "__main__":
    out = ROOT / "artifacts"
    out.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out) as tmp:
        evidence = check(Path(tmp))
    print(evidence)
    (out/"handoffs.json").write_text(json.dumps(evidence, indent=2)+"\n", encoding="utf-8")
    for key in ("replace", "add", "rename"):
        assert "changed during review" in evidence[key]
    assert evidence["history"] == ["held","approved","approved","held"]
    assert evidence["reused_receipt"] and evidence["receipts"] == 1
    assert evidence["changed_vote"] == "held" and evidence["changed_issues"]
    assert evidence["unicode"] == evidence["generic"] == 0
    assert evidence["utf-16"] == evidence["cp1252"] == ["EUR", "held", False]
    assert evidence["decimal"][0] == 5000
    assert evidence["limit"] == [1250000, "held"]
