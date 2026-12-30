"""End-to-end CLI replay with loopback provider fixtures. No credentials or cloud calls.

Exercise a clean checkout, mode switches, missing credentials, transport and protocol failures,
corrupt or extra output, a late critic failure, stale sources, duplicate replays
and an over-permissive VP. Reject wrong hosts, keys crossing providers, redirects,
partial responses and model substitutions. Every failure must leave the ledger empty.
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
# Independent contract expectations. Distinct credentials catch accidental key sharing.
PROVIDERS = {
    "grok": ("XAI_API_KEY", "grok-4.7", "https://api.grok.com/v1/responses"),
    "gemini": ("GEMINI_API_KEY", "gemini-3.5-flash-lite",
               "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.5-flash-lite:generateContent"),
    "claude": ("ANTHROPIC_API_KEY", "claude-haiku-5-5", "https://api.anthropic.com/v1/messages"),
    "mistral": ("MISTRAL_API_KEY", "mistral-small-2603", "https://api.mistral.ai/v1/chat/completions"),
    "groq": ("GROQ_API_KEY", "openai/gpt-oss-20b", "https://api.groq.com/openai/v1/chat/completions"),
    "deepseek": ("DEEPSEEK_API_KEY", "deepseek-flash", "https://api.deepseek.com/chat/completions"),
    "openrouter": ("OPENROUTER_API_KEY", "openai/gpt-oss-20b", "https://openrouter.ai/api/v1/chat/completions"),
}
# Patch only the disposable subprocess. There is no user-configurable API URL.
LAUNCH = """
import api_engine, json, runpy, sys
from urllib.request import Request
local, expected = sys.argv[1:3]
del sys.argv[1:3]
def guard(event, args):
    if event in ('socket.connect', 'socket.getaddrinfo'):
        host = args[0] if event == 'socket.getaddrinfo' else args[1][0]
        assert host == '127.0.0.1'
sys.addaudithook(guard)
def redirect_fixture(url, **kwargs):
    if expected.startswith('{'):
        targets = json.loads(expected)
        mode, role = targets[url]
        assert ('You are the ' + role + ' in accounts payable.').encode() in kwargs['data']
        return Request(local + '/' + mode, **kwargs)
    assert url == expected
    return Request(local + '/' + url.rsplit('/', 1)[1], **kwargs)
api_engine.Request = redirect_fixture
runpy.run_path('main.py', run_name='__main__')
"""


def select_action(evidence, choices):
    if "compare_sources" in choices:
        return "compare_sources" if any(evidence.values()) else "inspect_fields"
    if "recalculate" in choices:
        return ("recalculate" if evidence["amount_differs"] else
                "review_policy" if evidence["policy_exception"] else "check_inventory")
    if "verify_policy" in choices:
        if {"ocr_corrections", "revised_invoice"} & set(evidence["flags"]):
            return "verify_documents"
        return "verify_policy"
    return "reject" if evidence["validation_failed"] else "hold" if evidence["requires_review"] else "approve"


class Fixture(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        fault = self.server.fault
        mode = getattr(self.server, "mode", "decisions")
        if mode == "mixed":
            mode = self.path.split("/")[-1]
            self.server.seen.add(mode)
        if mode == "groq":
            assert self.headers.get_all("User-Agent") == ["AcmeInvoiceReview/1.0"]
        key = FAKE_KEY + "-" + mode if mode in PROVIDERS else FAKE_KEY
        auth = {"gemini": "x-goog-api-key", "claude": "x-api-key"}.get(mode, "authorization")
        for header in ("authorization", "x-goog-api-key", "x-api-key"):
            value = ("Bearer " if header == "authorization" else "") + key
            assert self.headers.get_all(header, []) == ([value] if header == auth else [])
        raw = self.rfile.read(int(self.headers["Content-Length"]))
        req = json.loads(raw)
        model = PROVIDERS[mode][1] if mode in PROVIDERS else "gpt-5.4-nano" if mode == "nano" else "gpt-6-luna"
        assert mode == "gemini" or req["model"] == model
        assert all(s not in raw for s in (b"WidgetA", b"INV-10", b"Widgets Inc", b"SuperGizmo", b"2256280", FAKE_KEY.encode()))
        if mode == "gemini":
            config = req["generationConfig"]
            assert config["responseMimeType"] == "application/json"
            choices = config["responseJsonSchema"]["properties"]["action"]["enum"]
            evidence = json.loads(req["contents"][0]["parts"][0]["text"])
        elif mode == "claude":
            assert self.headers["anthropic-version"] == "2026-10-21"
            choices = req["output_config"]["format"]["schema"]["properties"]["action"]["enum"]
            evidence = json.loads(req["messages"][0]["content"])
        elif mode in ("mistral", "groq", "deepseek", "openrouter"):
            if mode == "openrouter":
                assert req["provider"] == {"require_parameters": True, "allow_fallbacks": False}
            fmt = req["response_format"]
            if mode == "deepseek":
                assert fmt["type"] == "json_object" and req["thinking"]["type"] == "disabled"
                choices = json.loads(req["messages"][0]["content"].split("Allowed actions: ")[-1])
            else:
                assert fmt["type"] == "json_schema"
                choices = fmt["json_schema"]["schema"]["properties"]["action"]["enum"]
            evidence = json.loads(req["messages"][1]["content"])
        elif self.path == "/v1/decisions":
            assert req["model"] == "gpt-6-luna"
            question, = req["questions"]
            assert question["type"] == "choice"
            choices = [c["value"] for c in question["choices"]]
            evidence = req["input"][0]["content"][0]["data"]
        else:
            fmt = req["text"]["format"]
            assert fmt["strict"] is True and fmt["type"] == "json_schema" and req["store"] is False
            choices = fmt["schema"]["properties"]["action"]["enum"]
            if mode == "grok":
                assert req["reasoning"]["effort"] == "low"
                evidence = json.loads(req["input"][-1]["content"])
            else:
                evidence = json.loads(req["input"])
        self.server.calls.append(choices)
        if "verify_documents" in evidence.get("evidence", {}):
            # Both the amendment and the matching, OCR-corrected copies need scrutiny.
            assert evidence["evidence"]["verify_documents"] == "flagged"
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
        if (fault == "rubber_stamp" or fault.startswith("veto_")) and "approve" in choices:
            action = "approve"
        item = {"type": "output_text", "text": json.dumps({"action": action})}
        msg = {"type": "message", "role": "assistant", "status": "completed", "content": [item]}
        data = {"status": "completed", "model": model,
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
        returned = data["model"]
        count = 0 if fault == "absent" else 2 if fault == "multiple" else 1
        if mode == "gemini":
            candidate = dict(finishReason="STOP" if fault not in ("incomplete", "refusal") else "SAFETY",
                             content=dict(role="model", parts=[dict(text=item["text"])]))
            data = dict(modelVersion=returned, candidates=[candidate] * count)
        elif mode == "claude":
            data = dict(type="message", model=returned, role="assistant",
                        stop_reason="refusal" if fault == "refusal" else "max_tokens" if fault == "incomplete" else "end_turn",
                        content=[dict(type="text", text=item["text"])] * count)
        elif mode in ("mistral", "groq", "deepseek", "openrouter"):
            choice = dict(finish_reason="stop" if fault not in ("incomplete", "refusal") else "length",
                          message=dict(role="assistant", content=item["text"]))
            data = dict(model=returned, choices=[choice] * count)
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


def run(server, work, fault, *args, ok=False, offline=False, file_key=False):
    server.calls, server.fault = [], fault
    mode = server.mode = args[args.index("--api-mode")+1] if "--api-mode" in args else "decisions"
    endpoint = "decisions" if mode == "decisions" else "responses"
    var, model, url = PROVIDERS.get(mode, ("OPENAI_API_KEY", "gpt-5.4-nano" if mode == "nano" else "gpt-6-luna",
                                          "https://api.openai.com/v1/" + endpoint))
    if fault.startswith("mixed"):
        server.mode, server.seen = "mixed", set()
        roles = {"grok": "Intake", "gemini": "Analyst", "claude": "VP", "openrouter": "Critic"}
        url = json.dumps({PROVIDERS[m][2]: [m, role] for m, role in roles.items()})
    db = work / (fault + ".db")
    report = work / (fault + ".html")
    env = {**os.environ, "OPENAI_API_KEY": FAKE_KEY,
           "NO_PROXY": "*", "no_proxy": "*", "PYTHONUTF8": "1"}
    env.update({info[0]: FAKE_KEY + "-" + name for name, info in PROVIDERS.items()})
    if fault == "missing":
        env[var] = ""
    if fault == "mixed_missing":
        env["OPENROUTER_API_KEY"] = ""
    if file_key:
        del env[var]
    # Keep each CLI invocation isolated, but reuse bytecode inside the temporary checkout.
    result = subprocess.run([sys.executable, "-c", LAUNCH,
                             f"http://127.0.0.1:{server.server_port}/v1", url, *args,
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
        if fault in ("missing", "incompatible", "mixed_missing") or fault.startswith("conflict_"):
            assert count == 0
            if fault == "mixed_missing":
                assert "OPENROUTER_API_KEY" in result.stderr and not db.exists()
            if fault.startswith("conflict_"):
                assert result.returncode == 2 and not db.exists()
            if fault == "missing":
                assert var in result.stderr and "--offline" in result.stderr
        elif fault in ("late", "stale"):
            assert count > 3
        else:
            assert count == 1, (fault, count)
        return count
    assert result.returncode == 0, result.stderr[:500]
    rows = [json.loads(s) for s in result.stdout.splitlines()]
    if offline:
        model = "Local simulation"
    assert all(model in row["approval"]["engine"] for row in rows)
    assert {r["id"]: r["approval"]["outcome"] for r in rows} == EXPECTED
    assert len(rows) == 16 and sum(bool(r["payment"]) for r in rows) == 5
    corrected = next(r for r in rows if r["id"] == "INV-1012")
    check, = [e for e in corrected["approval"]["handoffs"] if e["tool"] == "verify_documents"]
    assert check["facts"]["corrections"] == 4 and not corrected["payment"]
    stats = json.loads(result.stderr.strip().splitlines()[-1])
    assert stats["generations"] == len(server.calls)
    if fault == "mixed":
        assert server.seen == set(roles) and set(stats["calls_by_role"]) == set(roles.values())
        assert all(stats["routes"][role]["model"] == PROVIDERS[m][1] for m, role in roles.items())
    if offline:
        assert not server.calls and stats["reused"] == 0
    else:
        assert any("verify_policy" in choices for choices in server.calls) and stats["reused"] > 0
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
            # Ambient credentials must never change the default. Use the same ledger
            # across engines so switching modes cannot duplicate existing receipts.
            print("Checking offline defaults and CLI mode switches", file=sys.stderr, flush=True)
            paid = run(server, work, "normal", ok=True, offline=True)
            offline_calls = len(server.calls)
            assert paid == run(server, work, "normal", "--offline", ok=True, offline=True)
            assert paid == run(server, work, "normal", "--api", ok=True)
            api_calls = len(server.calls)
            assert paid == run(server, work, "normal", "--engine", "api", ok=True)
            assert paid == run(server, work, "normal", "--engine", "simulate", ok=True, offline=True)
            key_file = work / ".env.local"
            key_file.write_text('OPENAI_API_KEY="unterminated', encoding="utf-8")
            assert paid == run(server, work, "normal", ok=True, offline=True, file_key=True)
            key_file.write_text("OPENAI_API_KEY=" + FAKE_KEY, encoding="utf-8")
            assert paid == run(server, work, "normal", "--api", ok=True, file_key=True)
            conflicts = [("--offline", "--api"), ("--offline", "--api-mode", "luna"),
                         ("--offline", "--voice"), ("--offline", "--model", "lfm3-vl"),
                         ("--api", "--engine", "simulate"), ("--offline", "--engine", "api"),
                         ("--offline", "--prompt-format", "chatml"), ("--ap",)]
            conflicts.extend(("--offline", "--api-mode", name) for name in PROVIDERS)
            conflicts.extend([("--agent-api", "VP", "grok"), ("--api-mode", "grok", "--agent-api", "bad", "gemini"),
                              ("--api-mode", "grok", "--agent-api", "VP", "unlisted"),
                              ("--api-mode", "grok", "--agent-api", "VP", "gemini", "--agent-api", "vp", "claude")])
            for i, options in enumerate(conflicts):
                run(server, work, f"conflict_{i}", *options)
            run(server, work, "rubber_stamp", "--engine", "api", ok=True)
            for mode in ("nano", "luna"):
                run(server, work, mode, "--engine", "api", "--api-mode", mode, ok=True)
            profile_calls = {}
            for mode, (var, _, _) in PROVIDERS.items():
                print(f"Checking {mode} routing and vetoes", file=sys.stderr, flush=True)
                flags = ("--api-mode", mode)
                assert paid == run(server, work, "normal", *flags, ok=True)
                profile_calls[mode] = len(server.calls)
                key_file.write_text(f'{var}="{FAKE_KEY}-{mode}"', encoding="utf-8")
                assert paid == run(server, work, "normal", *flags, ok=True, file_key=True)
                run(server, work, "veto_" + mode, *flags, ok=True)
            mixed = ("--api-mode", "grok", "--agent-api", "Analyst", "gemini",
                     "--agent-api", "VP", "claude", "--agent-api", "Critic", "openrouter")
            run(server, work, "mixed", *mixed, ok=True)
            mixed_calls = len(server.calls)
            failures = {"incompatible": run(server, work, "incompatible", "--engine", "api", "--model", "lfm3-vl"),
                        "mixed_missing": run(server, work, "mixed_missing", *mixed)}
            for fault in ("missing", "401", "429", "503", "307", "disconnect", "malformed", "wrong_engine",
                          "incomplete", "multiple", "absent", "refusal", "unavailable", "extra", "duplicate",
                          "late", "stale"):
                print(f"Checking the {fault} failure case", file=sys.stderr, flush=True)
                failures[fault] = run(server, work, fault, "--api")
                if fault != "stale":
                    failures["responses_" + fault] = run(server, work, fault, "--api-mode", "luna")
                    for mode in PROVIDERS:
                        failures[mode + "_" + fault] = run(server, work, fault, "--api-mode", mode)
        finally:
            server.shutdown()
            thread.join()
    result = dict(transport="loopback fixture", outcomes=dict(Counter(EXPECTED.values())),
                  offline_default_calls=offline_calls, api_fixture_calls=api_calls, provider_fixture_calls=profile_calls,
                  mixed_route_calls=mixed_calls, mode_switch_receipts=len(paid), rejected_conflicts=len(conflicts),
                  repeated_receipts=len(paid), unexpected_receipts=0, stopped_before_commit=failures)
    path = ROOT/"artifacts"/"api-replay.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result))


if __name__ == "__main__":
    main()
