# ar-exception-agent

Order-to-cash exception handling: remittance parsing, invoice matching, short-pay, overpay, dispute and duplicate detection, human review for uncertain cases.

Extraction is regex, not a model and not an agent: there is no model, tool loop or schema-validated extractor in this repo. The deterministic matching core is the point. A production extractor would need validation before any extracted amount reached it.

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
- Audit trail with segment hashes, never raw email text
- Customer next-step drafts for short-pay and dispute cases

## Evaluation

25 labelled cases in `examples/cases.jsonl`, carrying 27 invoice expectations (multi-invoice cases carry more than one). The gate fails on any false auto-close.

Current run: 27/27 expectations correct, 0 false auto-closes, 33% automation rate.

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
