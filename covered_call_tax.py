"""Federal capital-account equity calls. Pub 550 ch 4. Never mutate the ledger."""
from collections import defaultdict
from datetime import date, timedelta
import json
import math

from tax_utils import lt_threshold


def qualification(start, expiry, strike, facts):
    """Standard listed investor calls. Use the grant-day ladder, never today's spot."""
    days = (expiry - start).days
    if days <= 30:
        return 'NONQUALIFIED', None, 'TERM_30_OR_LESS'
    if expiry >= lt_threshold(start) and not facts.get('term_exception_verified'):
        return 'UNASSESSED', None, 'EXTENDED_TERM_REVIEW'
    prior, opening = facts.get('prior_close'), facts.get('open')
    if not all(v and math.isfinite(v) and v > 0 for v in (prior, opening)):
        return 'UNASSESSED', None, 'MISSING_GRANT_PRICES'
    price = opening if opening > 1.1 * prior else prior
    if strike < price:
        below = sorted({s for s in facts.get('strikes', []) if 0 < s < price}, reverse=True)
        n = 2 if days > 90 and strike > 50 else 1
        floor = max(.85 * price if price <= 25 else 0, price - 10 if price <= 150 else 0)
        if strike < floor:
            return 'NONQUALIFIED', price, 'DEEP_ITM'
        if len(below) < n or strike not in below:
            return 'UNASSESSED', price, 'CHECK_STRIKE_LADDER'
        if strike < max(floor, below[n - 1]):
            return 'NONQUALIFIED', price, 'DEEP_ITM'
    if facts.get('listed_investor') is not True:
        return 'UNASSESSED', price, 'VERIFY_MARKET_COVERAGE_AND_CAPITAL_STATUS'
    return 'QUALIFIED', price, None


def adjusted_threshold(bought, start, end, state, itm, offsetting):
    threshold = lt_threshold(bought)
    if threshold <= start:
        return threshold
    if state == 'QUALIFIED' and itm:
        return threshold + (end - max(start, bought))
    if state != 'QUALIFIED' and offsetting and bought <= end:
        return lt_threshold(end)
    return threshold


def loss_split(p, facts):
    """Return recognized ST, LT, deferred and review for a closed writer loss."""
    loss = -p['net_premium']
    start, end, expiry = map(date.fromisoformat, (p['opened_date'], p['closed_date'], p['expiry']))
    state, price, reason = qualification(start, expiry, p['strike'], facts)
    itm = bool(price and p['strike'] < price)
    qualified_pair = state == 'QUALIFIED' and facts.get('larger_straddle') is False
    if state == 'UNASSESSED' or facts.get('complex_straddle'):
        return -loss, 0, 0, reason or 'CHECK_COMPLEX_STRADDLE'
    special = facts.get('later_year_gain') and facts.get('days_retained', 30) < 30
    if qualified_pair and (facts.get('later_year_gain') is False or facts.get('days_retained', 0) >= 30):
        deferred = 0
    elif (special and qualified_pair or facts.get('offsetting') is True and not qualified_pair) and 'year_end_gain' in facts:
        if not math.isfinite(facts['year_end_gain']) or facts['year_end_gain'] < 0:
            return -loss, 0, 0, 'CHECK_YEAR_END_GAIN'
        deferred = min(loss, max(0, facts['year_end_gain']))
    elif state == 'NONQUALIFIED' and facts.get('offsetting') is False:
        deferred = 0
    else:
        return -loss, 0, 0, reason or 'CHECK_STRADDLE_AND_YEAR_END'
    recognized = round(deferred-loss, 2)
    # Chapter 4 uses the close date for an ITM qualified call, but the
    # inception date for a straddle whose offsetting stock was already held.
    qcc_itm = state == 'QUALIFIED' and itm and qualified_pair
    straddle = (not qualified_pair and facts.get('offsetting') is True) or special
    if not recognized or not (qcc_itm or straddle):
        return recognized, 0, deferred, None
    shares = p.get('contracts', 1) * 100
    lots = facts.get('lots')
    if not lots and facts.get('purchase_date'):
        lots = [dict(purchase_date=facts['purchase_date'], shares=shares)]
    if (not lots or shares <= 0 or any(l['shares'] <= 0 for l in lots)
            or not math.isclose(sum(l['shares'] for l in lots), shares, abs_tol=1e-6)):
        return recognized, 0, deferred, 'CHECK_STOCK_TERM'
    long = 0
    for lot in lots:
        bought = date.fromisoformat(lot['purchase_date'])
        if bought > start:
            return recognized, 0, deferred, 'CHECK_STOCK_TERM'
        if qcc_itm:
            eligible = end >= adjusted_threshold(bought, start, end, state, True, False)
        else:
            eligible = start >= lt_threshold(bought)
        if eligible:
            long += lot['shares']
    lt = round(recognized * long / shares, 2)
    return round(recognized-lt, 2), lt, deferred, None


def annotate(conn, positions, evidence=None):
    """Group identical deliveries. Do not guess between partial or unmatched sales."""
    if evidence is None:
        from pathlib import Path
        database = conn.execute("PRAGMA database_list").fetchone()[2]
        evidence = {}
        if database:
            path = Path(database).with_name('cc_tax_evidence.json')
            if path.is_file():
                try:
                    loaded = json.loads(path.read_text())
                    for p in positions:
                        key = str(p['id'])
                        item = loaded.get(key, {})
                        trade = [p.get(k) for k in ('ticker','opened_date','expiry','strike','closed_date','net_premium')]
                        if item.get('trade') == trade and isinstance(item.get('facts'), dict):
                            evidence[key] = item['facts']
                except (AttributeError, OSError, ValueError):
                    evidence = {}  # Preserve provisional estimates and review labels.
    groups = defaultdict(list)
    for p in positions:
        net = p.get('net_premium')
        if net is None or p['status'] == 'open':
            continue
        p.update(tax_st=net, tax_lt=0, tax_deferred=0, tax_review=None)
        if p['status'] == 'assigned' or p.get('close_type') == 'assigned':
            groups[p['ticker'], p['closed_date'], p['strike']].append(p)
            p.update(tax_st=0, tax_review='MATCH_ASSIGNMENT_SALE')
        elif net < 0:
            try:
                p['tax_st'], p['tax_lt'], p['tax_deferred'], p['tax_review'] = loss_split(
                    p, evidence.get(str(p['id']), {}))
            except (ValueError, TypeError, KeyError):
                p['tax_review'] = 'CHECK_LOSS_EVIDENCE'
    from cc_tax_review import apply_reviews
    apply_reviews(conn, positions)
    for (ticker, day, strike), calls in groups.items():
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='sell_transactions'").fetchone():
            continue
        rows = conn.execute('SELECT shares_sold,fifo_detail FROM sell_transactions '
                            'WHERE ticker=? AND sell_date=? AND sell_price=? ORDER BY id',
                            (ticker, day, strike)).fetchall()
        shares = sum(p['contracts'] * 100 for p in calls)
        if shares <= 0 or sum(r[0] for r in rows) != shares:
            continue
        try:
            lots = [lot for r in rows for lot in json.loads(r[1])]
            if any(l['term'] not in ('LT', 'ST') or l['shares'] <= 0 for l in lots):
                continue
            if not math.isclose(sum(l['shares'] for l in lots), shares, abs_tol=1e-6):
                continue
            long = sum(l['shares'] for l in lots if l['term'] == 'LT')
            if len(calls) > 1 and 0 < long < shares and len({p['premium_per_contract'] for p in calls}) > 1:
                continue
            for p in calls:
                # Reclassify stock gain as well as premium if the option prevented
                # a lot crossing its anniversary. Preserve raw sale and cash records.
                shift = 0
                review = None
                start = date.fromisoformat(p['opened_date']) if p.get('opened_date') else None
                crossing = [l for l in lots if l['term'] == 'LT' and start and
                            lt_threshold(date.fromisoformat(l['purchase_date'])) > start]
                adjusted = long
                if crossing:
                    facts = evidence.get(str(p['id']), {})
                    state, price, reason = qualification(start, date.fromisoformat(p['expiry']), strike, facts)
                    if (len(calls) != 1 or state == 'UNASSESSED' or
                            state == 'NONQUALIFIED' and 'offsetting' not in facts or
                            state == 'QUALIFIED' and facts.get('larger_straddle') is not False):
                        review = 'CHECK_ASSIGNMENT_HOLDING_PERIOD'
                    elif state == 'QUALIFIED' and strike < price or state == 'NONQUALIFIED' and facts['offsetting']:
                        shift = sum(l['gain'] for l in crossing)
                        adjusted -= sum(l['shares'] for l in crossing)
                lt = round(p['net_premium'] * adjusted / shares, 2) - shift
                p.update(tax_st=round(p['net_premium']-lt, 2), tax_lt=lt, tax_review=review,
                         tax_proceeds=strike*p['contracts']*100+p['net_premium'])
        except (TypeError, KeyError, ValueError):
            continue


def year_totals(conn, year):
    rows = [dict(r) for r in conn.execute('SELECT * FROM cc_positions WHERE closed_date LIKE ?', (year+'-%',))]
    annotate(conn, rows)
    return tuple(sum(p.get(k, 0) for p in rows) for k in ('tax_st', 'tax_lt'))
