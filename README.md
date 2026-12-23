# ar-exception-agent

Prototype order-to-cash exception agent. Remittance email in, invoice match out, with short-pay, overpay and dispute handling and a human queue for anything uncertain.

## Why this shape

Clean payments are easy. The work in accounts receivable is exceptions: a deduction with no reason, a dispute buried in a thread, a payment against the wrong invoice. An agent that auto-closes those is worse than no agent.

So the split is strict. Money maths is deterministic code, never model-guessed. Extraction and drafting are where a model helps, behind a schema. Every decision carries a confidence and an audit reason. Low confidence goes to a human instead of guessing.

## What it does

- Parses invoice references and amounts from remittance text
- Classifies each invoice: matched, short-paid, overpaid, disputed, human review
- Drafts the customer next step for short-pay and dispute cases
- Never auto-closes a disputed or short-paid invoice

## Run it

```bash
python3 src/ar_agent.py
PYTHONPATH=src python3 -m pytest -q
```

## Design choices and tradeoffs

Regex extraction keeps the prototype honest and testable offline. Real remittances are messier, so the next step is a model extractor with schema validation feeding the same deterministic core. No ERP or portal integration here, that is where the real difficulty lives in production.

## Limits

Single currency formatting, simple amount pairing, keyword dispute detection. Eval cases cover each exception type in tests, not real customer data.
