"""End-to-end CLI replay with loopback Decisions and Responses fixtures. No credentials or cloud calls.

Exercise a clean checkout, missing credentials, transport and protocol failures,
corrupt or extra output, a late critic failure, stale sources, duplicate replays
and an over-permissive VP. Every failure must leave the ledger empty.
"""
from collections import Counter
from contextlib import closing
from http.server import BaseHTTPRequestHandler
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from threading import Thread

from replay_model import EXPECTED

from voice import LoopbackServer

ROOT = Path(__file__).resolve().parent
FAKE_KEY = "local-fixture-only"
# Patch only the disposable subprocess. There is no user-configurable API URL.
LAUNCH = """
import api_engine, runpy, sys
api_engine.BASE_URL = sys.argv.pop(1)
runpy.run_path('main.py', run_name='__main__')
"""


def select_action(evidence, choices):
    if "compare_sources" in choices:
        return "compare_sources" if any(evidence.values()) else "inspect_fields"
    if "recalculate" in choices:
        return ("recalculate" if evidence["amount_differs"] else
                "review_policy" if evidence["policy_exception"] else "check_inventory")
    if "verify_policy" in choices:
        return "verify_policy"
    return "reject" if evidence["validation_failed"] else "hold" if evidence["requires_review"] else "approve"


class Fixture(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        fault = self.server.fault
        assert self.path in ("/v1/responses", "/v1/decisions")
        assert self.headers["Authorization"] == "Bearer " + FAKE_KEY
        raw = self.rfile.read(int(self.headers["Content-Length"]))
        req = json.loads(raw)
        assert req["model"] in ("gpt-5.4-nano", "gpt-6-luna")
        assert all(s not in raw for s in (b"WidgetA", b"INV-10", b"Widgets Inc", b"SuperGizmo", b"2256280"))
        if self.path == "/v1/decisions":
            assert req["model"] == "gpt-6-luna"
            question, = req["questions"]
            assert question["type"] == "choice"
            choices = [c["value"] for c in question["choices"]]
            evidence = req["input"][0]["content"][0]["data"]
        else:
            fmt = req["text"]["format"]
            assert fmt["strict"] is True and fmt["type"] == "json_schema" and req["store"] is False
            choices = fmt["schema"]["properties"]["action"]["enum"]
            evidence = json.loads(req["input"])
        self.server.calls.append(choices)
        if fault in ("401", "429", "503", "307"):
            self.send_response(int(fault))
            if fault == "307":
                self.send_header("Location", "/should-never-follow")
            self.end_headers()
            self.wfile.write(b"private upstream error")
            return
        if fault == "disconnect":
            self.close_connection = True
            return
        if fault == "stale" and len(self.server.calls) == 1:
            (Path(self.server.work)/"data/invoices/added.txt").write_text("new source", encoding="utf-8")
        action = select_action(evidence, choices)
        if fault == "rubber_stamp" and "approve" in choices:
            action = "approve"
        item = {"type": "output_text", "text": json.dumps({"action": action})}
        msg = {"type": "message", "role": "assistant", "status": "completed", "content": [item]}
        data = {"status": "completed", "model": "gpt-5.4-nano-2026-03-17",
                "output": [{"type": "reasoning"}, msg], "id": "resp_fixture"}
        if fault == "refusal":
            item["type"] = "refusal"
        if fault == "wrong_engine":
            data["model"] = "other"
        if fault == "incomplete":
            data["status"] = "incomplete"
        if fault == "multiple":
            data["output"].append(msg)
        if fault == "absent":
            data["output"] = []
        if fault == "unavailable" or (fault == "late" and "verify_policy" in choices):
            item["text"] = '{"action":"pay"}'
        if fault == "extra":
            item["text"] = json.dumps({"action": action, "amount": 5})
        if fault == "duplicate":
            item["text"] = '{"action":"pay","action":"' + action + '"}'
        data["model"] = req["model"] if fault != "wrong_engine" else "other"
        if self.path == "/v1/decisions":
            answer = dict(type="choice", name=question["name"], confidence=1.0, choice=action,
                          probabilities=[dict(value=c, probability=float(c == action)) for c in choices])
            if fault in ("refusal", "incomplete"):
                answer["type"] = "refusal"
            if fault == "extra":
                answer["name"] = "different_question"
            if fault == "unavailable" or (fault == "late" and "verify_policy" in choices):
                answer["choice"] = "pay"
            if fault == "duplicate":
                answer["probabilities"].append(answer["probabilities"][0])
            answers = [] if fault == "absent" else [answer, answer] if fault == "multiple" else [answer]
            data = dict(model=data["model"], answers=answers)
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b"{" if fault == "malformed" else json.dumps(data).encode())


def run(server, work, fault, *args, ok=False):
    server.calls, server.fault = [], fault
    db = work / (fault + ".db")
    report = work / (fault + ".html")
    env = {**os.environ, "OPENAI_API_KEY": "" if fault == "missing" else FAKE_KEY,
           "NO_PROXY": "*", "no_proxy": "*", "PYTHONUTF8": "1"}
    result = subprocess.run([sys.executable, "-B", "-c", LAUNCH,
                             f"http://127.0.0.1:{server.server_port}/v1", *args,
                             "--stats", "--database", db.name, "--report", report.name],
                            env=env, cwd=work, capture_output=True, text=True, encoding="utf-8", timeout=45)
    assert "Traceback" not in result.stderr, result.stderr[:500]
    assert "private upstream" not in result.stderr
    assert FAKE_KEY not in result.stderr + result.stdout
    if not ok:
        assert result.returncode and not result.stdout and not report.exists(), (fault, result.stderr[:400])
        if db.exists():
            with closing(sqlite3.connect(db)) as conn:
                for name in ("decisions", "mock_payments"):
                    if conn.execute("SELECT 1 FROM sqlite_master WHERE name=?", (name,)).fetchone():
                        assert not conn.execute("SELECT 1 FROM " + name).fetchone()
        count = len(server.calls)
        if fault in ("missing", "incompatible"):
            assert count == 0
        elif fault in ("late", "stale"):
            assert count > 3
        else:
            assert count == 1, (fault, count)
        return count
    assert result.returncode == 0, result.stderr[:500]
    rows = [json.loads(s) for s in result.stdout.splitlines()]
    model = "gpt-5.4-nano" if "nano" in args else "gpt-6-luna"
    assert all(model in row["approval"]["engine"] for row in rows)
    assert {r["id"]: r["approval"]["outcome"] for r in rows} == EXPECTED
    assert len(rows) == 16 and sum(bool(r["payment"]) for r in rows) == 5
    assert any("verify_policy" in choices for choices in server.calls)
    stats = json.loads(result.stderr.strip().splitlines()[-1])
    assert stats["generations"] == len(server.calls) and stats["reused"] > 0
    assert FAKE_KEY not in report.read_text(encoding="utf-8")
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM mock_payments").fetchone() == (5,)
        assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    return {r["id"]: r["payment"]["reference"] for r in rows if r["payment"]}


def main():
    with tempfile.TemporaryDirectory() as tmp, LoopbackServer(("127.0.0.1", 0), Fixture) as server:
        work = Path(tmp)
        for source in (*ROOT.glob("*.py"), ROOT/"client.js", ROOT/"style.css", ROOT/"view.html"):
            shutil.copyfile(source, work/source.name)
        shutil.copytree(ROOT/"data", work/"data")
        server.work = work
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            paid = run(server, work, "normal", ok=True)
            assert paid == run(server, work, "normal", "--engine", "api", ok=True)
            run(server, work, "rubber_stamp", "--engine", "api", ok=True)
            for mode in ("nano", "luna"):
                run(server, work, mode, "--engine", "api", "--api-mode", mode, ok=True)
            failures = {"incompatible": run(server, work, "incompatible", "--engine", "api", "--model", "lfm3-vl")}
            for fault in ("missing", "401", "429", "503", "307", "disconnect", "malformed", "wrong_engine",
                          "incomplete", "multiple", "absent", "refusal", "unavailable", "extra", "duplicate",
                          "late", "stale"):
                failures[fault] = run(server, work, fault)
                if fault != "stale":
                    failures["responses_" + fault] = run(server, work, fault, "--api-mode", "luna")
        finally:
            server.shutdown()
            thread.join()
    result = dict(transport="loopback fixture", outcomes=dict(Counter(EXPECTED.values())),
                  repeated_receipts=len(paid), unexpected_receipts=0, stopped_before_commit=failures)
    path = ROOT/"artifacts"/"api-replay.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result))


if __name__ == "__main__":
    main()
