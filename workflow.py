"""Offline VP review. The only payment tool is an insert into a local demo ledger."""
from __future__ import annotations

from collections import Counter
from hashlib import sha256
import json
import sqlite3

from agents import case_key, resolve
from reader import base_invoice_id
from reconcile import HIGH_VALUE_THRESHOLD_CENTS, vendor_key


def _digest(value):
    data = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return sha256(data.encode("utf-8")).hexdigest()


def _bill(doc):
    """A file name or repeated representation must never create another payable."""
    return _digest({
        "revision": doc["revision"], "date": doc["date"], "due": doc["due"],
        "currency": doc["currency"], "total": doc["total"], "tax": doc["tax"],
        "shipping": doc["shipping"],
        "lines": sorted((l["sku"], l["qty"], l["unit"]) for l in doc["lines"]),
    })


def setup(db):
    # Individual statements preserve the caller's transaction.
    db.execute("""
        CREATE TABLE IF NOT EXISTS decisions (
            ref TEXT PRIMARY KEY,
            vendor_key TEXT NOT NULL,
            invoice TEXT NOT NULL,
            bill TEXT NOT NULL,
            vendor TEXT NOT NULL,
            cents INTEGER NOT NULL,
            currency TEXT NOT NULL,
            outcome TEXT NOT NULL CHECK(outcome IN ('approved','held','rejected')),
            review TEXT NOT NULL,
            recorded TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
        )""")
    db.execute("CREATE INDEX IF NOT EXISTS by_invoice ON decisions(vendor_key,invoice)")
    db.execute("""
        CREATE TABLE IF NOT EXISTS mock_payments (
            vendor_key TEXT NOT NULL,
            invoice TEXT NOT NULL,
            decision TEXT UNIQUE NOT NULL REFERENCES decisions(ref),
            receipt TEXT UNIQUE NOT NULL,
            recorded TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
            PRIMARY KEY(vendor_key, invoice)
        )""")


def _advisory_only(review, case):
    """A clean rerun can supersede a model-only objection to identical evidence."""
    try:
        prior = json.loads(review)
        current = sorted([d["file"], _digest(d["raw"])] for d in case["docs"])
        return (prior.get("model_veto") is True and prior.get("documents") == current
                and prior.get("stock") == case["stock"] and prior.get("issues") == case["issues"])
    except (ValueError, TypeError, AttributeError):
        return False


def _critique(db, case, key, bill):
    """Recheck source arithmetic and quantities independently of the proposed decision."""
    doc = case["docs"][0]
    errors, holds = [], []
    demand = Counter()
    cents = doc["tax"] + doc["shipping"]
    for field in ("tax", "shipping"):
        if doc[field] < 0:
            errors.append(f"{field.title()} cannot be negative.")
    for position, line in enumerate(doc["lines"], 1):
        if line["qty"] <= 0 or line["unit"] < 0:
            errors.append(f"Line {position} requires a positive quantity and a nonnegative price.")
        demand[line["sku"]] += line["qty"]
        extension = line["qty"] * line["unit"]
        if line.get("stated", extension) != extension:
            errors.append(f"Line {position} does not match its quantity and price.")
        cents += extension
    if doc["subtotal"] is not None and doc["subtotal"] != cents - doc["tax"] - doc["shipping"]:
        errors.append("The stated subtotal does not match the line items.")
    if cents <= 0 or cents != doc["total"] or cents != case["computed"]:
        errors.append("The line items and charges do not support a positive payment at the billed amount.")
    for item, units in demand.items():
        row = db.execute("SELECT stock FROM inventory WHERE item=?", (item,)).fetchone()
        if row is None:
            errors.append(f"{item} is absent from inventory.")
        elif units <= 0 or units > row[0]:
            errors.append(f"{item} has {units} requested against {row[0]} available.")
    if doc["revision"] and not any(i["code"] == "revised_invoice" for i in case["issues"]):
        holds.append("This is a revision. Confirm the original and the amendment before releasing it.")
    if doc["currency"] != "USD":
        holds.append("Only USD can enter the mock ledger. Verify the currency and conversion first.")
    elif max(cents, doc["total"]) > HIGH_VALUE_THRESHOLD_CENTS:
        holds.append("The total exceeds $10,000. Obtain an independent sign-off.")
    for issue in case["issues"]:
        if issue["level"] == "review" and issue["code"] not in ("non_usd_currency", "high_value"):
            holds.append(issue["message"])
    # Check other active copies too. A PDF can omit the subtotal stated in its JSON twin.
    for other in case["docs"][1:]:
        if other["revision"] != doc["revision"]:
            continue
        subtotal = sum(l["unit"] * l["qty"] for l in other["lines"])
        if other["subtotal"] is not None and other["subtotal"] != subtotal:
            errors.append(f"{other['file']} has a subtotal that conflicts with its own lines.")
        if subtotal + other["tax"] + other["shipping"] != other["total"]:
            errors.append(f"{other['file']} does not reconcile independently.")
        if any(l.get("stated", l["qty"] * l["unit"]) != l["qty"] * l["unit"] for l in other["lines"]):
            errors.append(f"{other['file']} has an inconsistent line amount.")
    # A newly arrived version or removal of conflicting evidence cannot erase prior history.
    history = db.execute(
        "SELECT bill, outcome, review FROM decisions WHERE vendor_key=? AND invoice=?", key
    ).fetchall()
    if any(old != bill for old, _, _ in history):
        holds.append("The ledger already contains a different version. Reconcile it before proceeding.")
    if not errors and not holds and case["status"] == "clear" and any(
        state != "approved" and not (state == "held" and _advisory_only(review, case))
        for _, state, review in history
    ):
        holds.append("An earlier exception remains open for this vendor and invoice number.")
    return errors, holds


def vp_review(db, case, key, bill, plan):
    session, proposal, recommendation = plan
    errors, holds = _critique(db, case, key, bill)
    session.record("Critic", "verify_ledger", "Rechecked amounts, inventory and prior decisions.",
                   mismatches=errors, exceptions=holds)
    return resolve(session, case, proposal, recommendation, errors, holds)


def mock_payment(db, decision):
    """Accept only a recorded VP decision. Never accept a caller-supplied amount."""
    written = db.execute("""
        INSERT INTO mock_payments(vendor_key,invoice,decision,receipt)
        SELECT vendor_key,invoice,ref,'SIM-' || upper(substr(ref,1,16))
        FROM decisions
        WHERE ref=? AND outcome='approved' AND currency='USD'
          AND cents BETWEEN 1 AND ? AND length(vendor_key)>0 AND length(invoice)>0
        """, (decision, HIGH_VALUE_THRESHOLD_CENTS))
    if written.rowcount != 1:
        raise RuntimeError("Payment refused. A matching approved USD decision is required.")


def _receipt(db, key):
    row = db.execute("""
        SELECT p.receipt,p.recorded,d.invoice,d.vendor,d.cents,d.currency,d.ref,d.bill
        FROM mock_payments p JOIN decisions d ON d.ref=p.decision
        WHERE p.vendor_key=? AND p.invoice=?
        """, key).fetchone()
    if row is None:
        return None
    return dict(zip(("reference","recorded","invoice","vendor","cents","currency","decision","bill"), row),
                simulated=True)


def process(db: sqlite3.Connection, cases, plans):
    """Called with a write lock spanning validation, decisions and receipts."""
    if not db.in_transaction:
        raise RuntimeError("Workflow requires a transaction.")
    setup(db)
    # Keep earlier ledger keys and receipt references intact. The write lock
    # also covers this lookup, so two spellings cannot race to create a key.
    known = {}
    for vendor, invoice in db.execute("SELECT DISTINCT vendor_key,invoice FROM decisions"):
        identity = vendor_key(vendor), base_invoice_id(invoice)
        known.setdefault(identity, []).append((vendor, invoice))
    for case in cases:
        doc = case["docs"][0]
        identity = vendor_key(case["vendor"]), case["id"].upper()
        aliases = known.setdefault(identity, [identity])
        key = aliases[0] if len(aliases) == 1 else identity
        if len(aliases) > 1 or key[1] != identity[1]:
            case["issues"].append({"code": "historical_alias", "level": "review",
                                   "message": "Reconcile earlier ledger identifiers for this invoice."})
            if case["status"] == "clear":
                case["status"] = "review"
        bill = _bill(doc)
        review = vp_review(db, case, key, bill, plans[case_key(case)])
        evidence = {"documents": sorted((d["file"], _digest(d["raw"])) for d in case["docs"]),
                    "stock": case["stock"], "issues": case["issues"]}
        # The decision fingerprint retains the supplier spelling used by that source.
        ref = _digest([(case["vendor"].casefold(), case["id"].upper()), bill, review, evidence])
        db.execute("""
            INSERT INTO decisions(ref,vendor_key,invoice,bill,vendor,cents,currency,outcome,review)
            VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(ref) DO NOTHING
            """, (ref, *key, bill, case["vendor"], doc["total"], doc["currency"],
                  review["outcome"], json.dumps({**review, **evidence}, sort_keys=True)))
        review["reference"] = ref
        review["recorded"] = db.execute("SELECT recorded FROM decisions WHERE ref=?", (ref,)).fetchone()[0]
        prior = _receipt(db, key)
        case["status"] = {"approved": "clear", "held": "review", "rejected": "blocked"}[review["outcome"]]
        case["approval"] = review
        case["payment"] = None
        if review["outcome"] == "approved":
            if prior is None:
                mock_payment(db, ref)
                prior = _receipt(db, key)
            if not prior or prior["bill"] != bill:
                raise RuntimeError("The stored receipt does not match the approved invoice.")
            case["payment"] = prior
        elif prior:
            review["prior_receipt"] = prior["reference"]
