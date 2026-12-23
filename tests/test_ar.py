import sys; sys.path.insert(0,'src')
from ar_agent import Invoice,triage
INV=[Invoice('INV-1001','Acme',1200,'2026-12-01')]
def test_exact(): assert triage(INV,'INV-1001 £1200.00')[0].status=='matched'
def test_short(): assert triage(INV,'INV-1001 £1000.00')[0].status=='short_paid'
def test_dispute(): assert triage(INV,'INV-1001 dispute wrong price £1200.00')[0].status=='disputed'
def test_unknown(): assert triage(INV,'hello')[0].status=='human_review'
