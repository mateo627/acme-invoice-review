"""Run the CLI and actual voice HTTP service against a local upstream fixture.

Cover unavailable credentials, a busy port before review, UTF-8 errors, page
privacy, origin checks, invalid SDP, oversized replies, failures, pacing and no writes.
No API key, external connection, microphone or real payment is used.
"""
from contextlib import closing
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic, sleep

from voice import LoopbackServer

ROOT = Path(__file__).resolve().parent
SDP = "v=0\r\nm=audio 9 UDP/TLS/RTP/SAVPF 111\r\n"
START = """
import runpy, sys, voice
def require_numeric_loopback(event, args):
    if event == "socket.gethostbyaddr":
        raise RuntimeError("Loopback startup used reverse DNS")
sys.addaudithook(require_numeric_loopback)
voice.LIVE_URL = sys.argv.pop(1)
runpy.run_path('main.py', run_name='__main__')
"""


class Upstream(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        assert self.path == "/v1/live/connections"
        assert self.headers["Authorization"] == "Bearer synthetic-secret"
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        assert payload["session"]["model"] == "gpt-live-1.2"
        assert payload["session"]["delegation"] == {"type": "client"}
        assert payload["transport"] == {"type": "webrtc", "sdp": SDP}
        self.server.calls += 1
        self.send_response(self.server.status)
        self.end_headers()
        answer = json.dumps({"transport": {"sdp": SDP}}).encode()
        # A valid JSON document with excess whitespace must still be refused.
        if self.server.oversized:
            answer = answer.ljust(262145)
        self.wfile.write(answer)


def request(port, path="/", sdp=None, origin=None):
    with closing(HTTPConnection("127.0.0.1", port, timeout=4)) as conn:
        headers = {"Origin": origin or f"http://127.0.0.1:{port}", "Content-Type": "application/json"}
        if sdp is None:
            conn.request("GET", path, headers=headers)
        else:
            conn.request("POST", path, json.dumps({"sdp": sdp}), headers)
        resp = conn.getresponse()
        content = resp.read()
        assert b"synthetic-secret" not in content
        assert resp.getheader("Cache-Control") == "no-store"
        assert "frame-ancestors 'none'" in resp.getheader("Content-Security-Policy")
        return resp.status, content


def exercise(work, env, upstream, expected):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    cmd = [sys.executable, "-B", "-c", START, f"http://127.0.0.1:{upstream.server_port}/v1/live/connections",
           "--engine", "simulate", "--voice", "--voice-port", str(port)]
    proc = subprocess.Popen(cmd, cwd=work, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        deadline = monotonic()+20
        while True:
            if proc.poll() is not None:
                raise RuntimeError(proc.stderr.read().decode()[-500:])
            try:
                status, page = request(port)
                break
            except OSError:
                if monotonic() > deadline:
                    raise
                sleep(.1)
        assert status == 200 and b"const voiceEnabled = true" in page
        database = work/"inventory.db"
        before = sha256(database.read_bytes()).digest()
        assert request(port, "/missing")[0] == 404
        assert request(port, "/session", SDP, "https://unexpected.invalid")[0] == 403
        for invalid in ("broken", "v=0", SDP + "m=video 9"):
            assert request(port, "/session", invalid)[0] == 400
        try:
            other = ThreadingHTTPServer(("127.0.0.1", port), Upstream)
        except OSError:
            pass
        else:
            other.server_close()
            raise AssertionError("Two servers can use the same voice port")
        busy = subprocess.run(cmd+["--database", "busy.db"], env=env, cwd=work, capture_output=True, timeout=8)
        assert busy.returncode and b"--voice-port" in busy.stderr and not (work/"busy.db").exists()
        status, body = request(port, "/session", SDP)
        assert status == expected
        if status == 201:
            assert json.loads(body) == {"sdp": SDP}
        assert request(port, "/session", SDP)[0] == 429
        assert sha256(database.read_bytes()).digest() == before
    finally:
        if proc.poll() is None:
            proc.terminate()
        proc.wait(timeout=8)


def main():
    with TemporaryDirectory() as tmp, LoopbackServer(("127.0.0.1", 0), Upstream) as upstream:
        work = Path(tmp)
        for source in (*ROOT.glob("*.py"), ROOT/"client.js", ROOT/"style.css", ROOT/"view.html"):
            shutil.copyfile(source, work/source.name)
        shutil.copytree(ROOT/"data", work/"data")
        env = dict(os.environ, PYTHONUTF8="0", NO_PROXY="*", no_proxy="*")
        for key in ("OPENAI_API_KEY", "PYTHONIOENCODING"):
            env.pop(key, None)
        command = [sys.executable, "-B", "main.py", "--engine", "simulate"]
        missing = subprocess.run(command+["--voice"], env=env, cwd=work, capture_output=True, timeout=15)
        assert missing.returncode and b"OPENAI_API_KEY" in missing.stderr and not (work/"inventory.db").exists()
        bad = work/"broken"
        bad.mkdir()
        name = "M\u00fcller_\u20ac100_bad.txt"
        (bad/name).write_text("missing identity", encoding="utf-8")
        broken = subprocess.run(command+["--folder", "broken"], env=env, cwd=work, capture_output=True, timeout=15)
        assert broken.returncode and "\u20ac100_bad.txt" in broken.stderr.decode("utf-8")
        (work/".env.local").write_text('export OPENAI_API_KEY="synthetic-secret" # fixture\n', encoding="utf-8-sig")
        upstream.calls = 0
        thread = Thread(target=upstream.serve_forever, daemon=True)
        thread.start()
        try:
            for upstream.status, upstream.oversized, expected in (
                    (200, False, 201), (401, False, 502), (200, True, 502)):
                exercise(work, env, upstream, expected)
            assert upstream.calls == 3
        finally:
            upstream.shutdown()
            thread.join()
    result = dict(transport="loopback HTTP fixture", model_requested="gpt-live-1.2",
                  browser_audio_tested=False, upstream_calls=upstream.calls, ledger_unchanged=True,
                  checked=[200, 201, 400, 403, 404, 429, 502], exclusive_port=True, utf8_diagnostics=True,
                  oversized_reply_rejected=True)
    out = ROOT/"artifacts"/"voice-http.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps(result, indent=2)+"\n", encoding="utf-8", newline="\n")
    print(json.dumps(result))


if __name__ == "__main__":
    main()
