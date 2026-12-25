# ar-exception-agent

Prototype order-to-cash exception agent. Remittance email in, invoice match out, with short-pay, overpay, dispute and duplicate handling and a human queue for anything uncertain.

## Why this shape

Clean payments are easy. The work in accounts receivable is exceptions: a deduction with no reason, a dispute buried in a thread, a payment against the wrong invoice, the same remittance forwarded twice. An agent that auto-closes those is worse than no agent.

So the split is strict. Money maths is deterministic code, never model-guessed. Extraction and drafting are where a model helps, behind a schema. Every decision carries a confidence, a reason and an audit trail. Low confidence goes to a human instead of guessing.

## What it does

- Segments a remittance by invoice reference, so each amount and dispute keyword stays attached to the invoice it was written next to. Scanning the whole email let one dispute poison every invoice on it
- Classifies each invoice: matched, short_paid, overpaid, disputed, duplicate, human_review. Only matched auto-applies
- Exact money with `Decimal`, plus a write-off tolerance capped both ways (absolute and percentage) so a big invoice cannot hide a real deduction inside a percentage
- Early payment discount terms (2/10 net 30): paid net inside terms matches, discount taken late is named as its own deduction reason, and entitlement is never assumed without a payment date
- Deduction taxonomy: damaged goods, quantity short, pricing, duplicate charge, missing PO, tax, discount, rebate, specific reasons winning over generic ones
- A small ledger on top of stateless triage: partial payments judged against the remaining balance, overpayments held as unallocated cash, duplicate remittances fingerprinted so a forwarded copy is not applied twice
- Drafts the customer next step for short-pay and dispute cases, asking for the deduction reason when none was given

## Eval

`examples/cases.jsonl` holds 22 labelled invoice outcomes covering each exception type. Accuracy is not the headline. The number that decides whether this can run unattended is the false auto-close rate: exceptions the agent marked matched, which writes off real money silently. The eval exits non-zero if there is even one, so it works as a CI gate.

Current run: 22/22 correct, 0 false auto-closes, 27% automation rate. That is a small synthetic set written alongside the code, so treat it as a regression gate, not evidence about real remittances. The automation rate is low on purpose: the set is mostly exceptions.

## Run it

```bash
python3 src/ar_agent.py
PYTHONPATH=src python3 -m evaluate examples/cases.jsonl
PYTHONPATH=src python3 -m pytest -q
```

## Design choices and tradeoffs

Regex extraction keeps the prototype honest and testable offline. Real remittances are messier (PDFs, portals, bank feeds with truncated references), so the next step is a model extractor with schema validation feeding the same deterministic core. The core is the part worth trusting; extraction is replaceable.

Cash from a short-pay is applied and the shortfall kept open, because the cash is real even when the deduction is not agreed. Disputed invoices get no cash applied and chasing paused. Overpayments become unallocated credit rather than a refund, because refunding is a human decision.

No ERP or portal integration here, that is where the real difficulty lives in production, along with matching payments that arrive with no reference at all.

## Limits

Keyword dispute and deduction detection, single-amount-per-segment pairing, no credit note matching, no multi-currency conversion. Eval cases are synthetic, not real customer data.
