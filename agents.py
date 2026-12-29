"""Offline agent handoffs. Models can request evidence or stop a payment, never issue one."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from typing import Any

from reconcile import HIGH_VALUE_THRESHOLD_CENTS


@dataclass
class Review:
    backend: Any
    events: list[dict] = field(default_factory=list)

    def record(self, agent, tool, result, **facts):
        self.events.append({"agent": agent, "tool": tool, "result": result, "facts": facts})

    def invoke(self, agent, goal, request, tools, default):
        name = self.backend.choose(agent, goal, request, tuple(tools), simulation=default)
        # The tool receives the current case through its binding. Model output cannot
        # supply an invoice key, amount, SQL, file path or arbitrary function name.
        if name not in tools:
            raise ValueError("Unavailable review tool")
        result, facts = tools[name]()
        self.record(agent, name, result, **facts)
        return facts


def compare_sources(case):
    docs = case["docs"]
    versions = [(d["format"], d["revision"], d["currency"], d["total"]) for d in docs]
    revisions = len({d["revision"] for d in docs})
    summary = f"Compared {len(docs)} documents across {revisions} versions." if len(docs)>1 else "One source document."
    return summary, {"versions": versions, "identity_check": bool(docs[0]["revision"] or revisions > 1)}


def inspect_fields(case):
    doc = case["docs"][0]
    fields = ["vendor", "id", "date", "due", "currency"]
    missing = [k for k in fields if not doc.get(k)]
    changes = sum(len(d["corrections"]) for d in case["docs"])
    return (f"Checked {len(fields)} billing fields. {len(missing)} missing, {changes} text corrections.",
            {"missing": missing, "corrections": changes, "currency": doc["currency"]})


def check_inventory(db, case):
    quantities = Counter()
    for line in case["docs"][0]["lines"]:
        quantities[line["sku"]] += line["qty"]
    gaps = []
    for product, qty in quantities.items():
        row = db.execute("SELECT stock FROM inventory WHERE item=?", (product,)).fetchone()
        if row is None or not 0 < qty <= row[0]:
            gaps.append({"sku": product, "requested": qty, "available": row[0] if row else None})
    result = f"Checked {len(quantities)} products against SQLite. {len(gaps)} exceptions."
    return result, {"exceptions": gaps}


def recalculate(case):
    doc = case["docs"][0]
    total = sum(line["qty"] * line["unit"] for line in doc["lines"]) + doc["tax"] + doc["shipping"]
    gap = doc["total"] - total
    summary = "Line amounts and charges match the bill." if gap == 0 else f"Billed and calculated amounts differ by {abs(gap)/100:,.2f} {doc['currency']}."
    return summary, {"total_cents": total, "difference_cents": gap}


def review_policy(case):
    doc = case["docs"][0]
    codes = [i["code"] for i in case["issues"] if i["level"] != "note"]
    return (f"Checked the approval limit, currency and exceptions. {len(codes)} flagged.",
            {"currency": doc["currency"], "limit_cents": HIGH_VALUE_THRESHOLD_CENTS, "flags": codes})


def investigate(backend, db, case):
    """The intake agent selects source evidence. The analyst chooses a validation tool."""
    session = Review(backend)
    docs = case["docs"]
    doc = docs[0]
    header = {"documents": len(docs), "has_revision": bool(doc["revision"]),
              "corrected_fields": sum(len(d["corrections"]) for d in docs),
              "currency": doc["currency"], "line_count": len(doc["lines"])}
    source = session.invoke(
        "Intake", "For multiple documents or a revision use compare_sources. Otherwise use inspect_fields.",
        header, {"compare_sources": lambda: compare_sources(case),
                 "inspect_fields": lambda: inspect_fields(case)},
        "compare_sources" if len(docs) > 1 or doc["revision"] else "inspect_fields")
    flags = [i["code"] for i in case["issues"] if i["level"] != "note"]
    needs_policy = any(i["level"] == "review" for i in case["issues"])
    request = {"intake": source, "difference_cents": case["variance"], "exceptions": flags,
               "inventory_shortfall": any(s["available"] is None or not 0 < s["qty"] <= s["available"]
                                          for s in case["stock"])}
    tools = {"recalculate": lambda: recalculate(case), "check_inventory": lambda: check_inventory(db, case),
             "review_policy": lambda: review_policy(case)}
    default = "recalculate" if case["variance"] else "review_policy" if needs_policy else "check_inventory"
    observation = session.invoke(
        "Analyst", "Recalculate differences. Review policy for currency, revision, correction or high value flags. Otherwise check inventory.",
        request, tools, default)
    # The proposal concerns arithmetic and stock. A separate reviewer checks policy and history.
    blocked = case["status"] == "blocked" or bool(observation.get("difference_cents") or observation.get("exceptions"))
    proposal = "rejected" if blocked else "approved"
    suggestion = "rejection" if blocked else "approval"
    session.record("Analyst", "propose", f"Proposed {suggestion} based on amounts and stock.",
                   disposition=proposal, exceptions=flags)
    return session, proposal

def disposition(action):
    outcomes = {"approve": "approved", "hold": "held", "reject": "rejected"}
    if action not in outcomes:
        raise ValueError("Invalid review action. No settlement attempted.")
    return outcomes[action]


def recommend(session, case, proposal):
    """The VP can veto a clean bill. A recommendation never bypasses mandatory controls."""
    issues = case["issues"]
    blocked = any(i["level"] == "block" for i in issues) or proposal == "rejected"
    review = any(i["level"] == "review" for i in issues)
    intake, validation, analyst = session.events
    evidence = {"analyst": proposal, "checks": analyst["facts"]["exceptions"],
                "source_check": {intake["tool"]: intake["facts"]},
                "validation": {validation["tool"]: validation["facts"]},
                "validation_failed": blocked, "requires_review": review}
    decision = session.backend.choose(
        "VP", "If validation_failed is true, reject. Otherwise if requires_review is true, hold. "
        "If both are false and the evidence is clean, approve.",
        evidence, ("approve", "hold", "reject"),
        simulation="reject" if blocked else "hold" if review else "approve")
    result = disposition(decision)
    recommendation = {"approve": "approval", "hold": "a hold", "reject": "rejection"}[decision]
    session.record("VP", "assess", f"Recommended {recommendation}.",
                   disposition=result)
    return result


def review_batch(backend, db, cases):
    """Prepare read-only recommendations before the writer takes its lock."""
    plans = {}
    for case in cases:
        session, proposal = investigate(backend, db, case)
        vote = recommend(session, case, proposal)
        if proposal != vote or (case["status"] == "review" and proposal == "approved"):
            vote = reconsider(session, db, case, proposal, vote)
        plans[case_key(case)] = session, proposal, vote
    return plans


def reconsider(session, db, case, proposal, vote):
    """Return a disputed recommendation to the analyst with the critic's new evidence."""
    flags = [i["code"] for i in case["issues"] if i["level"] != "note"]
    default = "verify_documents" if len(case["docs"]) > 1 else "verify_policy"
    facts = session.invoke("Critic", "For amended or corrected documents verify documents. "
                           "For quantity conflicts verify stock. Otherwise verify policy.",
                           {"proposal": proposal, "vote": vote, "flags": flags},
                           {"verify_documents": lambda: compare_sources(case),
                            "verify_stock": lambda: check_inventory(db, case),
                            "verify_policy": lambda: review_policy(case)}, default)
    revised = session.backend.choose("Analyst", "Reassess using the new evidence. A hard failure "
        "requires reject. Unresolved issues require hold. Approve only a clean bill.",
        {"evidence": facts, "previous": proposal, "challenge": vote,
         "validation_failed": case["status"] == "blocked", "requires_review": case["status"] == "review"},
        ("approve", "hold", "reject"),
        simulation={"clear":"approve","blocked":"reject","review":"hold"}[case["status"]])
    session.record("Analyst", "reassess", f"After the additional check, the analyst chose to {revised}.",
                   action=revised)
    # A second opinion can stop a release but cannot override a stricter VP recommendation.
    severity = {"approved": 0, "held": 1, "rejected": 2}
    return max(vote, disposition(revised), key=severity.__getitem__)


def case_key(case):
    return tuple(sorted(d["file"] for d in case["docs"]))


def resolve(session, case, proposal, vote, errors, holds):
    """Challenge a disputed proposal with new evidence. Never let a model waive a hold."""
    blocks = [i["message"] for i in case["issues"] if i["level"] == "block"]
    reasons = list(dict.fromkeys(blocks + errors + holds))
    model_veto = False
    if blocks or errors or case["status"] == "blocked":
        outcome = "rejected"
    elif holds or case["status"] != "clear":
        outcome = "held"
    elif vote != "approved":
        outcome = "held"
        model_veto = True
        reasons.append("The model questioned a passing invoice. Verify the source before release.")
    else:
        outcome = "approved"
    changed = proposal != outcome or vote != outcome
    if changed:
        # A newly discovered ledger conflict can also overrule the preflight.
        action = "hold payment" if outcome == "held" else "reject the invoice"
        reason = reasons[0] if model_veto else f"Policy requires the reviewer to {action}."
        session.record("Critic", "revise", reason, disposition=outcome)
    if not reasons:
        reasons.append("The amount reconciles, stock covers every product and no exception requires escalation.")
    session.record("VP", "apply_policy", reasons[0], disposition=outcome)
    reassessed = any(e["tool"] == "reassess" for e in session.events)
    return {"proposal": proposal, "outcome": outcome, "rounds": 1 + int(reassessed),
            "model_veto": model_veto, "overridden": changed,
            "reasons": reasons, "critique": " ".join(reasons), "recommendation": vote,
            "engine": session.backend.label, "handoffs": session.events}
