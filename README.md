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

Use 64-bit Python 3.12 from the repository root. Once the single PDF
dependency is installed, the entire sample runs offline. You don't need
a key, GPU, model download or Node installation.

| Platform | Create environment | Activate |
| --- | --- | --- |
| Windows PowerShell | `py -3.12 -m venv .venv` | `.\.venv\Scripts\Activate.ps1` |
| macOS or Linux | `python3 -m venv .venv` | `source .venv/bin/activate` |

```sh
python -m pip install -r requirements.txt
python main.py
```

Open `index.html` in your browser. Select INV-1011 and open **Review steps**
to see the engine, tool results and final decision. **Mock payments** lists
the receipts. You can download each receipt and decision as JSON.

| Review mode | Command | What runs |
| --- | --- | --- |
| Offline (default) | `python main.py --offline` | Scripted agent choices, no credentials or network |
| OpenAI | `python main.py --api --stats` | Paid model calls with your project key |
| OpenAI with voice | `python main.py --api --stats --voice` | Paid review plus optional spoken questions |

Saving a key never changes the default. Both review modes run the same
Python tools, SQLite checks, approval rules and mock ledger locally.
Switch modes using the same database to preserve receipts. The original
`--engine simulate` and `--engine api` options still work.

For one invoice, run `python main.py --invoice_path=data/invoices/invoice_1011.pdf`.
Keep invoices in a dedicated folder. The reviewer checks neighboring files
for copies and revisions before processing the selected bill. An unrelated
file that could conceal a duplicate can stop the review.

## Start the API demo

Set `OPENAI_API_KEY` in your environment or create the ignored file
`.env.local` beside `main.py` with one line, `OPENAI_API_KEY=your-project-key`.
Replace the placeholder locally. The environment takes precedence. Keep
your key out of Git, browser forms and command arguments.

```sh
python main.py --api --stats --voice
```

Open [the review](http://127.0.0.1:8765/) at the address printed by
the CLI. Select INV-1013, choose **Voice**, then **Start voice**. Ask
“How much did the supplier overcharge?” Check the answer against the $50
difference in the report. The mic needs browser permission. Stop the
server with Ctrl+C. Omit `--voice` to generate just `index.html` and the
JSON lines. With `--voice` alone, review is simulated and starting a voice
call uses the API. The explicit `--offline` option forbids voice and API calls.

### Which model does what?

- The [Decisions API](https://developers.openai.com/api/docs/guides/decisions)
  uses GPT-6 Luna for intake, validation routing, the VP recommendation,
  critique and reassessment. It receives application-defined flags and
  compact findings. Supplier names, invoice files, line items, amounts
  and the SQLite database stay out of the reasoning requests.
- [GPT Live 1.2](https://developers.openai.com/api/docs/models/gpt-live-1.2)
  answers spoken questions about the selected result. Starting a call
  shares microphone audio and selected review facts, including supplier
  and amounts. It can neither change the decision nor initiate a payment.
- The API path requires a valid response for each distinct request.
  Missing keys, refusals, timeouts and invalid choices stop the batch before
  payment. There is no automatic retry or switch to a local model. Check
  provider usage before rerunning. Use the same database to preserve receipts.

Agent results go to stdout. With `--stats`, stderr also reports the returned
model IDs, requests by role, latencies, token usage and within-run reuse.
The [walkthrough](REVIEW.md) explains the single allowed critique round.
[Live run evidence](evidence/api-voice.json) covers matching Windows and
Linux decisions plus a Windows browser call with synthetic speech. It
does not test a physical microphone.

### Compare API choices

The [live comparison](evidence/api-comparison.json) used three Windows runs
in rotating order. Each timed run started a new process and ledger. Times
include the review and HTML generation. Voice is separate. Both Responses
profiles used structured outputs and reasoning effort `none`.

| API mode | Model | Median for 16 invoices | First votes, 91 distinct cases |
| --- | --- | ---: | ---: |
| `decisions` (API default) | GPT-6 Luna | 8.48 s | 91/91 |
| `nano` (Responses) | GPT-5.4 nano | 20.79 s | 91/91 |
| `luna` (Responses) | GPT-6 Luna | 21.45 s | 91/91 |

These timings predate the critic's check for shared text corrections.
Each timed batch made 24 calls and reused 30 identical choices. The
current [loopback replay](evidence/api-replay.json) measures the updated
request count with scripted replies. Live choices and latency can vary.

An early Decisions run chose recalculation for eight stock checks. Specifying the
two boolean routing conditions fixed these choices on the sample. All
three configurations then matched the expected tools, first votes and
final outcomes on the 16 samples and 75 additional synthetic cases. The
sample and controls test a narrow policy. They cannot establish accuracy
on new suppliers.

Specifying `--api-mode` also opts in to paid review. Choose `decisions`
for the default API profile, or `nano` or `luna` for the Responses API.
To reproduce the complete comparison with paid calls on the sample set,
run `python compare_api.py --live --rounds 3 --controls`.

## Optional local models

For optional **local model** experiments in a separate environment,
install one runtime. The portable build includes CPU inference on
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

The `--model` and `--weights` switches explicitly select local inference.
For text-only runs, install and select `--model lfm3` (1.7B)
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

Each run writes one JSON object per invoice to standard output. Amounts
in structured output are integer cents. Use
`--folder` for an input directory, `--database` for the ledger and `--report`
for the HTML snapshot. Keep output files outside the input directory.
Treat both the report and ledger as sensitive when using your own documents.

## Reproduce the checks

These six replays only require the basic installation. They use temporary
ledgers and write evidence under `artifacts/`. The API replay switches
between offline and simulated provider responses on a shared ledger,
verifies the receipt IDs and checks that credentials alone trigger no calls.

```sh
python replay_api.py
python replay_voice.py
python replay_workflow.py
python replay_exceptions.py
python replay_guards.py
python replay_handoffs.py
```

With the [optional local models](#optional-local-models) installed, run
the model and vision checks separately.

```sh
python replay_model.py --model lfm3-vl --device auto
python replay_vision.py --device auto
```

For the browser replay, install Node.js and run the following commands.

```sh
npm install --no-save --package-lock=false playwright@1.66.1
npx playwright install chromium
node verify.cjs
```

The [API](evidence/api-replay.json) and [voice HTTP](evidence/voice-http.json)
replays use local fixtures and never spend API credit. The browser replay
simulates media and covers three screen widths. For the browser replay with a local model, set `REVIEW_MODEL=lfm3-vl`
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

## Troubleshooting

If port 8765 is busy, add `--voice-port 8767` and use the printed address.
The voice service listens only on 127.0.0.1. A saved HTML file offers a
read-only report with the microphone disabled. An active call can incur
additional charges. An interrupted connection may leave usage unconfirmed.
Check the provider dashboard before reconnecting.

On macOS, if the Python installer asks you to run Install Certificates,
complete that step before using the API. Keep TLS verification enabled.
