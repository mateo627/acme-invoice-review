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

Use Python 3.12 in a fresh virtual environment. Install dependencies and
download the public model once while online. The application runs offline
after setup. It never downloads model weights on startup.

```sh
python -m venv .venv
# Activate with .venv\Scripts\Activate.ps1 on Windows or source .venv/bin/activate on Unix.
python -m pip install -r requirements-local.txt
python setup_model.py
python main.py --engine local
```

The portable install may need a C++ toolchain. For an NVIDIA GPU on
64-bit Windows with a CUDA 13 compatible driver, use this setup in a
separate Python 3.12 environment. The pinned wheel and runtime packages
work without a system-wide CUDA Toolkit on the tested machine.

```powershell
py -3.12 -m venv .gpu
.\.gpu\Scripts\Activate.ps1
python -m pip install -r requirements-cuda-windows.txt
python setup_model.py
python main.py --engine local --device gpu
```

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

The default `auto` engine uses the public model when its file and runtime
are available. Otherwise it uses simulation. `--engine local` requires a
real model. The public default is Qwen2.5-1.5B-Instruct Q4_K_M, verified
against a pinned SHA-256 digest. Use `--weights path/to/model.gguf` for a
trusted compatible local GGUF and `--prompt-format chatml` or
`--prompt-format completion` to override automatic selection.

## What happens to the batch

The 20 supplied files resolve to 16 invoices. Five approvals result in
**$24,435 in simulated receipts**. Eight rejected bills require correction.
Three go on hold for an amendment, an OCR correction and a currency review.
The first place to look is the [operator walkthrough](REVIEW.md).

- The reader extracts TXT, CSV, JSON, XML and text-bearing PDF documents.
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
python replay_model.py --device gpu
npm install --no-save --package-lock=false playwright
npx playwright install chromium
node verify.cjs --gpu
```

For a CPU build, choose `--device cpu` on the model replay. For the
scripted browser run, omit `--gpu`. The browser replay uses Edge on Windows
and Chromium elsewhere. It blocks outbound web traffic and simulates the
voice transport. Use the same activated Python environment for Node.

Inspect the [CLI results](evidence/workflow.json), [input variations](evidence/exception-replay.json),
[scripted safety checks](evidence/guards.json), [GPU decisions](evidence/model-replay.json)
and [browser run](evidence/replay.json). The model replay scores the first
recommendation separately from the final policy decision. Its synthetic
controls exercise a narrow policy, so the score does not establish
accuracy on unseen supplier documents.

## Optional voice walkthrough

For a live read-only explanation, set `OPENAI_API_KEY` in the server
environment and run `python main.py --engine local --voice`. Open
`http://127.0.0.1:8765/`, select an invoice, then choose **Voice** and
**Start voice**. Ask why the bill was held. The optional GPT Live 1.2
connection requires network access, microphone permission and a funded API
project. It can incur charges. Audio and selected review facts are shared
with OpenAI during a call. Use the synthetic samples for this demo.

Voice is off by default. The browser receives no long-lived key. The
voice guide has no ability to change approvals or issue payments.
