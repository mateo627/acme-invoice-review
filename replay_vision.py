"""Replay a visible PDF and an obscured copy with identical machine-readable text."""
import argparse
import json
from pathlib import Path
import subprocess
import sys
import tempfile

from pypdf import PdfReader, PdfWriter
from pypdf.generic import DecodedStreamObject, NameObject

from main import ROOT, SAMPLES
from replay_model import OFFLINE


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--device", choices=["auto", "cpu", "gpu", "cuda", "metal"], default="auto")
    args = parser.parse_args()
    folder = ROOT / "artifacts"
    folder.mkdir(exist_ok=True)
    results = {}
    with tempfile.TemporaryDirectory(dir=folder) as temp:
        work = Path(temp)
        source = SAMPLES / "invoice_1011.pdf"
        page = PdfReader(source).pages[0]
        original = page.extract_text()
        # Opaque rectangle over the visible number. The text layer remains untouched.
        stream = DecodedStreamObject()
        stream.set_data(page.get_contents().get_data() + b"\nq 1 g 150 750 170 26 re f Q\n")
        page[NameObject("/Contents")] = stream
        writer = PdfWriter()
        writer.add_page(page)
        hidden = work / "obscured.pdf"
        writer.write(hidden)
        assert PdfReader(hidden).pages[0].extract_text() == original
        for name, pdf in [("visible", source), ("obscured", hidden)]:
            sub = work / name
            sub.mkdir()
            (sub / "document.pdf").write_bytes(pdf.read_bytes())
            cmd = [sys.executable, "-B", "-c", OFFLINE, str(ROOT/"main.py"), "--model", "lfm3-vl",
                   "--device", args.device, "--folder", str(sub), "--report", str(work/(name+".html")),
                   "--database", str(work/(name+".db"))]
            run = subprocess.run(cmd, cwd=ROOT, capture_output=True, timeout=300)
            if run.returncode:
                raise RuntimeError(run.stderr.decode(errors="replace")[-1500:])
            case = json.loads(run.stdout)
            reading, = [e["facts"] for e in case["approval"]["handoffs"] if e["tool"] == "read_page"]
            results[name] = dict(invoice=case["id"], matched=reading["match"], page=reading["page"],
                                 decision=case["approval"]["outcome"], receipt=bool(case["payment"]),
                                 flags=[i["code"] for i in case["issues"]])
    print(results)
    (folder/"vision.json").write_text(json.dumps(results, indent=2)+"\n", encoding="utf-8")
    assert results["visible"]["matched"] and results["visible"]["receipt"]
    assert not results["obscured"]["matched"] and not results["obscured"]["receipt"]
    assert results["obscured"]["decision"] == "held" and "visual_id_mismatch" in results["obscured"]["flags"]


if __name__ == "__main__":
    main()
