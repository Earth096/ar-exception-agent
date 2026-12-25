import sys
from datetime import date
from decimal import Decimal

sys.path.insert(0, 'src')
from ar_agent import Invoice, Ledger, Policy, deduction_reason, money, triage
from evaluate import load_cases, run_eval

INV = [Invoice('INV-1001', 'Acme', 1200, '2026-12-01'),
       Invoice('INV-1002', 'Acme', 450.50, '2026-12-05')]


def test_exact():
    assert triage(INV, 'INV-1001 £1200.00')[0].status == 'matched'


def test_short():
    r = triage(INV, 'INV-1001 £1000.00')[0]
    assert r.status == 'short_paid' and r.balance_after == '200.00' and r.draft


def test_dispute():
    assert triage(INV, 'INV-1001 dispute wrong price £1200.00')[0].status == 'disputed'


def test_unknown():
    assert triage(INV, 'hello')[0].status == 'human_review'


def test_unknown_invoice_holds_cash():
    r = triage(INV, 'INV-9999 £500.00')[0]
    assert r.status == 'human_review' and 'unallocated' in r.action


def test_dispute_scoped_to_its_invoice():
    # Old version scanned the whole email, so one dispute poisoned every invoice.
    rs = triage(INV, 'INV-1001 £1,200.00 paid. INV-1002 we dispute this £450.50')
    assert [r.status for r in rs] == ['matched', 'disputed']


def test_amount_pairing_uses_segment_not_order():
    rs = triage(INV, 'INV-1002 £450.50. INV-1001 £1,000.00')
    assert [r.status for r in rs] == ['matched', 'short_paid']


def test_total_then_paid_takes_paid():
    r = triage(INV, 'INV-1001 invoiced £1,200.00, paid £1,000.00')[0]
    assert r.status == 'short_paid' and r.paid == '1000.00'


def test_tolerance_write_off():
    r = triage(INV, 'INV-1001 £1,199.50')[0]
    assert r.status == 'matched' and 'tolerance' in r.reason


def test_tolerance_capped_on_big_invoice():
    big = [Invoice('INV-1', 'Acme', 100000, '2026-12-01')]
    # 0.1% of 100k is £100, the £1 absolute cap must win.
    assert triage(big, 'INV-1 £99,950.00')[0].status == 'short_paid'


def test_policy_tolerance_configurable():
    strict = Policy(tolerance_abs=Decimal('0.00'), tolerance_pct=Decimal('0'))
    assert triage(INV, 'INV-1001 £1,199.99', policy=strict)[0].status == 'short_paid'


def test_early_discount_in_terms():
    inv = [Invoice('INV-1', 'Acme', 1000, '2026-12-31', discount_pct=2,
                   discount_days=10, issued='2026-12-01')]
    r = triage(inv, 'INV-1 £980.00', paid_on=date(2026, 12, 8))[0]
    assert r.status == 'matched' and 'discount' in r.reason


def test_early_discount_taken_late_is_named():
    inv = [Invoice('INV-1', 'Acme', 1000, '2026-12-31', discount_pct=2,
                   discount_days=10, issued='2026-12-01')]
    r = triage(inv, 'INV-1 £980.00', paid_on=date(2026, 12, 20))[0]
    assert r.status == 'short_paid'
    assert r.deduction_reason == 'early_payment_discount'
    assert 'outside terms' in r.reason


def test_discount_not_assumed_without_date():
    inv = [Invoice('INV-1', 'Acme', 1000, '2026-12-31', discount_pct=2,
                   discount_days=10, issued='2026-12-01')]
    assert triage(inv, 'INV-1 £980.00')[0].status == 'short_paid'


def test_deduction_taxonomy_specific_first():
    assert deduction_reason('damaged goods, wrong price too') == 'damaged_goods'
    assert deduction_reason('no PO on this one') == 'missing_po'
    assert deduction_reason('paid, thanks') == ''


def test_credit_line_goes_to_human():
    r = triage(INV, 'INV-1001 (£120.00) credit applied')[0]
    assert r.status == 'human_review'


def test_money_is_exact():
    assert money('0.1') + money('0.2') == Decimal('0.30')


def test_ledger_partial_then_balance():
    ledger = Ledger(INV)
    ledger.apply('INV-1001 £1,000.00', paid_on=date(2026, 12, 2))
    assert ledger.balances['INV-1001'] == Decimal('200.00')
    rs = ledger.apply('INV-1001 £200.00 balance', paid_on=date(2026, 12, 9))
    assert rs[0].status == 'matched'
    assert ledger.summary()['open_balances'] == {'INV-1002': '450.50'}


def test_ledger_duplicate_not_applied_twice():
    ledger = Ledger(INV)
    ledger.apply('INV-1001 £1,200.00', paid_on=date(2026, 12, 2))
    rs = ledger.apply('INV-1001 £1,200.00', paid_on=date(2026, 12, 2))
    assert rs[0].status == 'duplicate'
    assert ledger.unallocated == Decimal('0.00')


def test_ledger_overpay_becomes_unallocated():
    ledger = Ledger(INV)
    ledger.apply('INV-1001 £1,300.00', paid_on=date(2026, 12, 2))
    assert ledger.balances['INV-1001'] == Decimal('0.00')
    assert ledger.unallocated == Decimal('100.00')


def test_only_matched_auto_applies():
    for email in ['INV-1001 £1,000.00', 'INV-1001 dispute £1,200.00',
                  'INV-1001 £1,300.00', 'hello']:
        assert not triage(INV, email)[0].auto_apply


def test_eval_set_no_false_auto_close():
    report = run_eval(load_cases('examples/cases.jsonl'))
    assert report['cases'] >= 20
    assert report['false_auto_close'] == 0
    assert report['accuracy'] == 1.0
