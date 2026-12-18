from datetime import date, timedelta
import json
import sqlite3

import pytest
from covered_call_tax import adjusted_threshold, annotate, loss_split, qualification, year_totals

START = date(2026, 5, 9)
FACTS = dict(prior_close=130.25, open=131, strikes=[110,115,120,125,130,135],
             listed_investor=True, larger_straddle=False)


@pytest.mark.parametrize('days,strike,state', [
    (30,135,'NONQUALIFIED'), (31,135,'QUALIFIED'), (90,125,'NONQUALIFIED'),
    (91,125,'QUALIFIED'), (91,120,'NONQUALIFIED'), (366,135,'UNASSESSED')])
def test_benchmark(days, strike, state):
    assert qualification(START, START+timedelta(days=days), strike, FACTS)[0] == state


def test_special_prices():
    def check(prior, opening, strike):
        return qualification(START, START+timedelta(days=60), strike,
                             dict(FACTS, prior_close=prior, open=opening, strikes=[strike]))
    assert check(20,20,16)[0] == 'NONQUALIFIED'
    assert check(100,110,90)[0] == 'QUALIFIED'
    assert check(100,111,90)[0] == 'NONQUALIFIED'
    assert check(100,None,90)[0] == 'UNASSESSED'


def test_terms_and_deferral():
    end = START+timedelta(days=60)
    bought = date(2025,6,1)
    assert adjusted_threshold(bought, START, end, 'QUALIFIED', True, False) == date(2026,8,1)
    assert adjusted_threshold(bought, START, end, 'NONQUALIFIED', False, True) == date(2027,7,9)
    p = dict(opened_date=str(START), closed_date=str(end), expiry='2026-09-18', strike=125, net_premium=-90)
    facts = dict(FACTS, purchase_date='2024-01-01', later_year_gain=True, days_retained=29, year_end_gain=40)
    assert loss_split(p,facts) == (0,-50,40,None)
    assert loss_split(p,dict(facts,days_retained=30)) == (0,-90,0,None)
    assert loss_split(dict(p,strike=110),dict(facts,offsetting=True,year_end_gain=400))[:3] == (0,0,90)
    assert loss_split(p,{})[3]


def test_fifo_reconciliation():
    with sqlite3.connect(':memory:') as db:
        db.row_factory = sqlite3.Row
        db.executescript("""
        create table sell_transactions(id,ticker,sell_date,sell_price,shares_sold,fifo_detail);
        create table cc_positions(id,ticker,closed_date,strike,contracts,status,net_premium);
        insert into cc_positions values (1,'ABC','2026-11-21',33,1,'assigned',59.5);
        insert into cc_positions values (2,'ABC','2026-11-21',33,1,'assigned',64.5);
        insert into cc_positions values (3,'ABC','2026-11-20',35,1,'expired',80);
        """)
        assert year_totals(db,'2026') == (80,0)
        for i in [1,2]:
            db.execute("insert into sell_transactions values (?,'ABC','2026-11-21',33,100,?)",
                       (i,json.dumps([dict(shares=100,term='LT')])))
        assert year_totals(db,'2026') == (80,124)
        db.execute('delete from sell_transactions where id=2')
        db.execute('delete from cc_positions where id=2')
        db.execute('update sell_transactions set fifo_detail=?',
                   (json.dumps([dict(shares=40,term='LT'),dict(shares=60,term='ST')]),))
        assert year_totals(db,'2026') == (115.7,23.8)


def test_assignment_reclassifies_stock_on_suspension():
    db = sqlite3.connect(':memory:')
    db.execute('create table sell_transactions(id,ticker,sell_date,sell_price,shares_sold,fifo_detail)')
    lot = dict(shares=100,term='LT',gain=500,purchase_date='2025-06-01')
    db.execute("insert into sell_transactions values (1,'ABC','2026-09-18',125,100,?)",
               (json.dumps([lot]),))
    p = dict(id=1,ticker='ABC',opened_date=str(START),closed_date='2026-09-18',
             expiry='2026-09-18',strike=125,contracts=1,status='assigned',net_premium=100)
    annotate(db,[p],{'1':FACTS})
    assert p['tax_st'] == 600 and p['tax_lt'] + 500 == 0
    assert p['tax_proceeds'] == 12600
    db.close()


def test_shortlist_reprices_alpha():
    import pandas as pd
    from agents.covered_call_agent import _build_candidates
    base = dict(spot=100,cc_alpha_pct=.02,passes_floor=True,has_avoid=False,
                expiration='2026-07-17',dte=45,exec_premium=3,cc_alpha=2,
                regret_prob=.1,delta=.2,iv_richness=.2,liquidity_score=90,score=60)
    rows = [dict(base,strike=105,opp_score=75,expected_tax_cost=1),
            dict(base,strike=110,opp_score=70,expected_tax_cost=0)]
    assert _build_candidates('ABC',pd.DataFrame(rows))[0][0]['strike'] == 110


def test_mixed_stock_term_and_nonqualified_loss():
    p = dict(opened_date=str(START), closed_date='2026-06-01', expiry='2026-09-18',
             strike=125, contracts=1, net_premium=-500)
    facts = dict(FACTS, later_year_gain=False, lots=[
        dict(purchase_date='2024-01-01',shares=60),
        dict(purchase_date='2025-05-20',shares=40)])
    assert loss_split(p,facts) == (-200,-300,0,None)
    short_call = dict(p,expiry='2026-06-01')
    assert loss_split(short_call,dict(facts,offsetting=True,year_end_gain=100)) == (-160,-240,100,None)
    facts['lots'].pop()
    assert loss_split(p,facts)[3] == 'CHECK_STOCK_TERM'
