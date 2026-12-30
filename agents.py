"""Agent handoffs. Models can request evidence or stop a payment, never issue one."""
from __future__ import annotations

from collections import Counter
from contextlib import nullcontext
from dataclasses import dataclass, field
from typing import Any

from reconcile import HIGH_VALUE_THRESHOLD_CENTS


@dataclass(frozen=True)
class Finding:
    tool: str
    facts: dict

    def evidence(self):
        """Route on a bounded finding. Keep raw amounts, supplier data and SKUs in the audit."""
        issues = self.facts.get("exceptions") or self.facts.get("missing") or self.facts.get("flags")
        concern = bool(issues or self.facts.get("disputed") or self.facts.get("difference_cents") or self.facts.get("identity_check")
                       or self.facts.get("corrections") or not all(self.facts.get("visual_id_matches", ())))
        return {self.tool: "flagged" if concern else "checked"}


@dataclass(frozen=True)
class Proposal:
    source: Finding
    validation: Finding
    disposition: str
    flags: list[str]


@dataclass(frozen=True)
class ReviewPlan:
    identity: tuple
    session: Review
    proposal: Proposal
    recommendation: str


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
        return Finding(name, facts)


def compare_sources(case):
    docs = case["docs"]
    versions = [(d["format"], d["revision"], d["currency"], d["total"]) for d in docs]
    revisions = len({d["revision"] for d in docs})
    summary = "One source document."
    if len(docs) > 1:
        versions_label = "one version" if revisions == 1 else f"{revisions} versions"
        summary = f"Compared {len(docs)} documents across {versions_label}."
    if case.get("disputed"):
        return summary + " Active copies disagree.", {"versions": versions, "disputed": True,
                                                     "identity_check": True}
    return summary, {"versions": versions, "identity_check": bool(docs[0]["revision"] or revisions > 1)}


def verify_documents(case):
    """Matching normalized copies can share the same extraction error."""
    summary, facts = compare_sources(case)
    corrections = {change for doc in case["docs"] for change in doc["corrections"]}
    facts["corrections"] = len(corrections)
    if corrections:
        noun = "correction" if len(corrections) == 1 else "corrections"
        summary += f" Verify {len(corrections)} distinct text {noun} against the originals."
    return summary, facts


def inspect_fields(case):
    if case.get("disputed"):
        return _inspect_claims(case, inspect_fields)
    doc = case["docs"][0]
    fields = ["vendor", "id", "date", "due", "currency"]
    missing = [k for k in fields if not doc.get(k)]
    changes = sum(len(d["corrections"]) for d in case["docs"])
    return (f"Checked {len(fields)} billing fields. {len(missing)} missing, {changes} text corrections.",
            {"missing": missing, "corrections": changes, "currency": doc["currency"]})


def _inspect_claims(case, tool):
    """Keep conflicting copies separate when a role requests an extra check."""
    docs = {d["file"]: d for d in case["docs"]}
    details = []
    for claim in case["disputed"]:
        result, facts = tool({**claim, "docs": [docs[claim["file"]]]})
        details.append({"file": claim["file"], "result": result, **facts})
    return f"Checked {len(details)} conflicting copies separately.", {"disputed": details}


def check_inventory(db, case):
    if case.get("disputed"):
        return _inspect_claims(case, lambda copy: check_inventory(db, copy))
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
    if case.get("disputed"):
        return _inspect_claims(case, recalculate)
    doc = case["docs"][0]
    total = sum(line["qty"] * line["unit"] for line in doc["lines"]) + doc["tax"] + doc["shipping"]
    gap = doc["total"] - total
    summary = "Line amounts and charges match the bill." if gap == 0 else f"Billed and calculated amounts differ by {abs(gap)/100:,.2f} {doc['currency']}."
    return summary, {"total_cents": total, "difference_cents": gap}


def review_policy(case):
    if case.get("disputed"):
        return _inspect_claims(case, review_policy)
    doc = case["docs"][0]
    codes = [i["code"] for i in case["issues"] if i["level"] != "note"]
    return (f"Checked the approval limit, currency and exceptions. {len(codes)} flagged.",
            {"currency": doc["currency"], "limit_cents": HIGH_VALUE_THRESHOLD_CENTS, "flags": codes})


def intake(session, case):
    """Select and run a source check for this invoice only."""
    docs = case["docs"]
    doc = docs[0]
    header = {"multiple_documents": len(docs) > 1, "has_revision": any(d["revision"] for d in docs)}
    source = session.invoke(
        "Intake", "For multiple documents or a revision use compare_sources. Otherwise use inspect_fields.",
        header, {"compare_sources": lambda: compare_sources(case),
                 "inspect_fields": lambda: inspect_fields(case)},
        "compare_sources" if len(docs) > 1 or doc["revision"] else "inspect_fields")
    pages = [dict(file=d["file"], **d["vision"]) for d in docs if "vision" in d]
    if pages:
        for page in pages:
            result = ("The visible invoice digits match the text on page 1." if page["match"]
                      else "Check the invoice number on page 1 before release.")
            session.record("Intake", "read_page", result, **page)
        source = Finding(source.tool, {**source.facts, "visual_id_matches": [p["match"] for p in pages]})
    return source


def analyze(session, db, case, source):
    """Use the intake finding to request a check and propose a disposition."""
    flags = [i["code"] for i in case["issues"] if i["level"] != "note"]
    needs_policy = any(i["level"] == "review" for i in case["issues"])
    # Only the routing cues go to this role. Detailed findings remain available
    # to the VP and in the case history. A visual discrepancy requires review.
    visual_exception = not all(source.facts.get("visual_id_matches", ()))
    amount_differs = bool(case["variance"]) or any(d["variance"] for d in case.get("disputed", []))
    request = {"amount_differs": amount_differs,
               "policy_exception": needs_policy or visual_exception or bool(source.facts.get("identity_check"))}
    tools = {"recalculate": lambda: recalculate(case), "check_inventory": lambda: check_inventory(db, case),
             "review_policy": lambda: review_policy(case)}
    default = "recalculate" if amount_differs else "review_policy" if needs_policy else "check_inventory"
    observation = session.invoke(
        "Analyst", "Recalculate amount differences first. Otherwise review policy exceptions. Otherwise check inventory.",
        request, tools, default)
    # The proposal concerns arithmetic and stock. A separate reviewer checks policy and history.
    blocked = case["status"] == "blocked" or bool(
        observation.facts.get("difference_cents") or observation.facts.get("exceptions")
    )
    proposal = "rejected" if blocked else "approved"
    suggestion = "rejection" if blocked else "approval"
    session.record("Analyst", "propose", f"Proposed {suggestion} based on amounts and stock.",
                   disposition=proposal, exceptions=flags)
    return Proposal(source, observation, proposal, flags)


def disposition(action):
    outcomes = {"approve": "approved", "hold": "held", "reject": "rejected"}
    if action not in outcomes:
        raise ValueError("Invalid review action. No settlement attempted.")
    return outcomes[action]


def recommend(session, case, proposal):
    """The VP can veto a clean bill. A recommendation never bypasses mandatory controls."""
    issues = case["issues"]
    blocked = any(i["level"] == "block" for i in issues) or proposal.disposition == "rejected"
    review = any(i["level"] == "review" for i in issues)
    evidence = {"analyst": proposal.disposition, "checks": proposal.flags,
                "source_check": proposal.source.evidence(),
                "validation": proposal.validation.evidence(),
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
    """Schedule by role on one model. Each invoice owns its state and executed tools."""
    work = {case_key(c): (c, Review(backend)) for c in cases}
    if len(work) != len(cases):
        raise ValueError("Duplicate review identity. No settlement attempted.")
    plans = {}
    with backend.batch() if hasattr(backend, "batch") else nullcontext():
        sources = {key: intake(session, c) for key, (c, session) in work.items()}
        proposals = {key: analyze(session, db, c, sources[key]) for key, (c, session) in work.items()}
        votes = {key: recommend(session, c, proposals[key]) for key, (c, session) in work.items()}
        for key, (case, session) in work.items():
            proposal, vote = proposals[key], votes[key]
            if proposal.disposition != vote or (case["status"] == "review" and vote == "approved"):
                vote = reconsider(session, db, case, proposal.disposition, vote)
            plans[key] = ReviewPlan(key, session, proposal, vote)
    return plans


def reconsider(session, db, case, proposal, vote):
    """Return a disputed recommendation to the analyst with the critic's new evidence."""
    flags = [i["code"] for i in case["issues"] if i["level"] != "note"]
    check_sources = len(case["docs"]) > 1 or case["docs"][0]["revision"] or "ocr_corrections" in flags
    default = "verify_documents" if check_sources else "verify_policy"
    finding = session.invoke("Critic", "For amended or corrected documents verify documents. "
                           "For quantity conflicts verify stock. Otherwise verify policy.",
                           {"proposal": proposal, "vote": vote, "flags": flags},
                           {"verify_documents": lambda: verify_documents(case),
                            "verify_stock": lambda: check_inventory(db, case),
                            "verify_policy": lambda: review_policy(case)}, default)
    revised = session.backend.choose("Analyst", "Reassess using the new evidence. A hard failure "
        "requires reject. Unresolved issues require hold. Approve only a clean bill.",
        {"evidence": finding.evidence(), "previous": proposal, "challenge": vote,
         "validation_failed": case["status"] == "blocked", "requires_review": case["status"] == "review"},
        ("approve", "hold", "reject"),
        simulation={"clear":"approve","blocked":"reject","review":"hold"}[case["status"]])
    session.record("Analyst", "reassess", f"After the additional check, the analyst chose to {revised}.",
                   action=revised)
    # A second opinion can stop a release but cannot override a stricter VP recommendation.
    severity = {"approved": 0, "held": 1, "rejected": 2}
    return max(vote, disposition(revised), key=severity.__getitem__)


def case_key(case):
    return case["vendor"], case["id"], tuple(sorted(d["file"] for d in case["docs"]))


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
