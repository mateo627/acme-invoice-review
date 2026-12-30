# Review an invoice from source to receipt

Acme's case describes $2 million in annual losses, a 30% error rate and
five-day delays. The prototype tests whether a reviewer can isolate the
bills that need attention and explain each decision. It cannot measure
annual savings from a set of 16 invoices.

## A short walkthrough

Run the [offline workflow](README.md#run-the-offline-agents) and open `index.html`.
Select a supplier or search by invoice number. All five examples work offline.
On a small screen, open the invoice list before searching.

| Invoice | What to inspect | Outcome |
| --- | --- | --- |
| INV-1011 | Open Sources. The text and PDF both bill $3,000. Compare both sources in Review steps. Local vision mode also checks the visible ID. Open Mock payments and follow the receipt back to the invoice. | One receipt |
| INV-1013 | Compare $22,562.80 billed with $22,512.80 calculated. Inspect quantities under Checks. | Rejected |
| INV-1004 | Compare the original with revision R1. The amendment changes the amount to $5,940. | Held for review |
| INV-1012 | The two copies agree after the same four text corrections. Check the original amount and date before trusting that agreement. | Held for review |
| INV-1014 | Expand Review steps. The arithmetic passes, then the VP asks for review of a €4,125 obligation. | Held in EUR |

The [mobile review](evidence/agents-390.png) and
[payment register](evidence/payments-1344.png) show the optional Liquid run.
Compare the outcome and amount across engines. Receipt IDs can differ
between fresh ledgers because the decision record includes the engine and tools.

## How a decision is made

1. [Read the sources](reader.py). Preserve the raw source and extracted
   fields. Normalize product names and revision identifiers. Record
   corrections for the reviewer. An incomplete batch stops before
   settlement. In focused mode, a malformed text sibling with a provably
   distinct invoice number can be skipped and appears in the log.
2. [Reconcile the evidence](reconcile.py). A fresh database starts with
   WidgetA 15, WidgetB 10, GadgetX 5 and FakeItem 0. Existing tables retain
   their rows and stock levels. A database with other tables must supply
   an inventory table with item and stock columns. Check aggregate demand for each
   product within each invoice. The case treats stock as a fixed reference
   snapshot. Approvals do not reserve or deplete stock for other bills.
3. [Request checks and challenge the decision](agents.py). Intake inspects
   fields or compares sources. The analyst selects a stock, math or policy
   tool. The VP receives these observations and a structured validation
   summary. When the proposal is disputed or needs review, a critic calls
   a second tool and the analyst reassesses. The stricter recommendation
   survives. The report shows each call and its result.
4. [Enforce the policy](workflow.py). Recalculate the lines, check the
   inventory and active copies again, then inspect ledger history. A hard
   validation failure takes precedence over a hold. Revisions, unresolved
   corrections, non-USD bills and totals above $10,000 require review.
   A model objection alone can pause a clean bill. A fresh review of the
   identical source and stock can resolve that objection. A changed bill
   or unresolved policy exception remains on hold.
5. Record the decision and call `mock_payment` only after approval.
   The ledger requires a positive USD amount within the threshold and a
   matching approved decision. Each supplier and invoice key can have only
   one receipt. A second representation returns the original reference.
   A rollback undoes the whole batch if a write fails.

If active copies disagree, the CLI returns null for the shared total, currency,
calculation and variance. Each entry in `disputed` carries the file's own
amounts, checks and stock. SQLite stores zero payable cents and the marker
`DISPUTED` on the rejected decision. The original claims remain in its review.

On a rerun, `approval.reference` identifies the current decision. A reused
receipt keeps the original approval in `payment.decision`. If the current
decision blocks or holds payment, `payment` stays null and any historical
receipts appear in `prior_payments`. A focused report includes only receipts
for that invoice. Restoring stock does not automatically clear a prior rejection.

The [offline adapter](reasoning.py) scripts the tool choices and votes by
default. The same workflow supports an optional local model.
Each case owns its route and findings. Intake and analysis run in stages
before the VP considers each proposal. A disputed proposal gets at most
one extra check and a reassessment. The analyst can withdraw a proposal
to pay, but cannot lift a VP veto in that pass. Python generates the audit
explanations from tool results and policy. Matching prompts may reuse a response
within the batch. No source document, stock lookup, decision or receipt
is cached. The application restricts each response to available tools or decisions. The model cannot supply SQL, set a price, override a
limit or select the payee. Long tool observations are shortened for the
model. The full findings remain in the local record. The model replay scores source routing,
validation, first votes and final decisions separately. With VL enabled,
the [page reader](vision.py) checks the first page of each text-bearing PDF
from a rendered image. Its only output is a sequence of digits. A disagreement
requires manual review. The [vision replay](replay_vision.py) covers a
visible and an obscured number with identical underlying text.

## Recovery and operating limits

- A real model reads an in-memory snapshot. The application opens the
  write transaction only after inference. If a competing connection has
  committed a change, the review stops. The file list and source digests are
  rechecked just before the transaction commits. Changed evidence rolls
  back all decisions and receipts in that batch. Place completed files in
  the input folder before a run. The filesystem and SQLite cannot share
  an atomic lock.
- Each report is a snapshot of one run. If the report file is locked after
  commit, close the file and rerun with the same database. A fresh database
  is a separate simulation with its own receipt history.
- The optional local vision check compares the digits of the first visible invoice number.
  It cannot verify all page contents. Image-only scans still require OCR.
  Ambiguous dates and conflicting tax lines may require manual review.
  Prefer UTF-8 or UTF-16 with a byte order mark. Windows-1252 detection
  is heuristic. Free-text
  payment warnings and supplier-name matching are heuristics. Production
  controls would need trusted supplier identifiers, out-of-band verification
  of new banking details, and an authenticated sign-off workflow.
- The prototype reads a local folder. It does not access an inbox, release
  held bills from the browser, convert currencies or send payment orders.

A pilot should compare reviewer minutes, exception resolution time,
duplicate attempts and incorrectly released bills against a manually
reviewed baseline. The receipts here describe a simulation only.

## Optional live demo

Once you have checked the decisions offline, you can [try the live demo](README.md#optional-live-demo)
on your computer. Voice can explain a selected record. For [API review](README.md#optional-api-review),
one OpenAI key covers all four roles. The [router](api_engine.py) also accepts
explicit provider assignments per role. The same local checks govern every
simulated payment.
