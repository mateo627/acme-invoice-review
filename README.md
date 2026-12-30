# Acme invoice review

**The complete [Galatiq case](https://github.com/galatiq-ai/galatiq-case-invoices) runs offline.**
Acme receives the same $3,000 invoice as a PDF and a text file. The workflow
reconciles the copies, checks the order against inventory and issues one mock
receipt. You can inspect every step without an API key or network connection.

The 20 supplied files represent 16 invoices. The offline run approves five
for **$24,435 in simulated payments**, rejects eight and holds three for
review. All decisions and receipts stay in a local SQLite database.
There is no bank connection.

## Run the offline agents

[Download the repository](https://github.com/mateo627/acme-invoice-review/archive/refs/heads/main.zip)
and unpack it, or clone it with Git. Use 64-bit Python 3.11 or newer.
CI uses 3.12. The offline review also runs on Windows with 3.14.
On macOS or Linux, check `python3 --version` first. If it points to an older
installation, use a newer interpreter such as `python3.12` to create the
environment from the repository root.

| Platform | Create environment | Activate |
| --- | --- | --- |
| Windows PowerShell | `py -3.12 -m venv .venv` | `.\.venv\Scripts\Activate.ps1` |
| macOS or Linux | `python3 -m venv .venv` | `source .venv/bin/activate` |

```sh
python -m pip install -r requirements.txt
python main.py
```

The first command installs `pypdf`. Once installed, you can disconnect
from the internet. The second command runs the full workflow. Use
`python main.py --offline` for the same review with online options
explicitly disabled. A saved API key never changes the default.

Open `index.html` in your browser. In **Mock payments**, select INV-1011.
On **Decision**, choose **Save receipt**. Expand **Decision record**, choose
**Save decision record** and compare `receipt.reference` with the receipt's
`reference`. **Save payment register** exports all five payments together.

This screenshot uses the optional Liquid model. The default displays
**Local simulation**. Tool choices and receipt references can differ.

![Two matching sources and a single simulated receipt](evidence/review-1344.png)

## What to check

| Invoice | What the reviewer can verify |
| --- | --- |
| INV-1011 | Both copies bill $3,000. Rerun the batch and the receipt ID stays the same. |
| INV-1013 | Both copies agree, yet the supplier billed $50 more than the lines support and exceeded available stock. The ledger records a rejection. |
| INV-1012 | Both copies share four text corrections. The critic flags the changes and the bill stays on hold. |

For a focused review, run `python main.py --invoice_path=data/invoices/invoice_1011.pdf`.
The reviewer checks related copies in the same folder before acting on
one invoice. Keep unrelated files elsewhere. An unreadable file that might
conceal a duplicate can stop the review. Run `python main.py` again to
restore the full report.

## How the offline workflow works

The offline simulation scripts the agents' tool choices and votes. Python
executes the tools against the actual source files and SQLite records.

- **Intake** reads TXT, CSV, JSON, XML and text-bearing PDFs. It groups
  copies and revisions before review. Image-only scans still require OCR.
- **The analyst** sees the results of local arithmetic and stock checks
  and selects one tool for a closer look. A stock shortfall blocks payment
  even when the chosen tool checks pricing or policy.
- **The VP** applies approval rules, including extra scrutiny above $10,000.
  On a disputed proposal, **the critic** requests another check and the
  analyst reassesses it once. A veto cannot be waived in that pass.
- **The mock ledger** records the decision and pays only approved bills.
  SQLite commits the batch atomically. Keeping `inventory.db` preserves
  receipt history across runs.

The CLI writes one JSON object per invoice to standard output. Amounts
are integer cents. Use `--folder` for a dedicated input directory,
`--database` for the ledger and `--report` for the HTML snapshot.
Keep outputs outside the input folder. For the policy, limits and more
examples, see the [operator walkthrough](REVIEW.md).

An empty database gets the four sample products. If you supply an inventory
table, the review uses it as-is, even when it is empty. Missing products
block payment. When active copies disagree, the report shows the amounts
and stock checks for each file. The ledger rejects the disputed bill.

**Mock payments** includes earlier receipts for the invoices in the report.
A fresh review can reject or hold a previously paid bill. Its original receipt
remains available, and the review issues no additional payment.

## Verify the offline submission

Seven replays use the same basic installation and write evidence under
`artifacts/`. The API and voice checks use local fixtures. They need no
credentials and spend no credits.

```sh
python replay_workflow.py
python replay_inventory.py
python replay_exceptions.py
python replay_guards.py
python replay_handoffs.py
python replay_api.py
python replay_voice.py
```

See the [workflow results](evidence/workflow.json), [inventory checks](evidence/inventory.json),
[input variations](evidence/exception-replay.json),
[payment safeguards](evidence/guards.json), [agent handoffs](evidence/handoffs.json),
[mode switches](evidence/api-replay.json) and [voice checks](evidence/voice-http.json).

<details>
<summary>Optional local inference, GPU benchmarks and browser checks</summary>

### Optional local models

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

With the vision model, the reader also compares visible invoice digits on
the first page with the parsed ID. A discrepancy adds a hold. A match
cannot authorize payment.

With the optional local models installed, run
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
in the environment. Add `--gpu` for an accelerator. Playwright uses its
installed Chromium, blocks outbound requests and simulates the voice
transport. Set `BROWSER_CHANNEL=msedge` to use an installed Edge browser
instead. Set `PYTHON` to the activated interpreter if needed.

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
and [Liquid browser run](evidence/replay.json). The model replay scores the first
recommendation separately from the final policy decision. A correct final
decision can mask an imperfect intermediate choice. For example, on INV-1014
Liquid chose to recheck documents and proposed approval on reassessment.
The VP's hold and the local currency rule kept the bill unpaid. The synthetic
controls exercise a narrow policy, so the score does not establish
accuracy on unseen supplier documents.

</details>

## Optional API review

The offline submission above needs no credentials. To try model-driven
review, set **one** key in your environment or in the ignored `.env.local`
beside `main.py`. For example, put `OPENAI_API_KEY=your-project-key` there
and replace the placeholder locally. An environment variable takes
precedence. Keep keys out of Git, browser forms and command arguments.

With just an OpenAI key, this command runs all four roles. It starts
paid requests immediately and keeps the original offline report intact.

```sh
python main.py --api --stats --report artifacts/online.html
```

For a different provider, replace `--api` with one `--api-mode`, for
example `--api-mode grok`. All modes use the same Python installation
on Windows, macOS and Linux. No extra SDK or GPU is required.

| Mode | Model and API | Key |
| --- | --- | --- |
| `decisions` (default for `--api`) | [OpenAI Decisions](https://developers.openai.com/api/docs/guides/decisions), GPT-6 Luna | `OPENAI_API_KEY` |
| `luna`, `nano` | [OpenAI Responses](https://developers.openai.com/api/docs/guides/structured-outputs), GPT-6 Luna or GPT-5.4 nano | `OPENAI_API_KEY` |
| `grok` | [Grok 4.7](https://docs.grok.com/developers/models/grok-4.7), Responses | `XAI_API_KEY` |
| `gemini` | [Gemini 3.5 Flash-Lite](https://aistudio.google.com/docs/models/gemini-3.5-flash-lite), generateContent | `GEMINI_API_KEY` |
| `claude` | [Claude Haiku 5.5](https://platform.claude.com/docs/en/build-with-claude/structured-outputs), Messages | `ANTHROPIC_API_KEY` |
| `mistral` | [Mistral Small 4](https://docs.mistral.ai/models/mistral-small-4-0-26-03), Chat Completions | `MISTRAL_API_KEY` |
| `groq` | [Groq](https://console.groq.com/docs/structured-outputs), GPT-OSS 20B | `GROQ_API_KEY` |
| `deepseek` | [DeepSeek Flash](https://api-docs.deepseek.com/guides/json_mode/), Chat Completions | `DEEPSEEK_API_KEY` |
| `openrouter` | [OpenRouter](https://openrouter.ai/docs/guides/features/structured-outputs), GPT-OSS 20B | `OPENROUTER_API_KEY` |

### Route individual agents

One mode covers the full review unless you assign a role explicitly.
To use a second OpenAI model for the VP with the same key, run
`python main.py --api-mode decisions --agent-api VP nano --stats --report artifacts/routed.html`.
The following example uses four keys. Grok handles Intake. The Analyst
returns to Gemini if the Critic requests a second look.

```sh
python main.py --api-mode grok --agent-api Analyst gemini --agent-api VP claude --agent-api Critic openrouter --stats --report artifacts/routed.html
```

Each selected service receives its role instructions, allowed choices and
coded findings. Those findings can include earlier recommendations from
other roles. Source files, supplier names, line items, amounts and SQLite
stay local during review. OpenRouter also sends its requests to a model
host. This profile requires parameter support and disables fallback routing.
Use sample data and check each provider's terms and charges before enabling it.

The router checks for all selected keys before the first request. A refusal,
an invalid action or an unavailable service stops the batch. There is no
automatic retry or provider substitution. Every action is checked locally.
Only the ledger can issue a simulated receipt. `--stats` lists the configured
routes and actual calls by role. The [provider replay](evidence/api-replay.json)
uses local fixtures for every route, including the four-provider example.
The [live check](evidence/api-voice.json) used OpenAI only.

## Optional live demo

With the time I had left, I added a voice demo so you can ask why a bill
was rejected and check the answer against the source. The offline review
is complete on its own. This extra runs on your computer and uses OpenAI
over the internet. Starting a call shares microphone audio and selected
invoice details with OpenAI.

Use the supplied samples and set `OPENAI_API_KEY` as described in
[Optional API review](#optional-api-review). Voice always uses OpenAI,
independently of the invoice review provider.

Use GPT Live 1.2 to ask questions about the simulated review.

```sh
python main.py --voice --report artifacts/live.html
```

Open [the local review](http://127.0.0.1:8765/) at the address printed
by the CLI. Select INV-1013, choose **Voice**, then **Start voice**.
Allow microphone access and ask “How much did the supplier overcharge?”
Compare the answer with the $50 difference on screen. Voice is read-only.
Stop the server with Ctrl+C.

To try live agent recommendations as well, restart with the API option.

```sh
python main.py --api --stats --voice --report artifacts/live.html
```

Both commands preserve the offline `index.html` and reuse the same mock
ledger. Omit `--voice` from the second command for API review alone.
API review starts paid requests immediately. Voice usage starts when
you initiate a call. The saved HTML snapshot cannot start a voice session.

<details>
<summary>Model choices, data sharing, prior live results and troubleshooting</summary>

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

### Compare OpenAI choices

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
three configurations then matched the expected intake and initial analyst
tools, first votes and final outcomes on 16 samples and 75 synthetic cases.
The comparison does not grade every critic action or raw reassessment. The
sample and controls test a narrow policy. They cannot establish accuracy
on new suppliers.

Specifying `--api-mode` also opts in to paid review. Choose `decisions`
for the default API profile, or `nano` or `luna` for the Responses API.
To reproduce the complete comparison with paid calls on the sample set,
run `python compare_api.py --live --rounds 3 --controls`.

The original `--engine simulate` and `--engine api` flags still work.
The `--offline` flag rejects API and voice options.

### Troubleshooting

If port 8765 is busy, add `--voice-port 8767` and use the printed address.
The voice service listens only on 127.0.0.1. A saved HTML file offers a
read-only report with the microphone disabled. An active call can incur
additional charges. An interrupted connection may leave usage unconfirmed.
Check the provider dashboard before reconnecting.

On macOS, if the Python installer asks you to run Install Certificates,
complete that step before using the API. Keep TLS verification enabled.

</details>
