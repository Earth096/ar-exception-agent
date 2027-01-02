"""Validated extraction boundary for model-extracted remittances.

A model is good at reading a messy remittance email and bad at being
trusted with money. So the model only proposes: invoice, amount, currency,
dispute flag, deduction reason, confidence, and the exact evidence text it
read them from. This module checks that proposal before any of it reaches
the matching core in ar_agent:

- strict schema: exact keys, exact types, amounts as decimal strings
  (a JSON float has already lost the exact value before it gets here)
- evidence grounding: the quoted evidence must appear verbatim in the
  source text, must name the invoice, and must contain the amount and
  currency being claimed, so an amount cannot be invented or lifted from
  a different invoice's line
- atomicity: one invalid payment rejects the whole payload, nothing is
  partially applied
- confidence capping: the extractor's confidence caps the result, so an
  unsure extraction can match but cannot auto-apply

There is no model call in this repo. EXTRACTION_SCHEMA is the structured
output schema to hand a model; validate_extraction is what its answer has
to survive. Validation errors name fields, never values, because the
payload can carry customer text.
"""
from __future__ import annotations

import hashlib
import math
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

from ar_agent import (
    DEDUCTION_REASONS,
    Invoice,
    Policy,
    Result,
    amounts_in,
    classify_payment,
    deduction_reason,
    dispute_mentioned,
    normalize_invoice_id,
)

CURRENCIES = ("GBP", "USD", "EUR")
DEDUCTION_NAMES = tuple(name for name, _phrases in DEDUCTION_REASONS)
MAX_PAYMENTS = 50
MAX_EVIDENCE_CHARS = 300
# A remittance line above this is a parsing error or a different process,
# either way a human looks at it.
MAX_AMOUNT = Decimal("9999999.99")

_PAYMENT_KEYS = {"invoice_id", "amount_paid", "currency", "disputed",
                 "deduction_reason", "evidence", "confidence"}
_INVOICE_ID_RE = re.compile(r"INV[- ]?\d+", re.I)
_AMOUNT_STR_RE = re.compile(r"-?(?:0|[1-9]\d*)\.\d{2}")
# Evidence that states an amount due, or a future payment, is not evidence
# of cash received. A model that lifts the invoice total as the amount paid
# produces exactly this shape, and it auto-closes an unpaid invoice.
_DUE_NOT_PAID_RE = re.compile(
    r"\b(invoiced|invoice total|total due|balance due|amount due|"
    r"will pay|paying on|scheduled to pay|payment due)\b", re.I)
_PAID_WORDS_RE = re.compile(
    r"\b(paid|payment received|received|remitted|settled|transferred)\b", re.I)

EXTRACTION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["payments"],
    "properties": {
        "payments": {
            "type": "array",
            "minItems": 1,
            "maxItems": MAX_PAYMENTS,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": sorted(_PAYMENT_KEYS),
                "properties": {
                    "invoice_id": {"type": "string", "pattern": r"^INV[- ]?\d+$"},
                    "amount_paid": {
                        "type": ["string", "null"],
                        "pattern": r"^-?(?:0|[1-9]\d*)\.\d{2}$",
                        "description": "Decimal string, never a JSON number. "
                                       "Null when no amount is stated.",
                    },
                    "currency": {"type": ["string", "null"], "enum": [*CURRENCIES, None]},
                    "disputed": {"type": "boolean"},
                    "deduction_reason": {
                        "type": ["string", "null"],
                        "enum": [*DEDUCTION_NAMES, None],
                    },
                    "evidence": {
                        "type": "string",
                        "maxLength": MAX_EVIDENCE_CHARS,
                        "description": "Verbatim quote from the remittance naming "
                                       "the invoice and the amount.",
                    },
                    "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                },
            },
        }
    },
}


class ExtractionError(ValueError):
    """Every validation problem found, as field paths. No values echoed."""

    def __init__(self, errors: list[str]) -> None:
        self.errors = tuple(errors)
        super().__init__("; ".join(errors))


@dataclass(frozen=True)
class ExtractedPayment:
    invoice_id: str
    amount_paid: Decimal | None
    currency: str
    disputed: bool
    deduction_reason: str
    evidence: str
    confidence: float


@dataclass(frozen=True)
class Extraction:
    payments: tuple[ExtractedPayment, ...]


def _check_payment(raw: Any, where: str, source_text: str,
                   errors: list[str]) -> ExtractedPayment | None:
    if not isinstance(raw, Mapping):
        errors.append(f"{where}: must be an object")
        return None
    if set(raw) != _PAYMENT_KEYS:
        errors.append(f"{where}: keys must be exactly {sorted(_PAYMENT_KEYS)}")
        return None

    ok = True

    invoice_id = raw["invoice_id"]
    if not isinstance(invoice_id, str) or not _INVOICE_ID_RE.fullmatch(invoice_id.strip()):
        errors.append(f"{where}.invoice_id: must look like INV-1234")
        ok = False
        invoice_id = ""
    else:
        invoice_id = normalize_invoice_id(invoice_id)

    amount: Decimal | None = None
    raw_amount = raw["amount_paid"]
    if raw_amount is not None:
        if not isinstance(raw_amount, str) or not _AMOUNT_STR_RE.fullmatch(raw_amount):
            errors.append(f"{where}.amount_paid: must be a decimal string like "
                          f"\"1200.00\" or null, never a JSON number")
            ok = False
        else:
            amount = Decimal(raw_amount)
            if abs(amount) > MAX_AMOUNT:
                errors.append(f"{where}.amount_paid: outside the supported range")
                ok = False

    currency = raw["currency"]
    if amount is not None and currency not in CURRENCIES:
        errors.append(f"{where}.currency: required with an amount, one of {CURRENCIES}")
        ok = False
    elif amount is None and currency is not None:
        errors.append(f"{where}.currency: must be null when no amount is stated")
        ok = False

    disputed = raw["disputed"]
    if type(disputed) is not bool:
        errors.append(f"{where}.disputed: must be true or false")
        ok = False

    deduction = raw["deduction_reason"]
    if deduction is not None and deduction not in DEDUCTION_NAMES:
        errors.append(f"{where}.deduction_reason: not in the deduction taxonomy")
        ok = False

    confidence = raw["confidence"]
    if (type(confidence) not in (int, float) or not math.isfinite(confidence)
            or not 0 <= confidence <= 1):
        errors.append(f"{where}.confidence: must be a number between 0 and 1")
        ok = False

    evidence = raw["evidence"]
    if not isinstance(evidence, str) or not evidence.strip():
        errors.append(f"{where}.evidence: must be a non-empty verbatim quote")
        ok = False
        evidence = ""
    elif len(evidence) > MAX_EVIDENCE_CHARS:
        errors.append(f"{where}.evidence: longer than {MAX_EVIDENCE_CHARS} characters")
        ok = False
    elif evidence not in source_text:
        errors.append(f"{where}.evidence: not found verbatim in the source text")
        ok = False
    else:
        named = {normalize_invoice_id(m) for m in _INVOICE_ID_RE.findall(evidence)}
        if invoice_id and invoice_id not in named:
            errors.append(f"{where}.evidence: does not name the invoice it claims")
            ok = False
        if amount is not None and (amount, currency) not in amounts_in(evidence):
            errors.append(f"{where}.evidence: does not contain the claimed "
                          f"amount and currency")
            ok = False

    if not ok:
        return None
    return ExtractedPayment(
        invoice_id=invoice_id, amount_paid=amount,
        currency=currency or "", disputed=disputed,
        deduction_reason=deduction or "", evidence=evidence,
        confidence=float(confidence))


def validate_extraction(payload: Any, source_text: str) -> Extraction:
    """Validate a model extraction against its schema and its source text.

    Raises ExtractionError listing every problem. Nothing is returned
    partially: a payload with one bad payment is rejected whole.
    """
    errors: list[str] = []
    if not isinstance(payload, Mapping):
        raise ExtractionError(["payload: must be an object"])
    if set(payload) != {"payments"}:
        raise ExtractionError(["payload: keys must be exactly ['payments']"])
    raw_payments = payload["payments"]
    if not isinstance(raw_payments, list) or not 1 <= len(raw_payments) <= MAX_PAYMENTS:
        raise ExtractionError(
            [f"payments: must be a list of 1 to {MAX_PAYMENTS} payments"])

    payments: list[ExtractedPayment] = []
    seen_ids: set[str] = set()
    for i, raw in enumerate(raw_payments):
        payment = _check_payment(raw, f"payments[{i}]", source_text, errors)
        if payment is None:
            continue
        if payment.invoice_id in seen_ids:
            # Two lines for one invoice is an allocation question, not
            # something to sum silently on a model's say-so.
            errors.append(f"payments[{i}].invoice_id: duplicate invoice in one "
                          f"extraction, combine or send to a human")
            continue
        seen_ids.add(payment.invoice_id)
        payments.append(payment)
    if errors:
        raise ExtractionError(errors)
    return Extraction(payments=tuple(payments))


def triage_extraction(
    invoices: Iterable[Invoice],
    payload: Any,
    source_text: str,
    paid_on: date | None = None,
    policy: Policy | None = None,
    seen: set[str] | None = None,
) -> list[Result]:
    """Classify a model extraction, or send it to a human if it fails checks.

    A validation failure is a human-review result, not an exception and
    never a partial application. Deterministic checks also override the
    model where they can: dispute wording in the evidence forces disputed
    even if the model said otherwise, and evidence that only states an
    amount due is not treated as cash received.
    """
    policy = policy or Policy()
    try:
        extraction = validate_extraction(payload, source_text)
    except ExtractionError as exc:
        digest = hashlib.sha256(source_text.strip().encode()).hexdigest()[:16]
        return [Result(
            "", "human_review", 0.1,
            f"Extraction failed validation ({len(exc.errors)} problem"
            f"{'s' if len(exc.errors) != 1 else ''}): " + "; ".join(exc.errors),
            "Finance ops: read the remittance manually, apply nothing from "
            "this extraction",
            audit=[f"source_sha256:{digest}"],
            auto_apply_min_confidence=policy.auto_apply_min_confidence)]

    by_id = {i.id.upper(): i for i in invoices}
    results: list[Result] = []
    for payment in extraction.payments:
        evidence = payment.evidence
        digest = hashlib.sha256(evidence.strip().encode()).hexdigest()[:16]
        audit = [f"evidence_sha256:{digest}",
                 f"evidence_chars:{len(evidence.strip())}",
                 f"extractor_confidence:{payment.confidence:.2f}"]
        disputed = payment.disputed or dispute_mentioned(evidence)
        if (payment.amount_paid is not None and not disputed
                and _DUE_NOT_PAID_RE.search(evidence)
                and not _PAID_WORDS_RE.search(evidence)):
            results.append(Result(
                payment.invoice_id, "human_review", min(0.5, payment.confidence),
                "Evidence states an amount due or a future payment, "
                "not cash received",
                "Confirm the cash actually landed before applying anything",
                deduction_reason=payment.deduction_reason, audit=audit,
                auto_apply_min_confidence=policy.auto_apply_min_confidence))
            continue
        results.append(classify_payment(
            by_id.get(payment.invoice_id), payment.invoice_id,
            payment.amount_paid, payment.currency,
            disputed=disputed,
            deduction=payment.deduction_reason or deduction_reason(evidence),
            audit=audit, paid_on=paid_on, policy=policy, seen=seen,
            confidence_cap=payment.confidence))
    return results
