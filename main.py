"""Review invoices offline by default. All approvals and payments are simulated."""
import argparse
from hashlib import sha256
import json
import sqlite3
import sys
import tempfile
import time
from contextlib import closing, nullcontext
from pathlib import Path

from reasoning import Simulation, load_engine
from setup_model import MODELS
from providers import MODES
from agents import review_batch
from reader import read_invoice
from reconcile import reconcile
from workflow import prepare_history, process

ROOT = Path(__file__).resolve().parent
SAMPLES = ROOT / "data" / "invoices"


def _unrelated(path, focus_doc):
    """Only isolate a broken sibling when it has a single distinct, readable identity."""
    import re
    if path.suffix.lower() not in (".txt", ".csv", ".xml", ".json"):
        return False
    try:
        raw = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError):
        return False
    ids = re.findall(r"(?im)^\s*Invoice Number:\s*INV-(\d+)\s*$", raw)
    target = re.fullmatch(r"INV-(\d+)", focus_doc["id"])
    # Do not dismiss a possible hidden second number or changed revision.
    return bool(target and len(ids) == 1 and int(ids[0]) != int(target[1])
                and len(re.findall(r"(?i)\bINV[\s-]*\d+", raw)) == 1
                and not re.search(r"(?i)revision|replaces|amend|corrected", raw))


def audit(folder, database, *, focus=None, backend=None, exclude=()):
    backend = backend if backend is not None else Simulation()
    read_page = getattr(backend, "read_page", None)
    docs, failures, skipped, scanned = [], [], [], {}
    excluded = set(exclude)
    if str(database) != ":memory:":
        excluded.update(Path(str(database) + suffix).resolve() for suffix in ("", "-wal", "-shm", "-journal"))
    if focus and (folder / focus).is_file():
        # Resolve the display spelling on case-insensitive or normalizing file systems.
        target = folder / focus
        if not any(p.name == focus for p in folder.iterdir()):
            focus = next((p.name for p in folder.iterdir() if p.samefile(target)), focus)

    def sources():
        for p in sorted(folder.iterdir()):
            if not p.is_file() or p.name.startswith(".") or p.resolve() in excluded:
                continue
            if focus and p.name != focus and p.suffix.lower() in {
                ".md", ".py", ".pyc", ".html", ".js", ".css", ".cjs", ".db", ".db-shm", ".db-wal", ".db-journal"
            }:
                continue
            yield p

    def read_bytes(path):
        size = path.stat().st_size
        if size > 50 * 1024 * 1024:
            raise ValueError("Invoice exceeds the 50 MiB limit.")
        with path.open("rb") as stream:
            raw = stream.read(size + 1)
        if len(raw) != size:
            raise ValueError("Invoice changed while reading.")
        return raw

    def check_snapshot():
        try:
            if {p.name: sha256(read_bytes(p)).digest() for p in sources()} == scanned:
                return
        except (OSError, ValueError):
            pass
        raise SystemExit("Invoice files changed during review. No new payment was made.")

    for source in sources():
        try:
            raw = read_bytes(source)
            scanned[source.name] = sha256(raw).digest()
            doc = read_invoice(source, raw_bytes=raw)
            if read_page and doc["format"] == "pdf":
                read_page(doc, raw)
            if not doc or not doc.get("id") or not doc.get("lines"):
                raise ValueError("Missing invoice identity or line items")
            docs.append(doc)
        except Exception as exc:
            failures.append((source, f"{source.name}: {type(exc).__name__} ({exc})"))
    selected = next((d for d in docs if d["file"] == focus), None)
    if selected and failures:
        skipped = [message for path, message in failures if _unrelated(path, selected)]
        failures = [(p, m) for p, m in failures if m not in skipped]
    if failures:
        raise SystemExit("Incomplete scan. No new report was built.\n" + "\n".join(m for _, m in failures))
    if not docs or (focus and not selected):
        raise SystemExit("The selected invoice or folder contains no usable invoices.")

    def collect(db):
        cases = reconcile(docs, db)
        if sorted(d["file"] for c in cases for d in c["docs"]) != sorted(d["file"] for d in docs):
            raise SystemExit("Some input documents were dropped or repeated. Check the source files.")
        if focus:
            cases = [c for c in cases if any(d["file"] == focus for d in c["docs"])]
            if len(cases) != 1:
                raise SystemExit("The selected file did not resolve to exactly one invoice.")
        if skipped:
            cases[0]["skipped"] = skipped
        prepare_history(db, cases)
        return cases

    with closing(sqlite3.connect(database, timeout=30)) as db, db:
        db.execute("PRAGMA foreign_keys=ON")
        # Never hold the ledger lock over inference. Use a private snapshot and
        # reject stale recommendations if the current validation evidence changed.
        if not isinstance(backend, Simulation):
            version = db.execute("PRAGMA data_version").fetchone()
            with closing(sqlite3.connect(":memory:")) as snapshot:
                db.backup(snapshot)
                observed = collect(snapshot)
                plans = review_batch(backend, snapshot, observed)
        db.execute("BEGIN IMMEDIATE")
        cases = collect(db)
        if isinstance(backend, Simulation):
            plans = review_batch(backend, db, cases)
        elif cases != observed or db.execute("PRAGMA data_version").fetchone() != version:
            raise SystemExit("Inventory or earlier decisions changed during review. No new payment was made.")
        process(db, cases, plans)
        check_snapshot()  # Last step before commit. A mismatch rolls back the entire batch.
    return cases


def render(cases, voice=False):
    payload = json.dumps(cases, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")
    page = (ROOT / "view.html").read_text(encoding="utf-8")
    return (page.replace("/*STYLE*/", (ROOT / "style.css").read_text(encoding="utf-8"))
            .replace("/*CLIENT*/", (ROOT / "client.js").read_text(encoding="utf-8"))
            .replace("__LIVE__", json.dumps(voice)).replace("__DATA__", payload))


def write_report(path, page):
    """Replace a complete snapshot, retry brief file locks, and discard our scratch file."""
    temp = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8",
                                         prefix=".invoice-", suffix=".tmp", delete=False) as stream:
            temp = Path(stream.name)
            stream.write(page)
        for delay in (0.05, 0.1, 0.2, 0.4, None):
            try:
                temp.replace(path)
                temp = None
                return
            except PermissionError:
                if delay is None:
                    raise
                time.sleep(delay)
    except OSError as exc:
        raise SystemExit(
            f"Ledger committed. Could not update {path.name} ({exc.strerror}). "
            "Check the output directory, close any open report and rerun with the same database."
        ) from exc
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def main():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--folder", type=Path, default=SAMPLES)
    parser.add_argument("--invoice_path", type=Path, help="Focus a single file while checking its siblings.")
    parser.add_argument("--database", type=Path, default=ROOT / "inventory.db",
                        help="Local SQLite inventory, decision history and simulated receipts.")
    parser.add_argument("--report", type=Path, default=ROOT / "index.html", help="Output HTML snapshot.")
    parser.add_argument("--voice", action="store_true", help="Enable optional paid GPT Live voice on loopback.")
    parser.add_argument("--voice-port", type=int, default=8765, help="Loopback port for the optional voice server.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--offline", action="store_true",
                      help="Simulate locally without credentials or network access (default).")
    mode.add_argument("--api", action="store_const", const="api", dest="engine",
                      help="Use the paid OpenAI API with OPENAI_API_KEY.")
    mode.add_argument("--engine", choices=("api", "local", "simulate"),
                      help="Select paid API review, installed local weights or simulation.")
    parser.add_argument("--api-mode", choices=MODES,
                        help="Use this paid provider for all review roles unless explicitly overridden.")
    parser.add_argument("--agent-api", nargs=2, metavar=("ROLE", "MODE"), action="append", default=[],
                        help="With --api-mode, route Intake, Analyst, VP or Critic separately. Repeat per role.")
    choice = parser.add_mutually_exclusive_group()
    choice.add_argument("--model", choices=MODELS, help="Require the selected installed local model.")
    choice.add_argument("--weights", type=Path, help="Trusted custom GGUF for local inference.")
    parser.add_argument("--no-cache", action="store_true", help="Decode every agent request independently.")
    parser.add_argument("--stats", action="store_true", help="Print a separate inference summary to stderr.")
    parser.add_argument("--device", choices=("auto", "gpu", "cpu", "cuda", "metal"), default="auto")
    parser.add_argument("--prompt-format", choices=("auto", "chatml", "completion"), default="auto",
                        help="Override GGUF metadata for an instruction or base model.")
    args = parser.parse_args()
    if not 1 <= args.voice_port <= 65535:
        parser.error("Choose a voice port between 1 and 65535.")
    if args.agent_api and not args.api_mode:
        parser.error("--agent-api requires an explicit --api-mode.")
    if args.offline:
        if args.voice or args.api_mode:
            parser.error("--offline cannot use --voice or --api-mode. Both require network access.")
        args.engine = "simulate"
    elif args.engine is None:
        if args.api_mode:
            args.engine = "api"
        elif args.model or args.weights or args.device != "auto":
            args.engine = "local"
        else:
            args.engine = "simulate"
    if args.api_mode and args.engine != "api":
        parser.error("--api-mode requires the API engine.")
    if args.engine == "api" and (args.model or args.weights or args.device != "auto" or args.prompt_format != "auto"):
        parser.error("API review cannot use a local model, prompt format or device.")
    if args.engine == "simulate" and (args.model or args.weights or args.device not in ("auto", "cpu")
                                      or args.prompt_format != "auto"):
        parser.error("Simulation cannot use model weights, a prompt format or the GPU.")
    folder = args.invoice_path.parent if args.invoice_path else args.folder
    if not folder.is_dir() or (args.invoice_path and not args.invoice_path.is_file()):
        parser.error("Select an existing folder or invoice file.")
    if (args.report.suffix.lower() != ".html" or args.report.resolve() == args.database.resolve()
            or (not args.invoice_path and folder.resolve() in {args.report.resolve().parent, args.database.resolve().parent})
            or (args.invoice_path and args.invoice_path.resolve() in {args.database.resolve(), args.report.resolve()})
            or args.report.resolve() == (ROOT / "view.html").resolve()):
        parser.error("Use a separate output .html file and database outside the invoice folder.")
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.database.parent.mkdir(parents=True, exist_ok=True)
    try:
        if args.engine == "api":
            from api_engine import ApiModel
            backend = ApiModel(args.api_mode or "decisions", args.agent_api)
        else:
            backend = load_engine(args.engine, args.weights, args.device, args.prompt_format, args.model)
    except (ValueError, OSError, ImportError, RuntimeError) as exc:
        parser.error(str(exc))
    if not isinstance(backend, Simulation):
        backend.cache_enabled = not args.no_cache
    if args.voice:
        from voice import listen
    with listen(args.voice_port) if args.voice else nullcontext() as server:
        run_review(args, folder, backend, server)


def run_review(args, folder, backend, server):
    try:
        cases = audit(folder, args.database, focus=args.invoice_path.name if args.invoice_path else None,
                      backend=backend, exclude={args.report.resolve(), args.database.resolve()})
    except sqlite3.DatabaseError as exc:
        raise SystemExit(f"Could not read or update the SQLite ledger. {exc}") from None
    write_report(args.report, render(cases))
    for c in cases:
        print(json.dumps({**{k: v for k, v in c.items() if k != "docs"},
                          "sources": [d["file"] for d in c["docs"]],
                          "currency": None if c.get("disputed") else c["docs"][0]["currency"],
                          "stated": None if c.get("disputed") else c["docs"][0]["total"]}))
    if args.stats:
        print(json.dumps(dict(engine=backend.label, device=getattr(backend, "device", "none"),
                              generations=getattr(backend, "calls", 0), reused=getattr(backend, "hits", 0),
                              pages=getattr(getattr(backend, "read_page", None), "calls", 0), invoices=len(cases),
                              **(backend.stats() if args.engine == "api" else {}))), file=sys.stderr)
    if args.voice:
        from voice import serve
        serve(server, render(cases, voice=True))


if __name__ == "__main__":
    main()
