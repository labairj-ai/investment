"""Append-only confirmations for covered-call losses, separate from cash trades."""
import hashlib
import json
from urllib.parse import urlsplit


def same_origin(headers):
    origin = urlsplit(headers.get("Origin", ""))
    return (origin.scheme in ("https", "http") and bool(origin.netloc)
            and origin.netloc.lower() == headers.get("Host", "").lower()
            and headers.get("Sec-Fetch-Site", "same-origin") == "same-origin"
            and headers.get("X-CC-Tax-Review") == "1"
            and headers.get("Content-Type", "").split(";")[0] == "application/json")


def trade_key(p):
    fields = ("id", "ticker", "contracts", "strike", "opened_date", "expiry",
              "closed_date", "net_premium", "status", "close_type", "premium_per_contract", "closed_price")
    return hashlib.sha256(json.dumps([p.get(k) for k in fields]).encode()).hexdigest()


def apply_reviews(conn, positions):
    reviews = {}
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='cc_loss_reviews'").fetchone():
        for key, revision, st, lt, deferred, source in conn.execute(
                "SELECT trade_key, revision, st, lt, deferred, source FROM cc_loss_reviews ORDER BY revision"):
            reviews[key] = (revision, st, lt, deferred, source)
    for p in positions:
        if (p.get("status") != "closed" or p.get("close_type") == "assigned"
                or (p.get("net_premium") or 0) >= 0 or not p.get("tax_review")):
            continue
        key = trade_key(p)
        revision, st, lt, deferred, source = reviews.get(key, (0, None, None, None, None))
        p.update(review_key=key, review_revision=revision, review_source=source,
                 review_reason=p["tax_review"])
        if source:
            p.update(tax_st=-st/100, tax_lt=-lt/100, tax_deferred=deferred/100, tax_review=None)


def submit(conn, body):
    from covered_call_tax import annotate
    if not isinstance(body, dict) or type(body.get("id")) is not int:
        raise ValueError("Select a closed call.")
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute("SELECT * FROM cc_positions WHERE id=?", (body["id"],))
        row = cur.fetchone()
        if not row:
            raise ValueError("Trade unavailable. Refresh the dashboard.")
        p = dict(zip([c[0] for c in cur.description], row))
        annotate(conn, [p])
        if (not p.get("review_key") or body.get("key") != p["review_key"]
                or body.get("revision") != p["review_revision"]):
            raise ValueError("Trade or review changed. Refresh before continuing.")
        if body.get("action") == "reopen" and p["review_source"]:
            amounts = [None]*3
            source = None
        elif body.get("action") == "save" and not p["review_source"]:
            source = body.get("source")
            if source not in ("Broker statement", "Tax professional", "Verified records"):
                raise ValueError("Choose the supporting record.")
            amounts = [body.get(k) for k in ("st", "lt", "deferred")]
            if (any(type(n) is not int or n < 0 for n in amounts)
                    or sum(amounts) != round(-p["net_premium"]*100)):
                raise ValueError("Loss amounts must add up to the full loss, in cents.")
        else:
            raise ValueError("Review state changed. Refresh the dashboard.")
        conn.execute("""CREATE TABLE IF NOT EXISTS cc_loss_reviews(
            revision INTEGER PRIMARY KEY, trade_key TEXT NOT NULL, position_id INTEGER NOT NULL,
            st INTEGER, lt INTEGER, deferred INTEGER, source TEXT,
            recorded_at TEXT DEFAULT CURRENT_TIMESTAMP)""")
        conn.execute("INSERT INTO cc_loss_reviews(trade_key,position_id,st,lt,deferred,source) VALUES(?,?,?,?,?,?)",
                     (p["review_key"], p["id"], *amounts, source))
        return {"ok": True}
