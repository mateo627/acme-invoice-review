# Acme invoice review

Acme receives the same $3,000 invoice by PDF and text. Should it pay twice?
Open INV-1011 and compare both sources, the calculation and the single
mock receipt. Then open INV-1013. Its two copies agree with each other, but
the supplier billed $50 more than the lines support and requested more
stock than Acme has.

This local accounts payable prototype reads the [Galatiq case files](https://github.com/galatiq-ai/galatiq-case-invoices),
checks inventory in SQLite and runs a simulated VP approval process.
All payments are local records. There is no bank connection.

![Review of a single invoice with two matching sources and one simulated receipt](evidence/review-1344.png)

## Run the offline agents

Use 64-bit Python 3.12. Create a fresh environment with `python -m venv .venv`
on Windows or `python3 -m venv .venv` on macOS and Linux. Activate it with
`.\.venv\Scripts\Activate.ps1` in PowerShell or `source .venv/bin/activate`
in a Unix shell.

Install **one** runtime. The portable build includes CPU inference on
Windows x64 and Linux x64/ARM64, and Metal on Apple silicon. Other
platforms may require a C++ compiler and CMake.

| Machine | Install command | Device |
| --- | --- | --- |
| CPU or Apple silicon | `python -m pip install -r requirements-local.txt` | `auto`, `cpu` or `metal` |
| Windows x64 with a CUDA 13 driver | `python -m pip install -r requirements-cuda-windows.txt` | `cuda` |
| Linux x64 with glibc 2.35+ and a CUDA 12.8 compatible driver | `python -m pip install -r requirements-cuda-linux.txt` | `cuda` |

Install [Liquid LFM3-VL-2B](https://huggingface.co/LiquidAI/LFM3-VL-2B-GGUF)
once while online. The installer verifies the Q4_K_M model and its Q8_0
vision encoder against pinned SHA-256 digests. The review runs locally.

```sh
python setup_model.py --model lfm3-vl
python main.py --model lfm3-vl --device auto --stats
```

Use `--device cuda` or `--device metal` to require a specific accelerator.
The default `auto` uses an available accelerator or CPU. Use `python gpu_runtime.py`
to see what the loaded runtime can access.

Open `index.html` in a browser. In **Review steps**, check the engine,
evidence requests, recommendations and final result. **Mock payments**
lists receipts for this report. Save a receipt or download a decision
record to inspect the JSON. Amounts in structured output are integer cents.

To explore the workflow without a model download, install only
`requirements.txt` and run the explicit simulation. It makes scripted
tool selections and identifies itself in the report.

```sh
python -m pip install -r requirements.txt
python main.py --engine simulate
python main.py --invoice_path=data/invoices/invoice_1001.txt
python main.py --invoice_path=data/invoices/invoice_1011.pdf --report single.html
```

The default engine prefers an installed VL model, then Qwen, and uses
simulation when the default weights or inference package are missing.
Explicit `--model`, `--weights` and `--engine local` requests require real
inference. For text-only runs, install and select `--model lfm3` (1.7B)
or `--model qwen` (Qwen2.5 1.5B Instruct) with the same pair of commands.
For a trusted custom GGUF, use `--weights path/to/model.gguf` and select
`--prompt-format completion` or `--prompt-format chatml` if needed.

## What happens to the batch

The 20 supplied files resolve to 16 invoices. Five approvals result in
**$24,435 in simulated receipts**. Eight rejected bills require correction.
Three go on hold for an amendment, an OCR correction and a currency review.
The first place to look is the [operator walkthrough](REVIEW.md).

- The reader extracts TXT, CSV, JSON, XML and text-bearing PDF documents.
  VL also compares digits in the first page image with the parsed ID.
  A mismatch or unreadable number adds a hold. A match grants no authority.
  An image without an extractable text layer still stops the batch.
  A focused run checks sibling copies before acting on just the selected bill.
- Intake and analysis agents choose source and validation tools. The VP
  evaluates their findings. A disputed recommendation goes to a critic,
  then back to the analyst for another pass.
- Independent checks enforce line math, stock, duplicate protection,
  currency and the $10,000 approval limit. A model can stop a release.
  It cannot authorize an exception or call the payment function.
- SQLite commits decisions and simulated receipts together. Repeating
  a payment against the same database returns the original receipt.

Each run writes one JSON object per invoice to standard output. Use
`--folder` for an input directory, `--database` for the ledger and `--report`
for the HTML snapshot. Keep output files outside the input directory.
Treat both the report and ledger as sensitive when using your own documents.

## Reproduce the checks

Run these commands from the repository root. Each replay writes evidence
under `artifacts/` and uses a separate ledger from the demo.

```sh
python replay_workflow.py
python replay_exceptions.py
python replay_guards.py
python replay_handoffs.py
python replay_model.py --model lfm3-vl --device auto
python replay_vision.py --device auto
npm install --no-save --package-lock=false playwright
npx playwright install chromium
node verify.cjs
```

For the browser replay with a real model, set `REVIEW_MODEL=lfm3-vl`
in the environment. Add `--gpu` for an accelerator. Playwright uses Edge on
Windows and Chromium elsewhere, blocks outbound requests and simulates
the voice transport. Set `PYTHON` to the activated interpreter if needed.

To compare identical model requests on 160 synthetic invoices across five
recurring patterns, run both commands on the same machine.

```sh
python replay_batch.py --model lfm3-vl --no-cache
python replay_batch.py --model lfm3-vl --compare artifacts/lfm3-vl-batch-uncached.json
```

The [batch measurements](evidence/throughput.json) separate startup from
review time. On an RTX 4080 SUPER this workload needed 10 model decodes
for 544 routing and voting requests. All 160 routes and recommendations
matched the uncached run. Cache hits require the same role, prompt and allowed outputs.
Every invoice runs its own tools and ledger checks. More varied inputs
will produce fewer hits. The cache is discarded after each batch.

Inspect the [CLI results](evidence/workflow.json), [input variations](evidence/exception-replay.json),
[scripted safety checks](evidence/guards.json), [GPU decisions](evidence/lfm3-vl-replay.json),
[page checks](evidence/vision.json), [handoff checks](evidence/handoffs.json)
and [browser run](evidence/replay.json). The model replay scores the first
recommendation separately from the final policy decision. Its synthetic
controls exercise a narrow policy, so the score does not establish
accuracy on unseen supplier documents.

## Optional voice walkthrough

For a live read-only explanation, set `OPENAI_API_KEY` in the server
environment and run `python main.py --engine local --voice`. Open
`http://127.0.0.1:8765/`, select an invoice, then choose **Voice** and
**Start voice**. If that port is busy, pass `--voice-port 8767` and use
the local address printed by the application. Ask why the bill was held. The optional GPT Live 1.2
connection requires network access, microphone permission and a funded API
project. It can incur charges. Audio and selected review facts are shared
with OpenAI during a call. Use the synthetic samples for this demo.

Voice is off by default. The browser receives no long-lived key. The
voice guide has no ability to change approvals or issue payments.
