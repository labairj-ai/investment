import sqlite3
import pytest
from covered_call_tax import annotate, year_totals
from cc_tax_review import same_origin, submit


@pytest.fixture
def db():
    connection = sqlite3.connect(':memory:')
    connection.row_factory = sqlite3.Row
    connection.executescript("""
        CREATE TABLE cc_positions(id,status,ticker,opened_date,expiry,closed_date,contracts,strike,net_premium);
        INSERT INTO cc_positions VALUES(1,'closed','TEST','2026-01-01','2026-01-31','2026-01-20',1,100,-100.25);
    """)
    yield connection
    connection.close()


def annotated(db):
    trade = dict(db.execute('select * from cc_positions').fetchone())
    annotate(db,[trade])
    return trade


def decision(db):
    trade = annotated(db)
    return dict(id=1,key=trade['review_key'],revision=trade['review_revision'],action='save',
                st=2500,lt=5000,deferred=2525,source='Broker statement')


def test_review_and_reopen(db):
    original = decision(db)
    assert year_totals(db,'2026') == (-100.25,0)
    submit(db,original)
    trade=annotated(db)
    assert not trade['tax_review'] and trade['tax_deferred']==25.25
    assert year_totals(db,'2026') == (-25,-50)
    with pytest.raises(ValueError):
        submit(db,original)
    submit(db,dict(decision(db),action='reopen'))
    assert annotated(db)['tax_review']
    assert year_totals(db,'2026') == (-100.25,0)
    assert db.execute('select count(*) from cc_loss_reviews').fetchone()[0]==2


@pytest.mark.parametrize('bad',[dict(id=3),dict(st=-1),dict(lt=1.1),dict(st=True),dict(source=''),
                                dict(deferred=2526),dict(key='wrong'),dict(action='reopen')])
def test_rejects_invalid_decisions(db,bad):
    with pytest.raises(ValueError):
        submit(db,dict(decision(db),**bad))
    assert annotated(db)['review_revision']==0


def test_trade_corrections_invalidate_decisions(db):
    submit(db,decision(db))
    db.execute('update cc_positions set strike=110')
    assert annotated(db)['tax_review'] and not annotated(db)['review_source']
    db.execute("update cc_positions set status='assigned'")
    assert 'review_key' not in annotated(db)


def test_browser_boundary():
    h={'Host':'localhost:5001','Origin':'http://localhost:5001','Content-Type':'application/json','X-CC-Tax-Review':'1'}
    assert same_origin(h)
    for changed in [{'Origin':'https://other.example'},{'Sec-Fetch-Site':'cross-site'},{'X-CC-Tax-Review':''}]:
        assert not same_origin({**h,**changed})
