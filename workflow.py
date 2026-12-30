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


def _advisory_only(review, case, paid=False):
    """A clean rerun can supersede a model-only objection to identical evidence."""
    try:
        prior = json.loads(review)
        if paid and prior.get("model_veto") is True:
            return True  # This advisory was superseded by a receipt for the same bill.
        current = sorted([d["file"], _digest(d["raw"])] for d in case["docs"])
        return (prior.get("model_veto") is True and prior.get("documents") == current
                and prior.get("stock") == case["stock"] and prior.get("issues") == case["issues"])
    except (ValueError, TypeError, AttributeError):
        return False


def _check_claim(db, case):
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
    return errors, holds


def _critique(db, case, key, bill):
    # Recheck every disputed claim under the write lock. Never let filename
    # order decide which supplier amount gets the independent ledger check.
    if case.get("disputed"):
        errors, holds = [], []
        docs = {d["file"]: d for d in case["docs"]}
        for claim in case["disputed"]:
            name = claim["file"]
            faults, flags = _check_claim(db, {**claim, "docs": [docs[name]]})
            errors.extend(f"{name}: {msg}" for msg in faults)
            holds.extend(f"{name}: {msg}" for msg in flags)
    else:
        errors, holds = _check_claim(db, case)
    problem = _historical_issue(db, case, key, bill)
    if problem and problem["message"] not in holds:
        holds.append(problem["message"])
    return errors, holds


def _historical_issue(db, case, key, bill):
    history = db.execute(
        "SELECT bill, outcome, review FROM decisions WHERE vendor_key=? AND invoice=?", key
    ).fetchall()
    if not history:
        return None
    if any(old != bill for old, _, _ in history):
        return dict(code="ledger_version", level="review",
                    message="The ledger already contains a different version. Reconcile it before proceeding.")
    if case["status"] == "clear":
        receipt = _receipt(db, key)
        paid = bool(receipt and receipt["bill"] == bill)
        if any(state != "approved" and not (state == "held" and _advisory_only(review, case, paid))
               for _, state, review in history):
            return dict(code="ledger_exception", level="review",
                        message="An earlier exception remains open for this vendor and invoice number.")
    return None


def vp_review(db, case, key, bill, plan):
    if plan.identity != case_key(case):
        raise ValueError("Mismatched review plan. No settlement attempted.")
    session = plan.session
    errors, holds = _critique(db, case, key, bill)
    session.record("Critic", "verify_ledger", "Rechecked amounts, inventory and prior decisions.",
                   mismatches=errors, exceptions=holds)
    return resolve(session, case, plan.proposal.disposition, plan.recommendation, errors, holds)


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


def _identities(db, cases):
    known = {}
    for vendor, invoice in db.execute("SELECT DISTINCT vendor_key,invoice FROM decisions ORDER BY 1,2"):
        identity = vendor_key(vendor), base_invoice_id(invoice)
        known.setdefault(identity, []).append((vendor, invoice))
    for case in cases:
        identity = vendor_key(case["vendor"]), case["id"].upper()
        aliases = known.get(identity, [identity])
        key = aliases[0] if len(aliases) == 1 else identity
        if case.get("disputed"):
            files = {claim["file"] for claim in case["disputed"]}
            bill = _digest({"disputed": sorted(_bill(d) for d in case["docs"] if d["file"] in files)})
        else:
            bill = _bill(case["docs"][0])
        yield case, identity, key, aliases, bill


def prepare_history(db, cases):
    """Give the agents ledger exceptions on the same snapshot as the stock checks."""
    setup(db)
    for case, identity, key, aliases, bill in _identities(db, cases):
        if len(aliases) > 1 or key[1] != identity[1]:
            issue = dict(code="historical_alias", level="review",
                         message="Reconcile earlier ledger identifiers for this invoice.")
        else:
            issue = _historical_issue(db, case, key, bill)
        if issue:
            case["issues"].append(issue)
            if case["status"] == "clear":
                case["status"] = "review"


def process(db: sqlite3.Connection, cases, plans):
    if not db.in_transaction:
        raise RuntimeError("Payment workflow requires a transaction.")
    for case, identity, key, aliases, bill in _identities(db, cases):
        doc = case["docs"][0]
        review = vp_review(db, case, key, bill, plans[case_key(case)])
        evidence = {"documents": sorted((d["file"], _digest(d["raw"])) for d in case["docs"]),
                    "stock": case["stock"], "issues": case["issues"]}
        cents, currency = doc["total"], doc["currency"]
        if case.get("disputed"):
            # Preserve the existing NOT NULL schema. Zero payable cents and a
            # non-currency marker cannot authorize a transfer. Keep all claims.
            if review["outcome"] != "rejected":
                raise RuntimeError("Conflicting copies require rejection.")
            cents, currency = 0, "DISPUTED"
            evidence["disputed"] = case["disputed"]
        # The decision fingerprint retains the supplier spelling used by that source.
        ref = _digest([(case["vendor"].casefold(), case["id"].upper()), bill, review, evidence])
        db.execute("""
            INSERT INTO decisions(ref,vendor_key,invoice,bill,vendor,cents,currency,outcome,review)
            VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(ref) DO NOTHING
            """, (ref, *key, bill, case["vendor"], cents, currency,
                  review["outcome"], json.dumps({**review, **evidence}, sort_keys=True)))
        review["reference"] = ref
        review["recorded"] = db.execute("SELECT recorded FROM decisions WHERE ref=?", (ref,)).fetchone()[0]
        receipts = [r for alias in aliases if (r := _receipt(db, alias))]
        prior = receipts[0] if receipts else None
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
            if prior["decision"] != ref:
                review["prior_receipt"] = prior["reference"]
        elif prior:
            case["prior_payments"] = receipts
            review["prior_receipt"] = prior["reference"]
            if len(receipts) > 1:
                review["prior_receipts"] = [r["reference"] for r in receipts]
