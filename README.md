# ar-exception-agent

Order-to-cash exception handling: remittance parsing, invoice matching, short-pay, overpay, dispute and duplicate detection, human review for uncertain cases.

The split that matters: money maths is deterministic code, never model-guessed. A model can read the messy email, but it only proposes an extraction. That proposal has to survive schema validation and evidence grounding before any amount reaches the matching core, and the core's decision is what applies cash.

## Extraction boundary

`src/extraction.py` is the contract for a model extractor. There is no model call in this repo: `EXTRACTION_SCHEMA` is the structured-output schema to hand a model, and `validate_extraction` is what its answer has to survive.

- Strict schema: exact keys and types, amounts as decimal strings (a JSON float has already lost the exact value)
- Evidence grounding: each payment quotes the remittance verbatim, the quote must appear in the source text, name the invoice, and contain the claimed amount and currency, so an amount cannot be invented or lifted from another invoice's line
- Atomic: one invalid payment rejects the whole payload and applies nothing
- Confidence capping: the extractor's confidence caps the result, so an unsure extraction can match but cannot auto-apply, and is not fingerprinted as applied either
- Deterministic overrides: dispute wording in the evidence forces disputed even if the model missed it, and evidence that only states an amount due or a future payment is not treated as cash received
- Validation errors name fields, never values, because the payload can carry customer text

`examples/extraction.json` shows the shape. Regex extraction (`triage`) and validated model extraction (`triage_extraction`, `Ledger.apply_extraction`) share the one decision path, `classify_payment`, so the money rules cannot drift between them.

## Features

- Per-invoice remittance segmentation, including dispute text written before the first invoice reference
- Classification: matched, short paid, overpaid, disputed, duplicate, human review
- `Decimal` money handling end to end, capped write-off tolerance
- Currency on every invoice and every parsed amount: a payment in the wrong currency goes to human review, never auto-closes
- Early-payment discount terms worked out on the original invoice amount, including late-discount detection
- Word-boundary keyword matching, so "undisputed" is not a dispute and "vat" does not fire inside "private"
- Deduction taxonomy: damaged goods, quantity, pricing, duplicate charge, missing PO, tax, discount, rebate
- Ledger that auto-applies only matched payments; short, overpaid, unknown-invoice and currency-mismatch cash is held unallocated by currency with the balance left open
- Duplicate fingerprinting recorded only for payments actually applied, so a disputed remittance cannot block the later clean payment
- Audit trail with segment and evidence hashes, never raw email text
- Customer next-step drafts for short-pay and dispute cases

## Evaluation

25 labelled cases in `examples/cases.jsonl`, carrying 27 invoice expectations (multi-invoice cases carry more than one). The gate fails on any false auto-close.

Current run: 27/27 expectations correct, 0 false auto-closes, 33% automation rate. The cases are synthetic and written against the shapes the parser handles, so that number is a regression gate, not a claim about real remittances. The extraction boundary is covered by tests rather than labelled cases, since there is no model in the loop to evaluate.

## Usage

```bash
pip install .
ar-exception
ar-exception-eval examples/cases.jsonl
python3 src/ar_agent.py
PYTHONPATH=src python3 -m evaluate examples/cases.jsonl
PYTHONPATH=src python3 -m pytest -q
```

## Design

Money calculations are deterministic. Decisions carry confidence, reason codes and an audit trail. Only matched payments at or above the policy confidence floor auto-apply; everything else keeps the balance open for a human.

## Limitations

Regex extraction only handles the remittance shapes in the eval set. Confidence values are policy heuristics, not calibrated probabilities. The ledger is an in-memory model, not a posting integration.
