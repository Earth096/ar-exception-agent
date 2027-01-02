import copy
import json
import sys
from datetime import date
from decimal import Decimal

sys.path.insert(0, 'src')
from ar_agent import Invoice, Ledger
from extraction import (
    EXTRACTION_SCHEMA,
    ExtractionError,
    triage_extraction,
    validate_extraction,
)

INV = [Invoice('INV-1001', 'Acme', 1200, '2026-12-01'),
       Invoice('INV-1002', 'Acme', 450.50, '2026-12-05')]
SOURCE = ('Hi, payment run today. INV-1001 £1,200.00 paid in full. '
          'INV-1002 £400.00 paid, deduction for damaged goods on two lines.')


def payment(**overrides):
    base = {
        'invoice_id': 'INV-1001',
        'amount_paid': '1200.00',
        'currency': 'GBP',
        'disputed': False,
        'deduction_reason': None,
        'evidence': 'INV-1001 £1,200.00 paid in full',
        'confidence': 0.97,
    }
    base.update(overrides)
    return base


def payload(*payments):
    return {'payments': list(payments)}


def errors_of(bad_payload, source=SOURCE):
    try:
        validate_extraction(bad_payload, source)
    except ExtractionError as exc:
        return exc.errors
    raise AssertionError('expected ExtractionError')


def test_valid_extraction_matches_and_auto_applies():
    rs = triage_extraction(INV, payload(payment()), SOURCE, paid_on=date(2026, 12, 2))
    assert rs[0].status == 'matched' and rs[0].auto_apply
    assert rs[0].confidence == 0.97  # capped by the extractor, not the core's 0.98


def test_example_file_validates_and_classifies():
    with open('examples/extraction.json', encoding='utf-8') as f:
        example = json.load(f)
    extraction = validate_extraction(example['extraction'], example['source_text'])
    assert len(extraction.payments) == 2
    rs = triage_extraction(INV, example['extraction'], example['source_text'])
    assert [r.status for r in rs] == ['matched', 'short_paid']
    assert rs[1].deduction_reason == 'damaged_goods'


def test_low_extractor_confidence_matches_but_does_not_auto_apply():
    ledger = Ledger(INV)
    rs = ledger.apply_extraction(payload(payment(confidence=0.6)), SOURCE,
                                 paid_on=date(2026, 12, 2))
    assert rs[0].status == 'matched' and not rs[0].auto_apply
    assert ledger.balances['INV-1001'] == Decimal('1200.00')
    assert ledger.seen == set()  # not applied, so not fingerprinted either
    # The same payment re-extracted confidently still applies afterwards.
    rs = ledger.apply_extraction(payload(payment()), SOURCE, paid_on=date(2026, 12, 2))
    assert rs[0].auto_apply and ledger.balances['INV-1001'] == Decimal('0.00')


def test_float_amount_is_rejected():
    # A JSON number has already lost the exact value; amounts are strings.
    assert any('amount_paid' in e for e in errors_of(payload(payment(amount_paid=1200.0))))
    assert any('amount_paid' in e for e in errors_of(payload(payment(amount_paid=1200))))
    assert any('amount_paid' in e
               for e in errors_of(payload(payment(amount_paid='1,200.00'))))


def test_invented_evidence_is_rejected():
    bad = payment(evidence='INV-1001 £1,200.00 paid in full, trust me')
    assert any('verbatim' in e for e in errors_of(payload(bad)))


def test_amount_not_in_evidence_is_rejected():
    # Evidence is real, but the claimed amount is not in it.
    bad = payment(amount_paid='1000.00')
    assert any('does not contain the claimed amount' in e for e in errors_of(payload(bad)))


def test_amount_lifted_from_another_invoice_is_rejected():
    # £400.00 is in the source, but on INV-1002's line, not INV-1001's.
    bad = payment(amount_paid='400.00')
    assert any('amount' in e for e in errors_of(payload(bad)))


def test_evidence_must_name_the_invoice():
    bad = payment(evidence='£1,200.00 paid in full')
    source = '£1,200.00 paid in full'
    assert any('does not name the invoice' in e for e in errors_of(payload(bad), source))


def test_wrong_currency_in_evidence_is_rejected():
    bad = payment(currency='USD')
    assert any('amount and currency' in e for e in errors_of(payload(bad)))


def test_schema_strictness():
    extra = payment()
    extra['note'] = 'looks fine'
    assert errors_of(payload(extra))
    missing = payment()
    del missing['confidence']
    assert errors_of(payload(missing))
    assert errors_of({'payments': [], 'total': '1200.00'})
    assert errors_of(payload(payment(confidence=1.5)))
    assert errors_of(payload(payment(confidence=True)))
    assert errors_of(payload(payment(disputed='no')))
    assert errors_of(payload(payment(deduction_reason='acts_of_god')))
    assert errors_of(payload(payment(invoice_id='1001')))
    assert errors_of(payload(payment(amount_paid=None, currency='GBP',
                                     evidence='INV-1001 £1,200.00 paid in full')))


def test_duplicate_invoice_in_one_extraction_is_rejected():
    assert any('duplicate invoice' in e
               for e in errors_of(payload(payment(), payment())))


def test_validation_is_atomic_through_the_ledger():
    # One good payment and one invented one: nothing applies.
    good = payment()
    bad = payment(invoice_id='INV-1002', amount_paid='450.50',
                  evidence='INV-1002 £450.50 paid in full')
    ledger = Ledger(INV)
    rs = ledger.apply_extraction(payload(good, bad), SOURCE, paid_on=date(2026, 12, 2))
    assert len(rs) == 1 and rs[0].status == 'human_review'
    assert 'failed validation' in rs[0].reason
    assert ledger.balances['INV-1001'] == Decimal('1200.00')
    assert ledger.unallocated == {}


def test_validation_errors_never_echo_values():
    bad = payment(evidence='secret.person@example.com paid INV-1001 £1,200.00')
    joined = ' '.join(errors_of(payload(bad)))
    assert 'secret.person' not in joined


def test_amount_due_evidence_is_not_cash_received():
    source = 'Reminder: INV-1001 invoiced £1,200.00, total due Friday.'
    claim = payment(evidence='INV-1001 invoiced £1,200.00')
    rs = triage_extraction(INV, payload(claim), source)
    assert rs[0].status == 'human_review' and not rs[0].auto_apply
    assert 'not cash received' in rs[0].reason
    assert rs[0].paid == ''  # no cash claimed, so none held unallocated


def test_future_payment_evidence_is_not_cash_received():
    source = 'We will pay INV-1001 £1,200.00 on Friday.'
    claim = payment(evidence='We will pay INV-1001 £1,200.00 on Friday')
    rs = triage_extraction(INV, payload(claim), source)
    assert rs[0].status == 'human_review'


def test_dispute_wording_overrides_model():
    source = 'INV-1001 £1,200.00 withheld, we dispute this charge.'
    claim = payment(evidence='INV-1001 £1,200.00 withheld, we dispute this charge')
    rs = triage_extraction(INV, payload(claim), source)
    assert rs[0].status == 'disputed' and not rs[0].auto_apply


def test_model_dispute_flag_is_honoured():
    rs = triage_extraction(INV, payload(payment(disputed=True)), SOURCE)
    assert rs[0].status == 'disputed'


def test_currency_mismatch_still_never_auto_closes():
    source = 'INV-1001 $1,200.00 paid in full'
    claim = payment(currency='USD', evidence=source)
    rs = triage_extraction(INV, payload(claim), source)
    assert rs[0].status == 'human_review' and 'Currency mismatch' in rs[0].reason


def test_unknown_invoice_holds_cash():
    source = 'INV-9999 £500.00 paid'
    claim = payment(invoice_id='INV-9999', amount_paid='500.00', evidence=source)
    ledger = Ledger(INV)
    rs = ledger.apply_extraction(payload(claim), source, paid_on=date(2026, 12, 2))
    assert rs[0].status == 'human_review'
    assert ledger.unallocated == {'GBP': Decimal('500.00')}


def test_no_amount_stated_goes_to_human():
    source = 'INV-1001 will be looked at this week'
    claim = payment(amount_paid=None, currency=None, evidence=source)
    rs = triage_extraction(INV, payload(claim), source)
    assert rs[0].status == 'human_review'


def test_credit_line_goes_to_human():
    source = 'INV-1001 (£120.00) credit applied'
    claim = payment(amount_paid='-120.00', evidence=source)
    rs = triage_extraction(INV, payload(claim), source)
    assert rs[0].status == 'human_review'


def test_audit_trail_has_hashes_not_evidence():
    rs = triage_extraction(INV, payload(payment()), SOURCE)
    joined = ' '.join(rs[0].audit)
    assert 'evidence_sha256:' in joined
    assert 'paid in full' not in joined


def test_schema_matches_validator_shape():
    items = EXTRACTION_SCHEMA['properties']['payments']['items']
    assert items['additionalProperties'] is False
    assert set(items['required']) == set(payment())
    # The example payload is built from the same shape the schema advertises.
    example = copy.deepcopy(payload(payment()))
    validate_extraction(example, SOURCE)
