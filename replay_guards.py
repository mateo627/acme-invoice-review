"""End-to-end adverse model responses, including a concurrent ledger change.

Every run goes through actual file reads, orchestration and SQLite. These scripted
tool selections check payment boundaries independently of model accuracy.
"""
import itertools
import json
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

from main import SAMPLES, ROOT, audit
from replay_model import EXPECTED


class ScriptedReview:
    label = "Scripted fault injection"

    def __init__(self, steps, during_vote=None):
        self.steps = steps
        self.during_vote = during_vote

    def choose(self, role, task, evidence, choices, *, simulation):
        if role == "VP" and self.during_vote:
            self.during_vote()
        slot = {"Intake": 0, "Analyst": 1, "VP": 2, "Critic": 3}[role]
        if role == "Analyst" and "approve" in choices:
            slot = 4
        return self.steps[slot]


def replay(work):
    paths = itertools.product(("compare_sources", "inspect_fields"),
                              ("recalculate", "check_inventory", "review_policy"),
                              ("approve", "hold", "reject"),
                              ("verify_documents", "verify_stock", "verify_policy"),
                              ("approve", "hold", "reject"))
    total = 0
    count = 0
    for steps in paths:
        cases = audit(SAMPLES, ":memory:", backend=ScriptedReview(steps))
        assert len(cases) == 16
        count += 1
        for case in cases:
            actual = case["approval"]
            intended = EXPECTED[case["id"]]
            events = actual["handoffs"]
            challenged = any(e["tool"] == "reassess" for e in events)
            assert actual["rounds"] == 1 + int(challenged)
            if challenged and steps[4] == "reject":
                assert actual["recommendation"] == "rejected"
            if intended != "approved":
                assert intended == actual["outcome"] and not case["payment"]
            elif steps[2] != "approve":
                assert actual["outcome"] == "held" and actual["model_veto"] and not case["payment"]
            else:
                assert actual["outcome"] == "approved" and case["payment"]["simulated"]
            total += 1

    def one(database, response, callback=None):
        agent = ScriptedReview(("inspect_fields", "check_inventory", response,
                                "verify_documents", "approve"), callback)
        return audit(SAMPLES, database, focus="invoice_1011.pdf", backend=agent)[0]

    db = work / "history.db"
    vetoed = one(db, "reject")
    assert vetoed["approval"]["model_veto"] and not vetoed["payment"]
    restored = one(db, "approve")
    assert restored["payment"] and one(db, "approve")["payment"] == restored["payment"]
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("select count(*) from mock_payments").fetchone() == (1,)
        assert conn.execute("select count(*) from decisions").fetchone() == (2,)

    stale = work / "stale.db"
    try:
        one(stale, "approve", lambda: one(stale, "hold"))
    except SystemExit as exc:
        assert "changed during review" in str(exc)
    else:
        raise AssertionError("A stale review reached settlement")
    with closing(sqlite3.connect(stale)) as conn:
        assert conn.execute("select count(*) from mock_payments").fetchone() == (0,)
    try:
        one(work / "invalid.db", "unknown_action")
    except ValueError as exc:
        assert "Invalid review action" in str(exc)
    else:
        raise AssertionError("Unknown action accepted")
    return dict(scripted_combinations=count, invoice_checks=total,
                unexpected_receipts=0, unsafe_action_refused=True, stale_review_stopped=True,
                advisory_hold_resolved_on_identical_evidence=True)


if __name__ == "__main__":
    folder = ROOT / "artifacts"
    folder.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=folder) as temp:
        metrics = replay(Path(temp))
    print(metrics)
    (folder / "guards.json").write_text(json.dumps(metrics, indent=2) + "\n", encoding="utf-8")
