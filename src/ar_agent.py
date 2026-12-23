"""AR exception triage: match remittances to invoices, flag exceptions, draft next action.
Deterministic core, LLM-ready interface. No guessing: low confidence -> human queue."""
from dataclasses import dataclass, asdict
import re, json

@dataclass
class Invoice: id:str; customer:str; amount:float; due:str; po:str=""
@dataclass
class Result: invoice_id:str; status:str; confidence:float; reason:str; action:str; draft:str=""

def parse_remittance(text):
    ids=re.findall(r'INV[- ]?\d+',text,re.I)
    amounts=[float(x.replace(',','')) for x in re.findall(r'[£$]\s?([\d,]+\.\d{2})',text)]
    return [i.upper().replace(' ','-') for i in ids], amounts

def triage(invoices, email):
    ids, amounts = parse_remittance(email)
    by={i.id.upper():i for i in invoices}
    out=[]
    lower=email.lower()
    for idx,inv_id in enumerate(ids):
        inv=by.get(inv_id)
        if not inv:
            out.append(Result(inv_id,'human_review',0.2,'Invoice not found','Finance ops: identify correct invoice')); continue
        paid=amounts[idx] if idx<len(amounts) else (amounts[0] if len(ids)==1 and amounts else None)
        if 'dispute' in lower or 'damaged' in lower or 'wrong price' in lower:
            out.append(Result(inv_id,'disputed',0.9,'Customer disputes charge','Route to account owner with evidence pack',
                f"Hi {inv.customer}, sorry about this. I've logged the dispute on {inv.id} and paused chasing while we check."))
        elif paid is None:
            out.append(Result(inv_id,'human_review',0.4,'No amount in remittance','Ask customer for remittance detail'))
        elif abs(paid-inv.amount)<0.01:
            out.append(Result(inv_id,'matched',0.98,'Exact amount match','Apply cash, close invoice'))
        elif paid<inv.amount:
            short=round(inv.amount-paid,2)
            out.append(Result(inv_id,'short_paid',0.92,f'Short by {short:.2f}','Draft short-pay chase, keep balance open',
                f"Hi {inv.customer}, thanks for payment towards {inv.id}. We received {paid:.2f} against {inv.amount:.2f}, leaving {short:.2f} outstanding. Could you confirm the deduction reason?"))
        else:
            out.append(Result(inv_id,'overpaid',0.9,f'Over by {paid-inv.amount:.2f}','Human review before refund/credit'))
    if not ids:
        out.append(Result('','human_review',0.1,'No invoice reference found','Finance ops triage'))
    return out

if __name__=='__main__':
    inv=[Invoice('INV-1001','Acme Ltd',1200.00,'2026-12-01'),Invoice('INV-1002','Beta plc',450.50,'2026-12-05')]
    for r in triage(inv,"Remittance INV-1001 £1,200.00 paid. INV-1002 £400.00, deduction taken."):
        print(json.dumps(asdict(r),indent=2))
