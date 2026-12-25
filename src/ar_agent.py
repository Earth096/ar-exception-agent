"""Order-to-cash exception triage: match remittances to invoices, flag exceptions.

The split that matters: money maths is deterministic code, never model-guessed.
Extraction here is regex so the prototype runs offline and every decision can be
tested; in production a model extractor with schema validation would feed the
same core. Every result carries a confidence, a reason and an audit trail.
Anything uncertain goes to a human queue instead of being auto-closed.

Statuses: matched, short_paid, overpaid, disputed, duplicate, human_review.
Only `matched` is safe to auto-apply. Everything else keeps the balance open.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field, asdict
from datetime import date
from decimal import Decimal, ROUND_HALF_UP

CENT = Decimal("0.01")

# Deduction taxonomy. Order matters: specific reasons before generic ones, so
# "damaged goods, wrong price" reports the damage, not the price.
DEDUCTION_REASONS = [
    ("damaged_goods", ["damaged", "broken", "spoiled", "arrived faulty"]),
    ("quantity_short", ["short delivery", "missing units", "only received", "quantity"]),
    ("pricing", ["wrong price", "price agreed", "overcharged", "rate card"]),
    ("duplicate_charge", ["charged twice", "duplicate invoice", "already paid this"]),
    ("missing_po", ["no po", "missing po", "purchase order missing", "no purchase order"]),
    ("tax", ["vat", "tax withheld", "withholding"]),
    ("early_payment_discount", ["early payment", "settlement discount", "2/10"]),
    ("rebate", ["rebate", "volume discount", "annual bonus"]),
]

DISPUTE_WORDS = ["dispute", "disputing", "not paying", "refuse", "reject this invoice"]


def money(value) -> Decimal:
    """Exact money. Floats drift (0.1 + 0.2), and a penny of drift on a match
    check sends clean payments to humans and lets short-pays slip through."""
    return Decimal(str(value)).quantize(CENT, rounding=ROUND_HALF_UP)


@dataclass
class Invoice:
    id: str
    customer: str
    amount: float
    due: str
    po: str = ""
    # Terms like 2/10 net 30: 2% off if paid within 10 days of issue.
    discount_pct: float = 0.0
    discount_days: int = 0
    issued: str = ""


@dataclass
class Result:
    invoice_id: str
    status: str
    confidence: float
    reason: str
    action: str
    draft: str = ""
    paid: str = ""
    balance_after: str = ""
    deduction_reason: str = ""
    audit: list = field(default_factory=list)

    @property
    def auto_apply(self) -> bool:
        return self.status == "matched" and self.confidence >= 0.9


@dataclass
class Policy:
    """Knobs a finance team would actually argue about, in one place."""
    # Write off tiny shortfalls instead of chasing pennies. Capped both ways
    # so a big invoice cannot hide a real deduction inside a percentage.
    tolerance_abs: Decimal = Decimal("1.00")
    tolerance_pct: Decimal = Decimal("0.001")  # 0.1%
    auto_apply_min_confidence: float = 0.9


_INVOICE_RE = re.compile(r"INV[- ]?\d+", re.I)
# £1,200.00 / $450.50 / (120.00) for credit lines / 1200.00 GBP
_AMOUNT_RE = re.compile(
    r"(?P<neg>\()?\s*[£$€]\s?(?P<amt>[\d,]+\.\d{2})\)?"
    r"|(?P<neg2>\()?\s?(?P<amt2>[\d,]+\.\d{2})\s?(?:GBP|USD|EUR)\)?",
    re.I,
)


def _norm_id(raw: str) -> str:
    return raw.upper().replace(" ", "-")


def parse_remittance(text: str):
    """Return (invoice_ids, amounts) in order of appearance."""
    ids = [_norm_id(i) for i in _INVOICE_RE.findall(text)]
    return ids, [float(a) for a in _amounts_in(text)]


def _amounts_in(text: str) -> list:
    out = []
    for m in _AMOUNT_RE.finditer(text):
        raw = m.group("amt") or m.group("amt2")
        value = money(raw.replace(",", ""))
        if m.group("neg") or m.group("neg2"):
            value = -value
        out.append(value)
    return out


def _segments(text: str):
    """Pair each invoice reference with the text up to the next reference.

    Pairing by global order breaks the moment a remittance lists a total
    first or repeats an invoice. Segmenting keeps each amount and each
    dispute keyword attached to the invoice it was written next to.
    """
    matches = list(_INVOICE_RE.finditer(text))
    segs = []
    for i, m in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        segs.append((_norm_id(m.group()), text[m.start():end]))
    return segs


def deduction_reason(segment: str) -> str:
    lower = segment.lower()
    for name, phrases in DEDUCTION_REASONS:
        if any(p in lower for p in phrases):
            return name
    return ""


def _discount_due(inv: Invoice, paid_on) -> Decimal:
    """Early-payment discount the customer is entitled to, else zero.
    Entitlement needs the payment date; without one we do not assume it."""
    if not inv.discount_pct or not inv.issued or paid_on is None:
        return Decimal("0.00")
    issued = date.fromisoformat(inv.issued)
    if (paid_on - issued).days <= inv.discount_days:
        return money(money(inv.amount) * Decimal(str(inv.discount_pct)) / 100)
    return Decimal("0.00")


def triage(invoices, email: str, paid_on=None, policy=None, seen=None):
    """Classify each invoice mentioned in a remittance email.

    `seen` holds fingerprints of remittances already applied, so the same
    payment forwarded twice is flagged duplicate instead of applied twice.
    Pass the same set across calls (the Ledger below does this for you).
    """
    policy = policy or Policy()
    by_id = {i.id.upper(): i for i in invoices}
    segs = _segments(email)
    results = []

    if not segs:
        return [Result("", "human_review", 0.1, "No invoice reference found",
                       "Finance ops triage: ask customer which invoices this covers")]

    for inv_id, segment in segs:
        audit = [f"segment: {segment.strip()[:120]}"]
        inv = by_id.get(inv_id)
        if inv is None:
            results.append(Result(inv_id, "human_review", 0.2,
                                  "Invoice not on ledger",
                                  "Finance ops: identify correct invoice, hold cash unallocated",
                                  audit=audit))
            continue

        amounts = _amounts_in(segment)
        # A segment can mention the invoice total and the amount paid. The
        # paid amount is conventionally last ("£1,200 invoiced, £1,000 paid").
        paid = amounts[-1] if amounts else None
        lower = segment.lower()
        reason_code = deduction_reason(segment)
        due = money(inv.amount)

        if paid is not None and seen is not None:
            fp = hashlib.sha256(f"{inv_id}|{paid}|{paid_on}".encode()).hexdigest()[:16]
            audit.append(f"fingerprint {fp}")
            if fp in seen:
                results.append(Result(inv_id, "duplicate", 0.95,
                                      "Same invoice, amount and date already applied",
                                      "Do not apply again. Confirm with customer, refund if cash received twice",
                                      paid=str(paid), audit=audit))
                continue
            seen.add(fp)

        if any(w in lower for w in DISPUTE_WORDS):
            results.append(Result(
                inv_id, "disputed", 0.9,
                f"Customer disputes charge ({reason_code or 'reason unstated'})",
                "Route to account owner with evidence pack, pause chasing",
                draft=(f"Hi {inv.customer}, sorry about this. I've logged the dispute on "
                       f"{inv.id} and paused chasing while we check."),
                paid=str(paid) if paid is not None else "",
                deduction_reason=reason_code, audit=audit))
            continue

        if paid is None:
            results.append(Result(inv_id, "human_review", 0.4,
                                  "No amount in remittance segment",
                                  "Ask customer for remittance detail",
                                  deduction_reason=reason_code, audit=audit))
            continue

        if paid < 0:
            results.append(Result(inv_id, "human_review", 0.6,
                                  "Negative line (credit) against invoice",
                                  "Match against credit note before applying",
                                  paid=str(paid), audit=audit))
            continue

        discount = _discount_due(inv, paid_on)
        expected = due - discount
        diff = paid - expected
        tolerance = min(policy.tolerance_abs, max(Decimal("0.01"), due * policy.tolerance_pct))
        audit.append(f"due {due} discount {discount} paid {paid} diff {diff}")

        if diff == 0:
            why = "Exact amount match" if not discount else f"Paid net of {inv.discount_pct}% early payment discount"
            results.append(Result(inv_id, "matched", 0.98, why,
                                  "Apply cash, close invoice",
                                  paid=str(paid), balance_after="0.00", audit=audit))
        elif -tolerance <= diff < 0:
            results.append(Result(inv_id, "matched", 0.93,
                                  f"Short by {-diff}, inside write-off tolerance",
                                  "Apply cash, write off difference, close invoice",
                                  paid=str(paid), balance_after="0.00", audit=audit))
        elif diff < 0:
            short = -diff
            # A shortfall that exactly equals an unearned discount is the
            # classic "took the discount late" case. Name it, it chases better.
            unearned = money(due * Decimal(str(inv.discount_pct)) / 100) if inv.discount_pct else None
            if unearned and short == unearned and not discount:
                reason_code = "early_payment_discount"
                why = f"Short by {short}: discount taken outside terms"
            else:
                why = f"Short by {short}" + (f" ({reason_code})" if reason_code else ", no reason given")
            results.append(Result(
                inv_id, "short_paid", 0.92 if reason_code else 0.85, why,
                "Keep balance open, draft chase" if reason_code else
                "Keep balance open, ask for deduction reason before chasing",
                draft=(f"Hi {inv.customer}, thanks for payment towards {inv.id}. "
                       f"We received {paid} against {expected}, leaving {short} outstanding. "
                       + ("Could you confirm the deduction reason?" if not reason_code else
                          "Could you share the detail behind the deduction so we can close this out?")),
                paid=str(paid), balance_after=str(short),
                deduction_reason=reason_code, audit=audit))
        else:
            results.append(Result(inv_id, "overpaid", 0.9,
                                  f"Over by {diff}",
                                  "Hold excess as unallocated credit, human review before refund",
                                  paid=str(paid), balance_after=str(-diff), audit=audit))
    return results


class Ledger:
    """Minimal stateful wrapper: balances, unallocated cash, duplicate guard.

    Triage alone is stateless and would happily match the same invoice in
    full twice. The ledger is what makes partial payments and repeats safe.
    """

    def __init__(self, invoices, policy=None):
        self.invoices = {i.id.upper(): i for i in invoices}
        self.balances = {i.id.upper(): money(i.amount) for i in invoices}
        self.unallocated = Decimal("0.00")
        self.seen = set()
        self.policy = policy or Policy()
        self.log = []

    def apply(self, email: str, paid_on=None):
        # Triage against current balances, not original amounts, so a second
        # instalment is judged against what is actually left.
        current = [Invoice(i.id, i.customer, float(self.balances[i.id.upper()]),
                           i.due, i.po, i.discount_pct, i.discount_days, i.issued)
                   for i in self.invoices.values()]
        results = triage(current, email, paid_on=paid_on,
                         policy=self.policy, seen=self.seen)
        for r in results:
            entry = {"invoice": r.invoice_id, "status": r.status,
                     "paid": r.paid, "reason": r.reason}
            if r.status == "matched" and r.invoice_id in self.balances:
                self.balances[r.invoice_id] = Decimal("0.00")
                entry["applied"] = True
            elif r.status == "short_paid" and r.invoice_id in self.balances:
                # Cash is real even when the deduction is not agreed. Apply
                # the cash, keep the shortfall open.
                self.balances[r.invoice_id] = Decimal(r.balance_after)
                entry["applied"] = True
            elif r.status == "overpaid" and r.invoice_id in self.balances:
                self.balances[r.invoice_id] = Decimal("0.00")
                self.unallocated += -Decimal(r.balance_after)
                entry["applied"] = True
            else:
                entry["applied"] = False
            self.log.append(entry)
        return results

    def summary(self) -> dict:
        return {
            "open_balances": {k: str(v) for k, v in self.balances.items() if v != 0},
            "unallocated_cash": str(self.unallocated),
            "remittances_seen": len(self.seen),
        }


if __name__ == "__main__":
    inv = [Invoice("INV-1001", "Acme Ltd", 1200.00, "2026-12-01"),
           Invoice("INV-1002", "Beta plc", 450.50, "2026-12-05")]
    ledger = Ledger(inv)
    for r in ledger.apply("Remittance INV-1001 £1,200.00 paid. "
                          "INV-1002 £400.00, deduction taken, damaged goods on two lines.",
                          paid_on=date(2026, 12, 2)):
        print(json.dumps(asdict(r), indent=2))
    print(json.dumps(ledger.summary(), indent=2))
