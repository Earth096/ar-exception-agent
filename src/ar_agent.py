"""Order-to-cash exception triage: match remittances to invoices, flag exceptions.

The split that matters: money maths is deterministic code, never model-guessed.
Extraction here is regex, not a model. A model extractor can feed the same
core through extraction.py, which schema-validates and evidence-grounds its
output before any amount reaches the matching logic. Regex keeps the default
path offline and testable. Every
result carries a confidence, a reason and an audit trail. Anything uncertain
goes to a human queue instead of being auto-closed.

Statuses: matched, short_paid, overpaid, disputed, duplicate, human_review.
Only `matched` results at or above the policy confidence floor are safe to
auto-apply. Everything else keeps the balance open and any cash received is
held unallocated for a human to apply.
"""
from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

CENT = Decimal("0.01")
MoneyLike = Decimal | int | float | str

# Deduction taxonomy. Order matters: specific reasons before generic ones, so
# "damaged goods, wrong price" reports the damage, not the price.
DEDUCTION_REASONS: list[tuple[str, list[str]]] = [
    ("damaged_goods", ["damaged", "broken", "spoiled", "arrived faulty"]),
    ("quantity_short", ["short delivery", "missing units", "only received", "quantity"]),
    ("pricing", ["wrong price", "price agreed", "overcharged", "rate card"]),
    ("duplicate_charge", ["charged twice", "duplicate invoice", "already paid this"]),
    ("missing_po", ["no po", "missing po", "purchase order missing", "no purchase order"]),
    ("tax", ["vat", "tax withheld", "withholding"]),
    ("early_payment_discount", ["early payment", "settlement discount", "2/10"]),
    ("rebate", ["rebate", "volume discount", "annual bonus"]),
]

DISPUTE_WORDS = [
    "dispute", "disputes", "disputed", "disputing",
    "not paying", "refuse", "reject this invoice",
]

_CURRENCY_BY_SYMBOL = {"£": "GBP", "$": "USD", "€": "EUR"}


def _phrase_pattern(phrases: list[str]) -> re.Pattern[str]:
    """Word-boundary keyword matching.

    Substring matching reads "undisputed" as a dispute and finds "vat"
    inside "private" and "activation". Boundaries keep both out while
    multi-word phrases still match as phrases.
    """
    alternatives = "|".join(re.escape(p) for p in sorted(phrases, key=len, reverse=True))
    return re.compile(rf"\b(?:{alternatives})\b", re.I)


_DEDUCTION_PATTERNS = [(name, _phrase_pattern(phrases)) for name, phrases in DEDUCTION_REASONS]
_DISPUTE_PATTERN = _phrase_pattern(DISPUTE_WORDS)


def money(value: MoneyLike) -> Decimal:
    """Exact money. Floats drift (0.1 + 0.2), and a penny of drift on a match
    check sends clean payments to humans and lets short-pays slip through."""
    return Decimal(str(value)).quantize(CENT, rounding=ROUND_HALF_UP)


@dataclass
class Invoice:
    id: str
    customer: str
    # Original invoice amount. Amounts are Decimal end to end; int, float
    # and str inputs are converted exactly once, here, via str() so a float
    # like 450.5 cannot smuggle binary drift into the ledger.
    amount: Decimal
    due: str
    po: str = ""
    # Terms like 2/10 net 30: 2% off if paid within 10 days of issue.
    discount_pct: Decimal = Decimal("0")
    discount_days: int = 0
    issued: str = ""
    # ISO currency the invoice was raised in. A payment in any other
    # currency is never auto-matched, however exact the number looks:
    # $1,200 against a GBP 1,200 invoice is not payment in full.
    currency: str = "GBP"
    # Outstanding balance when it differs from the original amount (a part
    # payment a human has applied). Discount entitlement is always worked
    # out on the original amount, never recomputed on what is left.
    balance: Decimal | None = None

    def __post_init__(self) -> None:
        self.amount = money(self.amount)
        self.discount_pct = Decimal(str(self.discount_pct))
        self.currency = self.currency.upper()
        if self.balance is not None:
            self.balance = money(self.balance)

    @property
    def outstanding(self) -> Decimal:
        return self.amount if self.balance is None else self.balance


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
    # Currency of the paid amount, so held cash is never summed across
    # currencies as if pounds and dollars were the same money.
    currency: str = ""
    audit: list[str] = field(default_factory=list)
    # Carried from Policy so auto_apply honours the configured floor
    # instead of a second hardcoded copy of it.
    auto_apply_min_confidence: float = 0.9

    @property
    def auto_apply(self) -> bool:
        return self.status == "matched" and self.confidence >= self.auto_apply_min_confidence


@dataclass
class Policy:
    """Knobs a finance team would actually argue about, in one place."""
    # Write off tiny shortfalls instead of chasing pennies. Capped both ways
    # so a big invoice cannot hide a real deduction inside a percentage.
    tolerance_abs: Decimal = Decimal("1.00")
    tolerance_pct: Decimal = Decimal("0.001")  # 0.1%
    auto_apply_min_confidence: float = 0.9


_INVOICE_RE = re.compile(r"INV[- ]?\d+", re.I)
# £1,200.00 / $450.50 / (120.00) for credit lines / 1200.00 GBP.
# The currency is captured with the amount; a bare number is not a payment.
_AMOUNT_RE = re.compile(
    r"(?P<neg>\()?\s*(?P<symbol>[£$€])\s?(?P<amt>[\d,]+\.\d{2})\)?"
    r"|(?P<neg2>\()?\s?(?P<amt2>[\d,]+\.\d{2})\s?(?P<code>GBP|USD|EUR)\)?",
    re.I,
)


def _norm_id(raw: str) -> str:
    return raw.upper().replace(" ", "-")


def normalize_invoice_id(raw: str) -> str:
    return _norm_id(raw.strip())


def dispute_mentioned(text: str) -> bool:
    return bool(_DISPUTE_PATTERN.search(text))


def parse_remittance(text: str) -> tuple[list[str], list[Decimal]]:
    """Return (invoice_ids, amounts) in order of appearance."""
    ids = [_norm_id(i) for i in _INVOICE_RE.findall(text)]
    return ids, [amount for amount, _currency in amounts_in(text)]


def amounts_in(text: str) -> list[tuple[Decimal, str]]:
    """Amounts with their currency, in order of appearance."""
    out: list[tuple[Decimal, str]] = []
    for m in _AMOUNT_RE.finditer(text):
        raw = m.group("amt") or m.group("amt2")
        value = money(raw.replace(",", ""))
        if m.group("neg") or m.group("neg2"):
            value = -value
        if m.group("symbol"):
            currency = _CURRENCY_BY_SYMBOL[m.group("symbol")]
        else:
            currency = m.group("code").upper()
        out.append((value, currency))
    return out


def _segments(text: str) -> list[tuple[str, str, str]]:
    """Pair each invoice reference with the text up to the next reference.

    Pairing by global order breaks the moment a remittance lists a total
    first or repeats an invoice. Segmenting keeps each amount and each
    dispute keyword attached to the invoice it was written next to.

    Text before the first reference is returned as the preamble of the
    first segment: "We dispute this. INV-1001 ..." puts the dispute before
    the reference, and discarding it would auto-close a disputed invoice.
    The preamble is scanned for keywords only, never for amounts, so a
    remittance total stated up front cannot be mistaken for a payment.
    """
    matches = list(_INVOICE_RE.finditer(text))
    segs: list[tuple[str, str, str]] = []
    for i, m in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        preamble = text[:m.start()] if i == 0 else ""
        segs.append((_norm_id(m.group()), text[m.start():end], preamble))
    return segs


def deduction_reason(segment: str) -> str:
    for name, pattern in _DEDUCTION_PATTERNS:
        if pattern.search(segment):
            return name
    return ""


def _discount_due(inv: Invoice, paid_on: date | None) -> Decimal:
    """Early-payment discount the customer is entitled to, else zero.

    Entitlement needs the payment date; without one we do not assume it.
    The discount is a percentage of the original invoice amount, not of
    the remaining balance: recomputing it on the balance shrinks the
    entitlement after every part payment and turns a closing payment
    into an apparent overpayment.
    """
    if not inv.discount_pct or not inv.issued or paid_on is None:
        return Decimal("0.00")
    issued = date.fromisoformat(inv.issued)
    if (paid_on - issued).days <= inv.discount_days:
        return money(inv.amount * inv.discount_pct / 100)
    return Decimal("0.00")


def _audit_entry(segment: str) -> list[str]:
    """Audit keys, never raw text.

    The segment is customer email text and can carry names, addresses and
    account detail. The trail keeps a hash and a length so a decision can
    be tied back to the source message without retaining its contents.
    """
    digest = hashlib.sha256(segment.strip().encode()).hexdigest()[:16]
    return [f"segment_sha256:{digest}", f"segment_chars:{len(segment.strip())}"]


def classify_payment(
    inv: Invoice | None,
    invoice_id: str,
    paid: Decimal | None,
    paid_currency: str = "",
    *,
    disputed: bool = False,
    deduction: str = "",
    audit: list[str] | None = None,
    paid_on: date | None = None,
    policy: Policy | None = None,
    seen: set[str] | None = None,
    confidence_cap: float = 1.0,
) -> Result:
    """Classify one extracted payment against one invoice.

    This is the single decision path. Regex extraction (triage below) and
    validated model extraction (extraction.py) both end up here, so the
    money rules cannot drift between them. `confidence_cap` lets an
    extractor's own uncertainty hold a result below the auto-apply floor
    without changing its status: a matched payment the extractor was unsure
    about is still matched, it just waits for a human.
    """
    policy = policy or Policy()
    inv_id = invoice_id
    audit = list(audit or [])
    reason_code = deduction

    def result(*args: object, **kwargs: object) -> Result:
        kwargs.setdefault("auto_apply_min_confidence", policy.auto_apply_min_confidence)
        r = Result(*args, **kwargs)  # type: ignore[arg-type]
        r.confidence = min(r.confidence, confidence_cap)
        return r

    if inv is None:
        return result(
            inv_id, "human_review", 0.2,
            "Invoice not on ledger",
            "Finance ops: identify correct invoice, hold cash unallocated",
            paid=str(paid) if paid is not None else "", currency=paid_currency,
            audit=audit + ([f"paid {paid} {paid_currency}"] if paid is not None else []))

    due = inv.outstanding

    if disputed:
        return result(
            inv_id, "disputed", 0.9,
            f"Customer disputes charge ({reason_code or 'reason unstated'})",
            "Route to account owner with evidence pack, pause chasing",
            draft=(f"Hi {inv.customer}, sorry about this. I've logged the dispute on "
                   f"{inv.id} and paused chasing while we check."),
            paid=str(paid) if paid is not None else "", currency=paid_currency,
            deduction_reason=reason_code, audit=audit)

    if paid is None:
        return result(inv_id, "human_review", 0.4,
                      "No amount in remittance segment",
                      "Ask customer for remittance detail",
                      deduction_reason=reason_code, audit=audit)

    if paid_currency != inv.currency:
        # Never auto-close across currencies, and never convert at a
        # guessed rate. A human confirms what actually landed.
        return result(
            inv_id, "human_review", 0.85,
            f"Currency mismatch: paid {paid} {paid_currency} against "
            f"{inv.currency} invoice",
            "Hold cash unallocated, confirm received amount and rate with bank",
            paid=str(paid), currency=paid_currency, deduction_reason=reason_code,
            audit=audit + [f"paid {paid} {paid_currency} invoice_currency {inv.currency}"])

    if paid < 0:
        return result(inv_id, "human_review", 0.6,
                      "Negative line (credit) against invoice",
                      "Match against credit note before applying",
                      paid=str(paid), currency=paid_currency, audit=audit)

    # Duplicate check reads only fingerprints of payments already
    # applied, so it is safe before classification and still fires
    # after the first payment closed the balance. Recording happens
    # below, only for payments that actually auto-apply.
    fingerprint = hashlib.sha256(
        f"{inv_id}|{paid}|{paid_currency}|{paid_on}".encode()).hexdigest()[:16]
    if seen is not None and fingerprint in seen:
        return result(
            inv_id, "duplicate", 0.95,
            "Same invoice, amount and date already applied",
            "Do not apply again. Confirm with customer, refund if cash received twice",
            paid=str(paid), currency=paid_currency,
            audit=audit + [f"fingerprint {fingerprint}"])

    discount = _discount_due(inv, paid_on)
    expected = due - discount
    diff = paid - expected
    tolerance = min(policy.tolerance_abs, max(Decimal("0.01"), due * policy.tolerance_pct))
    audit.append(f"due {due} discount {discount} paid {paid} {paid_currency} diff {diff}")

    if diff == 0:
        why = ("Exact amount match" if not discount else
               f"Paid net of {inv.discount_pct}% early payment discount")
        candidate = result(inv_id, "matched", 0.98, why,
                           "Apply cash, close invoice",
                           paid=str(paid), currency=paid_currency,
                           balance_after="0.00", audit=audit)
    elif -tolerance <= diff < 0:
        candidate = result(inv_id, "matched", 0.93,
                           f"Short by {-diff}, inside write-off tolerance",
                           "Apply cash, write off difference, close invoice",
                           paid=str(paid), currency=paid_currency,
                           balance_after="0.00", audit=audit)
    elif diff < 0:
        short = -diff
        # A shortfall that exactly equals an unearned discount is the
        # classic "took the discount late" case. Name it, it chases better.
        unearned = money(inv.amount * inv.discount_pct / 100) if inv.discount_pct else None
        if unearned and short == unearned and not discount:
            reason_code = "early_payment_discount"
            why = f"Short by {short}: discount taken outside terms"
        else:
            why = f"Short by {short}" + (
                f" ({reason_code})" if reason_code else ", no reason given")
        candidate = result(
            inv_id, "short_paid", 0.92 if reason_code else 0.85, why,
            "Keep balance open, draft chase" if reason_code else
            "Keep balance open, ask for deduction reason before chasing",
            draft=(f"Hi {inv.customer}, thanks for payment towards {inv.id}. "
                   f"We received {paid} against {expected}, leaving {short} outstanding. "
                   + ("Could you confirm the deduction reason?" if not reason_code else
                      "Could you share the detail behind the deduction "
                      "so we can close this out?")),
            paid=str(paid), currency=paid_currency, balance_after=str(short),
            deduction_reason=reason_code, audit=audit)
    else:
        candidate = result(inv_id, "overpaid", 0.9,
                           f"Over by {diff}",
                           "Hold excess as unallocated credit, human review before refund",
                           paid=str(paid), currency=paid_currency,
                           balance_after=str(-diff), audit=audit)

    # Fingerprint only payments that will actually be applied. Checking
    # or recording earlier would let a disputed, short or mismatched
    # remittance block the clean payment that follows it.
    if candidate.auto_apply and seen is not None:
        candidate.audit.append(f"fingerprint {fingerprint}")
        seen.add(fingerprint)
    return candidate


def triage(
    invoices: Iterable[Invoice],
    email: str,
    paid_on: date | None = None,
    policy: Policy | None = None,
    seen: set[str] | None = None,
) -> list[Result]:
    """Classify each invoice mentioned in a remittance email.

    `seen` holds fingerprints of payments already applied, so the same
    payment forwarded twice is flagged duplicate instead of applied twice.
    Pass the same set across calls (the Ledger below does this for you).
    Only payments that are actually auto-applied are fingerprinted: a
    disputed or short remittance must not poison the later clean payment
    of the same amount, and two equal instalments are not duplicates.
    """
    policy = policy or Policy()
    by_id = {i.id.upper(): i for i in invoices}
    segs = _segments(email)
    if not segs:
        return [Result("", "human_review", 0.1, "No invoice reference found",
                       "Finance ops triage: ask customer which invoices this covers",
                       auto_apply_min_confidence=policy.auto_apply_min_confidence)]
    results: list[Result] = []
    for inv_id, segment, preamble in segs:
        keyword_text = f"{preamble} {segment}"
        amounts = amounts_in(segment)
        # A segment can mention the invoice total and the amount paid. The
        # paid amount is conventionally last ("£1,200 invoiced, £1,000 paid").
        paid, paid_currency = amounts[-1] if amounts else (None, "")
        results.append(classify_payment(
            by_id.get(inv_id), inv_id, paid, paid_currency,
            disputed=dispute_mentioned(keyword_text),
            deduction=deduction_reason(keyword_text),
            audit=_audit_entry(segment), paid_on=paid_on, policy=policy, seen=seen))
    return results


class Ledger:
    """Minimal stateful wrapper: balances, unallocated cash, duplicate guard.

    Triage alone is stateless and would happily match the same invoice in
    full twice. The ledger is what makes repeats safe. It auto-applies
    only `matched` results at or above the policy confidence floor, the
    same rule triage advertises. Cash behind every other result (short,
    overpaid, unknown invoice, currency mismatch) is held unallocated
    with the balance left open for a human, never silently applied.
    """

    def __init__(self, invoices: Iterable[Invoice], policy: Policy | None = None) -> None:
        self.invoices = {i.id.upper(): i for i in invoices}
        self.balances = {i.id.upper(): i.outstanding for i in self.invoices.values()}
        self.unallocated: dict[str, Decimal] = {}
        self.seen: set[str] = set()
        self.policy = policy or Policy()
        self.log: list[dict[str, object]] = []

    def _current_invoices(self) -> list[Invoice]:
        # Triage against current balances, not original amounts, so a
        # payment is judged against what is actually left. The original
        # amount and currency ride along: discount entitlement and the
        # currency check must not drift as the balance moves.
        return [
            Invoice(i.id, i.customer, i.amount, i.due, i.po,
                    i.discount_pct, i.discount_days, i.issued,
                    currency=i.currency,
                    balance=self.balances[i.id.upper()])
            for i in self.invoices.values()
        ]

    def apply(self, email: str, paid_on: date | None = None) -> list[Result]:
        results = triage(self._current_invoices(), email, paid_on=paid_on,
                         policy=self.policy, seen=self.seen)
        return self._record(results)

    def apply_extraction(self, payload: object, source_text: str,
                         paid_on: date | None = None) -> list[Result]:
        """Apply a model extraction, validated before anything is recorded.

        Validation is atomic: one bad payment in the payload sends the
        whole remittance to a human and applies none of it. Applying the
        good half of a half-understood remittance is how balances drift.
        """
        from extraction import triage_extraction

        results = triage_extraction(self._current_invoices(), payload, source_text,
                                    paid_on=paid_on, policy=self.policy,
                                    seen=self.seen)
        return self._record(results)

    def _record(self, results: list[Result]) -> list[Result]:
        for r in results:
            entry: dict[str, object] = {"invoice": r.invoice_id, "status": r.status,
                                        "paid": r.paid, "reason": r.reason}
            if r.auto_apply and r.invoice_id in self.balances:
                self.balances[r.invoice_id] = Decimal("0.00")
                entry["applied"] = True
            else:
                entry["applied"] = False
                # Cash that arrived but is not safe to auto-apply is held
                # unallocated, including cash for an unknown invoice, so
                # the money is visible instead of vanishing from the books.
                # Disputed and duplicate amounts are excluded: a disputed
                # amount is withheld, not received, and a duplicate may be
                # the same cash forwarded twice.
                if r.status in ("short_paid", "overpaid", "human_review") and r.paid:
                    paid = Decimal(r.paid)
                    if paid > 0 and r.currency:
                        self.unallocated[r.currency] = (
                            self.unallocated.get(r.currency, Decimal("0.00")) + paid)
                        entry["held_unallocated"] = f"{paid} {r.currency}"
            self.log.append(entry)
        return results

    def summary(self) -> dict[str, object]:
        return {
            "open_balances": {k: str(v) for k, v in self.balances.items() if v != 0},
            "unallocated_cash": {k: str(v) for k, v in sorted(self.unallocated.items())},
            "remittances_seen": len(self.seen),
        }


def main() -> int:
    inv = [Invoice("INV-1001", "Acme Ltd", Decimal("1200.00"), "2026-12-01"),
           Invoice("INV-1002", "Beta plc", Decimal("450.50"), "2026-12-05")]
    ledger = Ledger(inv)
    for r in ledger.apply("Remittance INV-1001 £1,200.00 paid. "
                          "INV-1002 £400.00, deduction taken, damaged goods on two lines.",
                          paid_on=date(2026, 12, 2)):
        print(json.dumps(asdict(r), indent=2))
    print(json.dumps(ledger.summary(), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
