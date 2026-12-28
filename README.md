# ar-exception-agent

Order-to-cash exception handling: remittance parsing, invoice matching, short-pay, overpay, dispute and duplicate detection, human review for uncertain cases.

## Features

- Per-invoice remittance segmentation
- Classification: matched, short paid, overpaid, disputed, duplicate, human review
- `Decimal` money handling, capped write-off tolerance
- Early-payment discount terms, including late-discount detection
- Deduction taxonomy: damaged goods, quantity, pricing, duplicate charge, missing PO, tax, discount, rebate
- Ledger with partial payments, unallocated overpayments and duplicate remittance fingerprinting
- Customer next-step drafts for short-pay and dispute cases

## Evaluation

22 labelled cases in `examples/cases.jsonl`. Gate fails on any false auto-close.

Current run: 22/22 correct, 0 false auto-closes, 27% automation rate.

## Usage

```bash
python3 src/ar_agent.py
PYTHONPATH=src python3 -m evaluate examples/cases.jsonl
PYTHONPATH=src python3 -m pytest -q
```

## Design

Money calculations are deterministic. Extraction sits behind a schema. Decisions carry confidence, reason codes and an audit trail.
