# Review an invoice from source to receipt

Acme's case describes $2 million in annual losses, a 30% error rate and
five-day delays. The prototype tests whether a reviewer can isolate the
bills that need attention and explain each decision. It cannot measure
annual savings from a set of 16 invoices.

## A short walkthrough

Run the [local workflow](README.md#run-the-offline-agents) and open
`index.html`. Select a supplier from the list or search by invoice number.
On a small screen, open the invoice list before searching.

| Invoice | What to inspect | Outcome |
| --- | --- | --- |
| INV-1011 | Open Sources. The text and PDF both bill $3,000. Open Mock payments and follow the receipt back to the invoice. | One receipt |
| INV-1013 | Compare $22,562.80 billed with $22,512.80 calculated. Inspect quantities under Checks. | Rejected |
| INV-1004 | Compare the original with revision R1. The amendment changes the amount to $5,940. | Held for review |
| INV-1012 | A corrected character affects the extracted amount. Compare the two sources. | Held for review |
| INV-1014 | Expand Review steps. The arithmetic passes, then the VP asks for review of a €4,125 obligation. | Held in EUR |

[Open the mobile review](evidence/agents-390.png) or
[see the payment register](evidence/payments-1344.png).

## How a decision is made

1. [Read the sources](reader.py). Preserve the raw source and extracted
   fields. Normalize product names and revision identifiers. Record
   corrections for the reviewer. An incomplete batch stops before
   settlement. In focused mode, a malformed text sibling with a provably
   distinct invoice number can be skipped and appears in the log.
2. [Reconcile the evidence](reconcile.py). Seed SQLite with WidgetA 15,
   WidgetB 10, GadgetX 5 and FakeItem 0. Check aggregate demand for each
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

The [inference adapter](reasoning.py) runs one shared GGUF across separate
roles. Grammar constraints restrict each response to the available tool
names or decisions. The model cannot supply SQL, set a price, override a
limit or select the payee. Long tool observations are shortened for the
model. The full findings remain in the local record. The model replay
measures how well each recommendation follows structured evidence. It
does not measure the model's ability to read an unprocessed PDF.

## Recovery and operating limits

- A real model reads an in-memory snapshot. The application opens the
  write transaction only after inference. If a competing connection has
  committed a change, the review stops before writing a stale result.
- Each report is a snapshot of one run. If the report file is locked after
  commit, close the file and rerun with the same database. A fresh database
  is a separate simulation with its own receipt history.
- Image-only scans need an OCR service and a review queue. Free-text
  payment warnings and supplier-name matching are heuristics. Production
  controls would need trusted supplier identifiers, out-of-band verification
  of new banking details, and an authenticated sign-off workflow.
- The prototype reads a local folder. It does not access an inbox, release
  held bills from the browser, convert currencies or send payment orders.

A pilot should compare reviewer minutes, exception resolution time,
duplicate attempts and incorrectly released bills against a manually
reviewed baseline. The receipts here describe a simulation only.
