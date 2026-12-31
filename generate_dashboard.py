#!/usr/bin/env python3
"""Generate a self-contained HTML investment dashboard from investment.db."""
from __future__ import annotations

import csv
from dashboard_tax_review import REVIEW_PANEL, REVIEW_JS
import html as _html
import json
import os
import sqlite3
import tempfile
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import agent_db
from dashboard_transactions import purchase_markers
from time_utils import now_utc, epoch_to_utc
from pandas.tseries.holiday import USFederalHolidayCalendar
from portfolio_ai import HOLDING_PROFILES
from strategy_config import LAYER_NAMES, LAYER_LABELS, LAYER_TARGETS


def _good_friday(year: int):
    a = year % 19
    b, c = divmod(year, 100)
    d2, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d2 - g + 15) % 30
    i, k = divmod(c, 4)
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day2 = ((h + l - 7 * m + 114) % 31) + 1
    import datetime as _dt
    easter = _dt.date(year, month, day2)
    return easter - _dt.timedelta(days=2)


def _is_market_holiday(d) -> bool:
    from trade_engine.market_calendar import is_trading_day
    return not is_trading_day(d)

_FUND_TICKERS: frozenset[str] = frozenset(
    t for t, v in HOLDING_PROFILES.items() if v.get("is_fund")
)

PROJECT_DIR = Path(__file__).resolve().parent
DB_PATH = PROJECT_DIR / "out" / "investment.db"
HOLDINGS_CSV = PROJECT_DIR / "holdings.csv"
OUT_PATH = PROJECT_DIR / "out" / "dashboard.html"
TZ = ZoneInfo("America/New_York")

def normalize_ticker(t: str) -> str:
    t = str(t).strip().upper().lstrip("$")
    if "." in t:
        left, right = t.split(".", 1)
        if right in {"A", "B", "C", "D"}:
            t = f"{left}-{right}"
    return t

def load_csv_holdings() -> dict:
    """Return {ticker: {shares, avg_cost, layer_label}} from holdings.csv — always current.

    Uses portfolio_positions.load_positions() so multi-lot tickers are correctly
    aggregated with weighted-average cost instead of the last-row-wins bug.
    """
    from portfolio_positions import load_positions
    positions = load_positions(HOLDINGS_CSV)
    return {
        ticker: {
            "shares":    pos.shares,
            "avg_cost":  pos.avg_cost,
            "layer":     pos.layer_label,
            "layer_num": pos.layer,
        }
        for ticker, pos in positions.items()
    }

LAYER_COLORS = {
    "Layer 1: L1 Structural Ballast": "#4A90D9",
    "Layer 2: L2 Cash-Flow Engines":  "#50C878",
    "Layer 3: L3 Compounders":        "#F5A623",
    "Layer 4: L4 Convexity":          "#E74C3C",
    "Layer 5: L5 Shock Absorbers":    "#9B59B6",
}
# The same layer identity colors feed Python-rendered views and browser UI.
LAYER_COLORS_BY_NUM = {
    int(label.split()[1].rstrip(":")): color
    for label, color in LAYER_COLORS.items()
}
LAYER_SHORT = {
    "Layer 1: L1 Structural Ballast": "L1 Structural Ballast",
    "Layer 2: L2 Cash-Flow Engines":  "L2 Cash-Flow Engines",
    "Layer 3: L3 Compounders":        "L3 Compounders",
    "Layer 4: L4 Convexity":          "L4 Convexity",
    "Layer 5: L5 Shock Absorbers":    "L5 Shock Absorbers",
}

def money(x):
    sign = "-" if x < 0 else ""
    return f"{sign}${abs(x):,.0f}"

def pct(x):
    return f"{x:+.2f}%"

def load_data():
    conn = sqlite3.connect(str(DB_PATH))
    try:
        conn.row_factory = sqlite3.Row

        portfolio = [dict(r) for r in conn.execute(
            "SELECT * FROM portfolio_day ORDER BY day"
        )]
        layers = [dict(r) for r in conn.execute(
            "SELECT * FROM layer_day ORDER BY day, layer"
        )]
        holdings = [dict(r) for r in conn.execute(
            "SELECT * FROM holding_day ORDER BY day, layer, ticker"
        )]
    finally:
        conn.close()
    return portfolio, layers, holdings


def rebuild_today_holdings(today_date: str, db_holdings: list[dict], csv_holdings: dict) -> tuple[list[dict], list[dict]]:
    """
    Rebuild today's per-holding and per-layer snapshots using CSV shares (source of
    truth) and DB prices (last newsletter run).  Returns (holdings, layers).
    """
    # ticker -> price from DB (last known close)
    db_prices = {h["ticker"]: h["price"] for h in db_holdings if h["day"] == today_date}
    # ticker -> pre-computed change from DB (uses fast_info.previous_close, so 1-day accurate)
    db_changes = {h["ticker"]: (h["change_dollars"], h["change_pct"])
                  for h in db_holdings if h["day"] == today_date}

    rebuilt = []
    for ticker, meta in csv_holdings.items():
        price = db_prices.get(ticker)
        if price is None:
            continue  # ticker added to CSV but not yet priced — skip gracefully
        shares    = meta["shares"]
        avg_cost  = meta["avg_cost"]
        value     = shares * price
        cost_basis = shares * avg_cost
        rebuilt.append({
            "day":        today_date,
            "ticker":     ticker,
            "layer":      meta["layer"],
            "layer_num":  meta["layer_num"],
            "shares":     shares,
            "avg_cost":   avg_cost,
            "price":      price,
            "value":      value,
            "cost_basis": cost_basis,
        })

    total_value = sum(h["value"] for h in rebuilt)

    for h in rebuilt:
        # Daily change — use stored values (computed with fast_info.previous_close)
        stored = db_changes.get(h["ticker"])
        if stored and stored[0] is not None:
            h["change_dollars"] = stored[0]
            h["change_pct"]     = stored[1] or 0.0
        else:
            h["change_dollars"] = 0.0
            h["change_pct"] = 0.0

        # Total gain vs cost basis
        cost_basis = h["cost_basis"]
        h["total_gain_dollars"] = h["value"] - cost_basis
        h["total_gain_pct"] = ((h["value"] - cost_basis) / cost_basis * 100.0) if cost_basis else 0.0

        h["weight_pct"] = (h["value"] / total_value * 100.0) if total_value else 0.0

    # Rebuild layers by summing per-holding changes
    layer_map: dict[str, dict] = {}
    for h in rebuilt:
        ln = h["layer"]
        if ln not in layer_map:
            layer_map[ln] = {"layer": ln, "value": 0.0, "change_dollars": 0.0}
        layer_map[ln]["value"]         += h["value"]
        layer_map[ln]["change_dollars"] += h["change_dollars"]

    layers = []
    for ln, data in layer_map.items():
        chg = data["change_dollars"]
        pv  = data["value"] - chg
        layers.append({
            "layer": ln,
            "value": data["value"],
            "change_dollars": chg,
            "change_pct": (chg / pv * 100.0) if pv > 0 else 0.0,
            "weight_pct": (data["value"] / total_value * 100.0) if total_value else 0.0,
        })

    layers.sort(key=lambda l: l["layer"])
    return rebuilt, layers, total_value


def _load_macro_scores() -> dict:
    """Return {ticker: {rate_sensitivity, inflation_hedge, dollar_sensitivity, geopolitical_risk, note}} from DB."""
    if not DB_PATH.exists():
        return {}
    try:
        conn = sqlite3.connect(str(DB_PATH), timeout=5)
        try:
            conn.row_factory = sqlite3.Row
            rows = conn.execute("SELECT ticker, scores FROM holding_macro_scores").fetchall()
        finally:
            conn.close()
        result = {}
        for r in rows:
            try:
                result[normalize_ticker(r["ticker"])] = json.loads(r["scores"])
            except Exception:
                pass
        return result
    except Exception:
        return {}


def _load_macro_score_history(limit=60) -> dict:
    """Return {ticker: [{"scores": dict, "date": "YYYY-MM-DD"}, ...]} oldest-first."""
    if not DB_PATH.exists():
        return {}
    try:
        conn = sqlite3.connect(str(DB_PATH), timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                "SELECT ticker, scores, scored_at FROM holding_macro_scores_history ORDER BY scored_at ASC"
            ).fetchall()
        except Exception:
            rows = []
        conn.close()
        result = {}
        for r in rows:
            try:
                result.setdefault(normalize_ticker(r["ticker"]), []).append({
                    "scores": json.loads(r["scores"]),
                    "date":   r["scored_at"][:10],
                })
            except Exception:
                pass
        return {t: entries[-limit:] for t, entries in result.items()}
    except Exception:
        return {}


def _load_macro_health_snapshot() -> dict:
    """Compute current macro health on demand — not coupled to last scoring run (0499)."""
    try:
        from portfolio_ai import compute_macro_health
        return compute_macro_health()
    except Exception:
        return {}


def _load_macro_attribution_html() -> str:
    """Load latest macro_attribution JSON and render a summary snippet (0495)."""
    try:
        attr_files = sorted((DB_PATH.parent).glob("macro_attribution_*.json"), reverse=True)
        if not attr_files:
            return "Exploratory attribution becomes available when enough supported episodes have labeled outcomes. Sample count alone does not establish predictive value."
        latest = json.loads(attr_files[0].read_text())
        analysis = latest.get("analysis", {})
        if analysis.get("status") == "insufficient_data":
            n = analysis.get("n", 0)
            return f"Insufficient data: {n} resolved supported episodes. The exploratory report displays at 60; sample count alone does not establish predictive value."
        n = analysis.get("n", "?")
        lines = [f"<strong>n={n} resolved supported episodes</strong>"]
        bucket = analysis.get("bucket_analysis", {})
        for dim, buckets in bucket.items():
            hi = buckets.get("high_7plus", {}); lo = buckets.get("low_3minus", {})
            hi_alpha = f"{hi.get('mean_alpha', 0):.4f}" if hi.get("mean_alpha") is not None else "—"
            lo_alpha = f"{lo.get('mean_alpha', 0):.4f}" if lo.get("mean_alpha") is not None else "—"
            lines.append(f"{dim}: high(n={hi.get('n',0)}) α={hi_alpha} | low(n={lo.get('n',0)}) α={lo_alpha}")
        ts = attr_files[0].name.replace("macro_attribution_","").replace(".json","")
        lines.append(f"<span style='color:#94a3b8;font-size:11px;'>Generated {ts} — exploratory, no model changes</span>")
        return "<br>".join(lines)
    except Exception as e:
        return f"Error loading attribution data: {e}"


def _load_macro_summary() -> dict | None:
    """Load the most recent AI-generated macro score summary from DB."""
    if not DB_PATH.exists():
        return None
    try:
        conn = sqlite3.connect(str(DB_PATH), timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute(
                "SELECT summary_json, created_at FROM macro_score_summaries ORDER BY id DESC LIMIT 1"
            ).fetchone()
        except Exception:
            row = None
        conn.close()
        if not row:
            return None
        data = json.loads(row["summary_json"])
        data["_created_at"] = row["created_at"][:10]
        return data
    except Exception:
        return None


# Map layer number (int) → full layer key string used in LAYER_COLORS/LAYER_SHORT
_LAYER_NUM_TO_KEY = {
    int(k.split()[1].rstrip(":")): k for k in LAYER_COLORS
}


def _historical_dim_scores(history, dim):
    """Extract list of int scores for `dim` from a ticker's history list (new {scores, date} or legacy dict)."""
    out = []
    for entry in history:
        scores = entry.get("scores", entry) if isinstance(entry, dict) and "scores" in entry else entry
        raw = scores.get(dim)
        val = raw.get('score') if isinstance(raw, dict) else raw
        if isinstance(val, int):
            out.append(val)
    return out


def _score_dot(score, inverted=False) -> str:
    """Return a colored dot HTML element for a macro score (1-10)."""
    if score is None:
        color = "#ccc"
    elif inverted:  # inflation hedge: higher = better (green)
        if score >= 7:   color = "#27ae60"
        elif score >= 4: color = "#e67e22"
        else:            color = "#aaa"
    else:  # rate/dollar/geo: higher = worse (red)
        if score >= 7:   color = "#e74c3c"
        elif score >= 4: color = "#e67e22"
        else:            color = "#27ae60"
    return f'<span style="display:inline-block;width:8px;height:8px;border-radius:50%;background:{color};margin:0 1px;"></span>'


def _extract_score(val):
    """Return int score from {score: N, reason: ...} dict or plain int/None."""
    if isinstance(val, dict):
        return val.get('score')
    return val


def _extract_reason(val):
    """Return reason string from {score: N, reason: ...} dict, or ''."""
    if isinstance(val, dict):
        return val.get('reason', '')
    return ''


def _sparkline_svg(scores, color, w=64, h=18):
    """Return inline SVG sparkline for a list of score ints (oldest→newest), or ''."""
    clean = [s for s in scores if isinstance(s, (int, float))]
    if len(clean) < 2:
        return ''
    n = len(clean)
    pad = 3
    def pt(i, s):
        x = round(pad + i / (n - 1) * (w - 2 * pad), 1)
        y = round(h - pad - max(0, min(1, (s - 1) / 9)) * (h - 2 * pad), 1)
        return f"{x},{y}"
    pts = ' '.join(pt(i, s) for i, s in enumerate(clean))
    last_x, last_y = pt(n - 1, clean[-1]).split(',')
    dot_r = max(2, round(w / 32))
    sw = max(1.5, round(w / 42, 1))
    return (
        f'<svg width="{w}" height="{h}" viewBox="0 0 {w} {h}" '
        f'style="display:inline-block;vertical-align:middle;flex-shrink:0;" title="{len(clean)} scoring runs">'
        f'<polyline points="{pts}" fill="none" stroke="{color}" stroke-width="{sw}" '
        f'stroke-linejoin="round" stroke-linecap="round" opacity="0.8"/>'
        f'<circle cx="{last_x}" cy="{last_y}" r="{dot_r}" fill="{color}"/>'
        f'</svg>'
    )


def _dim_score_color(score, inverted):
    if score is None:
        return '#ccc'
    if inverted:
        return '#27ae60' if score >= 7 else ('#e67e22' if score >= 4 else '#aaa')
    return '#e74c3c' if score >= 7 else ('#e67e22' if score >= 4 else '#27ae60')


def _compute_macro_composite(scores_dict):
    """Roll up 4 macro dimension scores (1–10) into a single 0–100 risk exposure score.
    Higher = lower exposure (better). Risk dims are inverted; benefit dims kept as-is."""
    DIMS = [
        ("rate_sensitivity",   False),  # risk: invert
        ("inflation_hedge",    True),   # benefit: keep
        ("dollar_sensitivity", False),  # risk: invert
        ("geopolitical_risk",  False),  # risk: invert
    ]
    parts = []
    for dim, is_benefit in DIMS:
        score = _extract_score(scores_dict.get(dim))
        if score is None:
            return None
        parts.append((score - 1) / 9 if is_benefit else (10 - score) / 9)
    return round(sum(parts) / len(parts) * 100)


def _composite_color(score) -> str:
    if score is None:
        return '#aaa'
    if score >= 70:
        return '#27ae60'
    if score >= 45:
        return '#e67e22'
    return '#e74c3c'


def _composite_badge(score) -> str:
    """Inline HTML badge for a composite macro risk exposure score (0–100)."""
    if score is None:
        return '<span style="font-size:10px;color:#aaa;margin-left:5px;">—</span>'
    color = _composite_color(score)
    return f'<span style="font-size:11px;font-weight:700;color:{color};margin-left:5px;">{score}</span>'


def _portfolio_health_chip(score) -> str:
    """Static HTML chip showing the portfolio-level macro risk exposure score."""
    if score is None:
        return ''
    color = _composite_color(score)
    label = 'Low Exposure' if score >= 70 else ('Moderate' if score >= 45 else 'High Exposure')
    return (
        f'<div style="display:flex;align-items:center;gap:10px;margin:4px 0 14px;'
        f'padding:8px 12px;background:{color}10;border-radius:8px;border:1px solid {color}30;">'
        f'<span style="font-size:12px;color:#718096;font-weight:500;">Portfolio Macro Risk Exposure</span>'
        f'<span style="font-size:22px;font-weight:800;color:{color};line-height:1;">{score}</span>'
        f'<span style="font-size:11px;color:{color};font-weight:600;">/100</span>'
        f'<span style="font-size:11px;color:#a0aec0;margin-left:2px;">· {label} · value-weighted composite</span>'
        f'</div>'
        f'<div style="margin:-10px 0 10px;"><span style="font-size:10px;color:#a0aec0;">AI structural exposure estimate — not regime-adjusted</span></div>'
    )


def _compute_portfolio_macro_health(holdings_sorted, macro_scores) -> dict:
    """Compute value-weighted composite macro risk exposure score for portfolio and each layer.
    Returns {"portfolio": int|None, "layers": {layer_name: int|None}}."""
    port_value = 0.0
    port_wsum = 0.0
    layer_buckets: dict = {}
    for h in holdings_sorted:
        scores = macro_scores.get(h["ticker"], {})
        composite = _compute_macro_composite(scores)
        if composite is None:
            continue
        v = h.get("value", 0.0)
        port_value += v
        port_wsum += composite * v
        layer = h["layer"]
        if layer not in layer_buckets:
            layer_buckets[layer] = [0.0, 0.0]
        layer_buckets[layer][0] += v
        layer_buckets[layer][1] += composite * v
    portfolio = round(port_wsum / port_value) if port_value > 0 else None
    layers = {
        name: round(vals[1] / vals[0]) if vals[0] > 0 else None
        for name, vals in layer_buckets.items()
    }
    return {"portfolio": portfolio, "layers": layers}


def _dim_panel(label, val, inverted=False, no_reason_fallback='', sparkline='', dim_delta=None):
    """Build the HTML card for one macro dimension in the expanded detail panel."""
    score = _extract_score(val)
    reason = _extract_reason(val) or no_reason_fallback
    color = _dim_score_color(score, inverted)
    score_disp = f"{score}/10" if score is not None else "—"
    delta_html = ''
    if dim_delta is not None and dim_delta != 0:
        better = (dim_delta < 0) if not inverted else (dim_delta > 0)
        dc = '#27ae60' if better else '#e74c3c'
        arrow = '▲' if dim_delta > 0 else '▼'
        delta_html = f'<span style="font-size:10px;color:{dc};margin-left:4px;">{arrow}{abs(dim_delta)}</span>'
    return (
        f'<div style="background:#fff;border-radius:6px;padding:10px 12px;border-left:3px solid {color};">'
        f'<div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:5px;gap:6px;">'
        f'<span style="font-size:11px;font-weight:600;color:#4a5568;flex:1;">{label}</span>'
        f'{sparkline}'
        f'<span style="font-size:14px;font-weight:700;color:{color};white-space:nowrap;">{score_disp}{delta_html}</span>'
        f'</div>'
        f'<div style="font-size:11px;color:#718096;line-height:1.4;">{reason or "&nbsp;"}</div>'
        f'</div>'
    )


_PILLAR_STATUS_COLORS = {
    "STRONG":  "#27ae60",
    "HEALTHY": "#2ecc71",
    "WATCH":   "#f39c12",
    "WARNING": "#e67e22",
    "VIOLATED": "#e74c3c",
    "UNKNOWN": "#a0aec0",
}


def _thesis_badge(ticker: str, thesis_data_map: dict) -> str:
    if ticker in _FUND_TICKERS:
        desc = HOLDING_PROFILES.get(ticker, {}).get("desc", "Passive fund / ETF")
        short_desc = desc.split("(")[1].rstrip(")") if "(" in desc else "passive fund"
        return (
            f'<span style="font-size:10px;padding:2px 8px;background:#edf2f7;border:1px solid #cbd5e0;'
            f'border-radius:4px;color:#718096;font-weight:600;" '
            f'title="{short_desc} — no individual thesis">Fund</span>'
        )
    t = thesis_data_map.get(ticker)
    if not t:
        return (
            f'<button onclick="openThesisModal(\'{ticker}\')" '
            f'style="font-size:10px;padding:2px 8px;background:#a0aec018;border:1px solid #a0aec066;'
            f'border-radius:4px;cursor:pointer;color:#a0aec0;font-weight:600;" '
            f'title="Create investment thesis">Thesis +</button>'
        )
    status = t.get("status")
    if status == "DRAFT":
        return (
            f'<button onclick="openThesisModal(\'{ticker}\')" '
            f'style="font-size:10px;padding:2px 8px;background:#e67e2218;border:1px solid #e67e2266;'
            f'border-radius:4px;cursor:pointer;color:#e67e22;font-weight:600;" '
            f'title="Review thesis draft">Thesis…</button>'
        )
    if status != "ACTIVE":
        return (
            f'<button onclick="openThesisModal(\'{ticker}\')" '
            f'style="font-size:10px;padding:2px 8px;background:#a0aec018;border:1px solid #a0aec066;'
            f'border-radius:4px;cursor:pointer;color:#a0aec0;font-weight:600;" '
            f'title="Create investment thesis">Thesis +</button>'
        )
    health = t.get("health_score")
    critical = t.get("has_critical_violation", False)
    pillars = t.get("pillars", [])
    any_violated = any(p.get("status") == "VIOLATED" for p in pillars)
    if critical or any_violated:
        color, icon = "#e74c3c", "!"
    elif health is None:
        color, icon = "#a0aec0", "?"
    elif health >= 80:
        color, icon = "#27ae60", "✓"
    elif health >= 60:
        color, icon = "#f39c12", "⚠"
    else:
        color, icon = "#e74c3c", "!"
    score_str = f" {health:.0f}" if health is not None else ""
    safe_id = ticker.replace(".", "_").replace("-", "_")
    return (
        f'<button onclick="toggleThesisHealth(\'{safe_id}\')" '
        f'style="font-size:10px;padding:2px 8px;background:{color}18;border:1px solid {color}66;'
        f'border-radius:4px;cursor:pointer;color:{color};font-weight:600;" '
        f'title="Toggle thesis health">Thesis {icon}{score_str}</button>'
    )


def _thesis_health_detail_row(ticker: str, t: dict | None) -> str:
    """Hidden expand row with thesis pillar health, toggled by toggleThesisHealth()."""
    if ticker in _FUND_TICKERS:
        return ""
    if not t or t.get("status") != "ACTIVE":
        return ""
    safe_id = ticker.replace(".", "_").replace("-", "_")
    pillars = t.get("pillars", [])
    health = t.get("health_score")
    critical = t.get("has_critical_violation", False)

    last_eval = max(
        (p["last_evaluated_at"] for p in pillars if p.get("last_evaluated_at")),
        default=None,
    )
    if last_eval:
        try:
            age = now_utc() - epoch_to_utc(float(last_eval))
            h = int(age.total_seconds() // 3600)
            age_str = f"{h}h ago" if h >= 1 else "< 1h ago"
            if h >= 48:
                age_str = f"{h // 24}d ago"
        except Exception:
            age_str = ""
    else:
        age_str = ""

    if health is not None:
        hcol = "#27ae60" if health >= 80 else ("#f39c12" if health >= 60 else "#e74c3c")
        health_html = (
            f'<span style="font-size:18px;font-weight:700;color:{hcol};">{health:.0f}</span>'
            f'<span style="font-size:11px;color:#718096;">/100</span>'
        )
    else:
        health_html = '<span style="font-size:12px;color:#a0aec0;">Not scored</span>'

    age_html = (
        f'<span style="font-size:10px;color:#a0aec0;margin-left:8px;">evaluated {age_str}</span>'
        if age_str else ""
    )

    banner = ""
    if critical:
        banner = (
            '<div style="background:#fef2f2;border:1px solid #e74c3c;border-radius:4px;'
            'padding:6px 12px;margin-bottom:8px;color:#c0392b;font-weight:700;font-size:12px;">'
            '⚠ CRITICAL PILLAR VIOLATED — review thesis immediately</div>'
        )

    if pillars:
        pillar_rows = ""
        for p in pillars:
            st = p.get("status") or "UNKNOWN"
            col = _PILLAR_STATUS_COLORS.get(st, "#a0aec0")
            name = p.get("name", "")
            imp = p.get("importance", 0)
            reason = p.get("reason") or ""
            crit_mark = " ⚑" if p.get("critical") else ""
            display_st = "Not evaluated" if st == "UNKNOWN" else st
            reason_html = (
                f'<div style="font-size:11px;color:#555;margin-top:2px;padding-left:14px;">{reason}</div>'
                if reason else ""
            )
            pillar_rows += (
                f'<div style="padding:5px 0;border-bottom:1px solid #f0f0f0;">'
                f'<span style="color:{col};font-size:14px;vertical-align:middle;margin-right:4px;">●</span>'
                f'<span style="font-weight:600;font-size:12px;">{name}{crit_mark}</span>'
                f'<span style="font-size:11px;color:#718096;margin-left:6px;">{imp}%</span>'
                f'<span style="font-size:10px;font-weight:600;color:{col};margin-left:8px;'
                f'background:{col}18;border:1px solid {col}44;border-radius:3px;padding:1px 5px;">'
                f'{display_st}</span>'
                f'{reason_html}'
                f'</div>'
            )
    else:
        pillar_rows = (
            '<div style="font-size:11px;color:#a0aec0;padding:4px 0;">'
            'No pillars evaluated yet — run thesis monitor agent.</div>'
        )

    return (
        f'<tr class="thesis-health-row" id="thesis-health-{safe_id}" style="display:none;">'
        f'<td colspan="13" style="padding:0;">'
        f'<div style="padding:12px 16px;background:#f6fffe;border-bottom:1px solid #e2e8f0;">'
        f'<div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:8px;">'
        f'<div style="font-size:10px;font-weight:700;color:#a0aec0;letter-spacing:.07em;text-transform:uppercase;">'
        f'Investment Thesis — {ticker}</div>'
        f'<div style="display:flex;align-items:center;">'
        f'{health_html}{age_html}'
        f'<button onclick="openThesisModal(\'{ticker}\')" '
        f'style="margin-left:12px;font-size:10px;padding:2px 8px;background:#f4f6f9;'
        f'border:1px solid #dde;border-radius:4px;cursor:pointer;color:#555;">View / Edit →</button>'
        f'</div></div>'
        f'{banner}'
        f'{pillar_rows}'
        f'</div></td></tr>\n'
    )


def _wow_delta_badge(delta) -> str:
    if delta is None or delta == 0:
        return ''
    if delta > 0:
        return f'<span style="font-size:10px;color:#27ae60;font-weight:600;margin-left:4px;">▲{delta}</span>'
    return f'<span style="font-size:10px;color:#e74c3c;font-weight:600;margin-left:4px;">▼{abs(delta)}</span>'


def _heatmap_cell(score, inverted, delta=None) -> str:
    """One heatmap table cell: colored score chip + WoW arrow."""
    if score is None:
        return '<td style="text-align:center;color:#ccc;font-size:11px;">—</td>'
    color = _dim_score_color(score, inverted)
    delta_html = ''
    if delta is not None and delta != 0:
        better = (delta < 0) if not inverted else (delta > 0)
        dc = '#27ae60' if better else '#e74c3c'
        arrow = '▲' if delta > 0 else '▼'
        delta_html = f'<span style="color:{dc};font-size:9px;margin-left:2px;">{arrow}{abs(delta)}</span>'
    return (
        f'<td style="text-align:center;padding:6px 4px;">'
        f'<span style="display:inline-block;background:{color}18;color:{color};'
        f'border:1px solid {color}44;border-radius:4px;padding:2px 6px;font-size:11px;font-weight:700;">'
        f'{score}</span>{delta_html}</td>'
    )


def _compute_wow_deltas(macro_scores, macro_history) -> dict:
    """Return {ticker: {"composite": delta, dim: delta, ...}} comparing last 2 scoring runs."""
    result = {}
    for ticker, history in macro_history.items():
        if len(history) < 2:
            continue
        prev_scores = history[-2].get("scores", history[-2]) if isinstance(history[-2], dict) else history[-2]
        curr_scores = macro_scores.get(ticker, {})
        deltas = {}
        prev_c = _compute_macro_composite(prev_scores)
        curr_c = _compute_macro_composite(curr_scores)
        if prev_c is not None and curr_c is not None:
            deltas["composite"] = curr_c - prev_c
        for dim in ("rate_sensitivity", "inflation_hedge", "dollar_sensitivity", "geopolitical_risk"):
            pv = _extract_score(prev_scores.get(dim))
            cv = _extract_score(curr_scores.get(dim))
            if pv is not None and cv is not None:
                deltas[dim] = cv - pv
        result[ticker] = deltas
    return result


def _build_macro_trend_data(macro_history, today_holdings_sorted) -> dict:
    """Compute weekly portfolio & layer composite scores for the trend chart."""
    all_dates = sorted(set(
        e["date"] for entries in macro_history.values() for e in entries
        if isinstance(e, dict) and "date" in e
    ))
    if not all_dates:
        return {"dates": [], "portfolio": [], "layers": {}}

    ticker_date_scores: dict = {}
    for ticker, entries in macro_history.items():
        ticker_date_scores[ticker] = {
            e["date"]: e["scores"] for e in entries
            if isinstance(e, dict) and "date" in e
        }

    port_series: list = []
    layer_series: dict = {d: {} for d in all_dates}

    for date in all_dates:
        pv = pw = 0.0
        lbuckets: dict = {}
        for h in today_holdings_sorted:
            scores = ticker_date_scores.get(h["ticker"], {}).get(date)
            if not scores:
                continue
            c = _compute_macro_composite(scores)
            if c is None:
                continue
            v = h.get("value", 0.0)
            pv += v; pw += c * v
            lb = lbuckets.setdefault(h["layer"], [0.0, 0.0])
            lb[0] += v; lb[1] += c * v
        port_series.append(round(pw / pv) if pv > 0 else None)
        for ln, (lv, lw) in lbuckets.items():
            layer_series[date][ln] = round(lw / lv) if lv > 0 else None

    all_layers = sorted(set(ln for ds in layer_series.values() for ln in ds))
    layer_datasets = {
        ln: [layer_series[d].get(ln) for d in all_dates]
        for ln in all_layers
    }
    return {"dates": all_dates, "portfolio": port_series, "layers": layer_datasets}


def _macro_research_progress_html() -> str:
    """Read the existing experiment report; never register or collect during rendering."""
    try:
        from agents.learning.macro_experiment import evaluate
        conn = sqlite3.connect(DB_PATH.resolve().as_uri() + '?mode=ro', uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            report = evaluate(conn)
        finally:
            conn.close()
        state = _html.escape(str(report['evidence_state']).replace('_', ' ').title())
        observed = report['prospective_cohorts']
        changed = report['divergent_cohorts']
        matured = report['matured_divergent']
        excluded = report['excluded_cohorts']
        exclusions = report.get('exclusions', {})
        detail = ', '.join(f"{key}: {n}" for key, n in exclusions.items())
        blockers = report.get('blockers', []) + report.get('risk_blockers', [])
        # Counts make stalled collection visible without another dashboard or alert.
        text = f"Research status: {state} · {observed} comparisons · {changed} changed selections · {matured} mature 63-session pairs · {excluded} excluded."
        if detail:
            text += ' Exclusions: ' + detail + '.'
        if blockers:
            text += ' Waiting on: ' + '; '.join(blockers) + '.'
        mean = report.get('mean_selection_delta')
        if mean is not None:
            text += f" Mean macro-minus-baseline alpha: {mean * 100:+.2f} percentage points."
        ci = report.get('mean_ci')
        if ci is not None:
            text += f" 95% interval: {ci[0] * 100:+.2f} to {ci[1] * 100:+.2f} percentage points."
        return '<p style="font-size:11px;color:#92400e;margin:8px 0;">' + _html.escape(text) + '</p>'
    except Exception:
        return '<p style="font-size:11px;color:#92400e;margin:8px 0;">Research status unavailable — no recommendation influence.</p>'


def _build_regime_stress_section(macro_scores: dict, today_holdings_sorted: list) -> str:
    """Build experimental regime stress vs structural exposure display (0482).
    EXPERIMENTAL — research only. Not used in any trading or risk-gate logic."""
    try:
        import macro_context
        import portfolio_ai as pai
        macro = macro_context.fetch()
        regime = macro.get("regime", {})
        regime_stress = pai.compute_regime_stress(regime)
    except Exception:
        return ''

    if not regime_stress or not macro_scores:
        return ''

    directional = regime.get("directional_states", {})
    stress_bar_html = ""
    STRESS_DIMS = [
        ("rate_stress",   "Rate Stress (signed)",    True),
        ("dollar_stress", "Dollar Stress (signed)",  True),
        ("vol_stress",    "Vol Stress / VIX",        False),
    ]
    for key, label, is_signed in STRESS_DIMS:
        val = regime_stress.get(key)
        if val is None:
            stress_bar_html += (
                f'<div style="display:flex;align-items:center;gap:8px;margin-bottom:4px;">'
                f'<span style="font-size:10px;color:#718096;min-width:110px;">{label}</span>'
                f'<span style="font-size:10px;color:#ccc;">UNKNOWN</span>'
                f'</div>'
            )
            continue
        if is_signed:
            # signed: -1=green(favorable), 0=grey, +1=red(adverse)
            bar_color = "#e74c3c" if val > 0 else ("#38a169" if val < 0 else "#a0aec0")
            bar_pct = round(abs(val) * 100)
            sign_label = f"{val:+.2f}"
        else:
            bar_color = "#f39c12"
            bar_pct = round(val * 100)
            sign_label = f"{bar_pct}%"
        stress_bar_html += (
            f'<div style="display:flex;align-items:center;gap:8px;margin-bottom:4px;">'
            f'<span style="font-size:10px;color:#718096;min-width:110px;">{label}</span>'
            f'<div style="flex:1;height:8px;background:#e2e8f0;border-radius:4px;overflow:hidden;">'
            f'<div style="width:{bar_pct}%;height:100%;background:{bar_color};opacity:0.7;border-radius:4px;transition:width .3s;"></div>'
            f'</div>'
            f'<span style="font-size:10px;font-weight:700;color:{bar_color};min-width:40px;text-align:right;">{sign_label}</span>'
            f'</div>'
        )

    # Per-ticker regime-adjusted risk rows
    tickers = [h["ticker"] for h in today_holdings_sorted if h["ticker"] in macro_scores][:20]
    rows_html = ""
    for ticker in tickers:
        scores = macro_scores[ticker]
        adj = pai.compute_regime_adjusted_risk(scores, regime_stress)
        if adj is None:
            continue
        struct = _compute_macro_composite(scores)

        def _signed_bar(val, color_adverse, color_favorable="#38a169"):
            """Render a signed interaction value. Positive=red(adverse), negative=green(favorable)."""
            if val is None:
                return '<span style="font-size:9px;color:#ccc;">N/A</span>'
            color = color_adverse if val >= 0 else color_favorable
            pct = round(abs(val) * 100)
            sign = f"{val:+.2f}"
            return (
                f'<div style="display:flex;align-items:center;gap:3px;">'
                f'<div style="width:40px;height:5px;background:#e2e8f0;border-radius:3px;overflow:hidden;">'
                f'<div style="width:{pct}%;height:100%;background:{color};opacity:0.75;"></div>'
                f'</div>'
                f'<span style="font-size:9px;color:{color};font-weight:700;">{sign}</span>'
                f'</div>'
            )

        rows_html += (
            f'<tr style="border-bottom:1px solid #f8f8f8;">'
            f'<td style="padding:4px 8px;font-size:11px;font-weight:600;color:#1a2340;">{ticker}</td>'
            f'<td style="padding:4px 8px;text-align:center;">'
            f'<span style="font-size:11px;font-weight:700;color:{_composite_color(struct)};">{struct if struct is not None else "—"}</span>'
            f'</td>'
            f'<td style="padding:4px 8px;">{_signed_bar(adj.get("rate_sensitivity_regime_risk"), "#e74c3c")}</td>'
            f'<td style="padding:4px 8px;">{_signed_bar(adj.get("dollar_sensitivity_regime_risk"), "#3498db")}</td>'
            f'<td style="padding:4px 8px;">{_signed_bar(adj.get("inflation_hedge_regime_risk"), "#e74c3c", "#38a169")}</td>'
            f'</tr>'
        )

    regime_summary = (
        f"Rates {directional.get('rates','—')} · "
        f"Dollar {directional.get('dollar','—')} · "
        f"VIX {directional.get('volatility','—')} · "
        f"Curve {directional.get('curve','—')}"
    )

    return f'''
    <div style="margin-bottom:20px;padding:12px;background:#fff8e7;border:1px solid #fde68a;border-radius:8px;">
      <div style="display:flex;align-items:center;gap:8px;margin-bottom:8px;">
        <span style="font-size:11px;font-weight:700;color:#92400e;text-transform:uppercase;letter-spacing:.05em;">
          ⚗ Experimental: Regime Stress × Structural Exposure
        </span>
        <span style="font-size:10px;color:#b45309;">Research only — not used in any trading logic</span>
      </div>
      <div style="font-size:10px;color:#a0aec0;margin-bottom:10px;">{regime_summary}</div>
      <div style="margin-bottom:12px;">{stress_bar_html}</div>
      <div style="overflow-x:auto;">
        <table style="width:100%;border-collapse:collapse;font-size:11px;">
          <thead>
            <tr style="border-bottom:2px solid #fde68a;">
              <th style="text-align:left;padding:4px 8px;font-size:9px;color:#92400e;">Ticker</th>
              <th style="text-align:center;padding:4px 8px;font-size:9px;color:#92400e;">Structural<br>Health</th>
              <th style="text-align:left;padding:4px 8px;font-size:9px;color:#e74c3c;">Rate<br>Interaction</th>
              <th style="text-align:left;padding:4px 8px;font-size:9px;color:#3498db;">Dollar<br>Interaction</th>
              <th style="text-align:left;padding:4px 8px;font-size:9px;color:#38a169;">Inflation<br>Hedge</th>
            </tr>
          </thead>
          <tbody>{rows_html}</tbody>
        </table>
      </div>
      <div style="font-size:9px;color:#a0aec0;margin-top:8px;">
        Positive interactions = modeled headwinds; negative = modeled tailwinds. Not predicted returns.
      </div>
      {_macro_research_progress_html()}
      <details style="margin-top:12px;border-top:1px solid #fde68a;padding-top:10px;">
        <summary style="cursor:pointer;font-size:12px;font-weight:700;color:#92400e;">How to read these numbers</summary>
        <div style="font-size:12px;line-height:1.7;color:#4a5568;padding:10px 0;max-width:850px;">
          <p><strong>The question:</strong> do recent macro conditions create a headwind or a tailwind for this holding's structural exposures?</p>
          <ul style="padding-left:20px;margin:8px 0;">
            <li><strong>Structural Health (0–100):</strong> higher is a more favorable structural macro profile. It is an AI estimate combining rate, dollar, geopolitical and inflation-hedge scores; it is not regime-adjusted or a return forecast.</li>
            <li><strong>Rate and Dollar Interaction (−1 to +1):</strong> positive means a modeled headwind; negative means a modeled tailwind. Larger absolute values mean a stronger interaction. Dollar headwinds are blue in this table, so read the sign rather than assuming blue means favorable.</li>
            <li><strong>Rate Stress:</strong> the 10-year Treasury yield change over 63 trading days, divided by 150 basis points and capped at −1/+1. Rising yields are positive; falling yields are negative.</li>
            <li><strong>Dollar Stress:</strong> the UUP dollar-proxy percentage change over 63 trading days, divided by 5 percentage points and capped at −1/+1. Strengthening is positive; weakening is negative.</li>
            <li><strong>Inflation Hedge:</strong> the current formula multiplies hedge exposure by the opposite of rate stress. It does not measure inflation directly. This rough proxy is being tested, not assumed reliable.</li>
            <li><strong>VIX stress (0–100%):</strong> a scaled indicator from VIX 15 (0%) to VIX 35 (100%). VIX 25 gives 50%; that is not a crash probability. VIX is context only and does not enter the interaction columns.</li>
            <li><strong>UNKNOWN / N/A:</strong> missing evidence, not a neutral or safe reading. Rows are per holding and do not incorporate position size.</li>
          </ul>
          <p><strong>Example:</strong> rate sensitivity 8/10 becomes (8−1)/9 = 0.78. With rate stress +0.50, Rate Interaction is about +0.39: a modeled rate headwind, not a predicted 39% loss or a probability. Falling-rate stress −0.50 gives −0.39.</p>
          <p style="margin-top:8px;"><strong>Research test:</strong> compare the unchanged candidate ranking with the same ranking adjusted by these signed interactions, using the same evidence available at the time. We track changed selections and their later outcomes. The inflation proxy is part of the test; success is not assumed. The 63-session outcome is primary; 5- and 21-session results are early diagnostics. Elapsed weeks alone do not validate the signal.</p>
          <p style="margin-top:8px;"><strong>Use:</strong> identify exposures to investigate. These numbers do not change recommendations, position sizes, trading decisions or risk gates. Positive evidence would support considering a small recommendation adjustment; adverse evidence supports rejecting the tested rule. Too little evidence or an uncertain result stays inconclusive.</p>
        </div>
      </details>
    </div>'''


def _build_macro_health_card(snap: dict) -> str:
    """Build the Macro Data Health card HTML (0492/0499/0500)."""
    if not snap:
        return ''

    # Portfolio-level coverage (from holding_macro_scores)
    port_cov    = snap.get("portfolio_coverage", {})
    supported   = port_cov.get("supported", snap.get("supported_count", 0))
    unsupported = port_cov.get("unsupported", snap.get("unsupported_count", 0))
    total       = port_cov.get("total", supported + unsupported)
    cov         = port_cov.get("coverage_pct", snap.get("portfolio_coverage_pct", 0.0))
    cov_color   = "#22c55e" if cov >= 80 else ("#f59e0b" if cov >= 50 else "#ef4444")

    weak    = snap.get("weak_beta_count", 0)
    drift   = snap.get("unexplained_drift_count", 0)
    stale_f = snap.get("stale_failed_count", 0)

    # Scorer status
    scorer_status = snap.get("scorer_status", "UNKNOWN")
    last_run      = snap.get("latest_successful_run") or {}
    run_age_h     = last_run.get("age_hours")
    scorer_color  = "#22c55e" if scorer_status == "OK" else ("#ef4444" if scorer_status in ("WARNING","NO_RUNS") else "#94a3b8")
    scorer_label  = f"{run_age_h:.0f}h ago" if run_age_h is not None else scorer_status

    # Validation status (0497)
    val_status   = snap.get("validation_status", "UNKNOWN")
    val_color    = "#22c55e" if val_status == "ACCEPTED" else ("#f59e0b" if val_status == "PRE_ACCEPTANCE" else "#94a3b8")
    val_contract = snap.get("validation_contract") or "—"

    # Episode coverage breakdown — last 30 days (0500)
    ep_cov     = snap.get("episode_coverage_30d") or {}
    ep_warn    = snap.get("episode_coverage_warning", "")
    ep_total   = sum(ep_cov.values()) if ep_cov else 0
    ep_rows    = ""
    state_colors = {
        "company_supported": "#22c55e",
        "fund_unsupported":  "#94a3b8",
        "no_score_available":"#ef4444",
        "stale_score":       "#f59e0b",
        "macro_context_unavailable": "#f59e0b",
        "unknown":           "#94a3b8",
    }
    if ep_cov and ep_total > 0:
        parts = []
        for state in ("company_supported","fund_unsupported","no_score_available",
                      "stale_score","macro_context_unavailable","unknown"):
            cnt = ep_cov.get(state, 0)
            if cnt == 0:
                continue
            pct = 100 * cnt // ep_total
            col = state_colors.get(state, "#94a3b8")
            lbl = state.replace("_", " ")
            parts.append(f'<span style="color:{col};">{lbl}: {cnt} ({pct}%)</span>')
        ep_rows = " &nbsp;|&nbsp; ".join(parts)

    cache_status = snap.get("macro_cache_status", "")
    cache_age    = snap.get("macro_cache_age_hours")
    cache_label  = f"cache {cache_age:.0f}h old" if cache_age is not None else cache_status

    warn_html = f'<div style="color:#ef4444;font-size:11px;margin-top:4px;">{ep_warn}</div>' if ep_warn else ""

    return f'''
  <div style="margin-bottom:14px;padding:10px 14px;background:#f8fafc;border:1px solid #e2e8f0;border-radius:8px;">
    <div style="font-size:11px;font-weight:700;color:#64748b;letter-spacing:.07em;text-transform:uppercase;margin-bottom:6px;">Macro Data Health</div>
    <div style="display:flex;flex-wrap:wrap;gap:18px;font-size:12px;color:#374151;margin-bottom:4px;">
      <span>Holdings coverage: <strong style="color:{cov_color};">{cov:.0f}%</strong> ({supported} company / {unsupported} unsupported of {total})</span>
      <span>Scorer: <strong style="color:{scorer_color};">{scorer_label}</strong></span>
      <span>Validation: <strong style="color:{val_color};">{val_status}</strong> {val_contract if val_status == "ACCEPTED" else ""}</span>
      <span>Weak betas: <strong>{weak}</strong></span>
      <span>Drift: <strong>{drift}</strong></span>
      <span>Stale runs: <strong>{stale_f}</strong></span>
      <span style="color:#94a3b8;">{cache_label}</span>
    </div>
    {f'<div style="font-size:11px;color:#64748b;">Episodes (30d coverage): {ep_rows}</div>' if ep_rows else ''}
    {warn_html}
  </div>'''


def _build_macro_risk_section(macro_scores, macro_history, wow_deltas,
                               trend_data, today_holdings_sorted, portfolio_health,
                               macro_health_snap=None) -> str:
    """Build the full standalone MACRO RISK DASHBOARD section HTML."""
    if not macro_scores:
        return ''

    # Scoring run info
    all_dates = trend_data.get("dates", [])
    run_count  = len(all_dates)
    last_date  = all_dates[-1] if all_dates else "—"

    # ── Portfolio health trend chart ──────────────────────────────────────────
    port_health = portfolio_health.get("portfolio")
    ph_color    = _composite_color(port_health)

    trend_dates_js = json.dumps(all_dates)
    trend_port_js  = json.dumps(trend_data.get("portfolio", []))

    layer_ds_js_parts = []
    for ln, vals in trend_data.get("layers", {}).items():
        lc = LAYER_COLORS.get(ln, "#999")
        short = LAYER_SHORT.get(ln, ln)
        layer_ds_js_parts.append(
            f'{{"label":{json.dumps(short)},"data":{json.dumps(vals)},'
            f'"borderColor":{json.dumps(lc)},"backgroundColor":{json.dumps(lc+"33")},'
            f'"borderDash":[4,3],"borderWidth":1.5,"pointRadius":3,"tension":0.3,"fill":false}}'
        )
    layer_ds_js = "[" + ",".join(layer_ds_js_parts) + "]"

    # WoW summary badges (portfolio + layers)
    port_delta = None
    if len(trend_data.get("portfolio", [])) >= 2:
        p = trend_data["portfolio"]
        if p[-1] is not None and p[-2] is not None:
            port_delta = p[-1] - p[-2]

    layer_wow_html = ""
    for ln, vals in trend_data.get("layers", {}).items():
        if len(vals) >= 2 and vals[-1] is not None and vals[-2] is not None:
            ld = vals[-1] - vals[-2]
            lc = LAYER_COLORS.get(ln, "#999")
            short = LAYER_SHORT.get(ln, ln)
            dc = '#27ae60' if ld >= 0 else '#e74c3c'
            arr = '▲' if ld > 0 else ('▼' if ld < 0 else '=')
            layer_wow_html += (
                f'<div style="display:flex;align-items:center;gap:6px;padding:4px 0;'
                f'border-bottom:1px solid #f0f0f0;">'
                f'<span style="font-size:11px;color:#718096;min-width:110px;">{short}</span>'
                f'<span style="font-size:13px;font-weight:700;color:{_composite_color(vals[-1])};">{vals[-1]}</span>'
                f'<span style="font-size:11px;color:{dc};font-weight:600;">{arr}{abs(ld) if ld else ""}</span>'
                f'</div>'
            )

    trend_section = f'''
    <div style="display:grid;grid-template-columns:1fr 220px;gap:16px;margin-bottom:20px;align-items:start;">
      <div>
        <div style="font-size:11px;font-weight:600;color:#a0aec0;text-transform:uppercase;
                    letter-spacing:.07em;margin-bottom:8px;">Portfolio Composite — Weekly Trend</div>
        <canvas id="macroTrendChart" height="120"
                style="max-height:140px;border-radius:8px;background:#f8f9fa;padding:8px;"></canvas>
      </div>
      <div style="background:#f8f9fa;border-radius:8px;padding:12px 14px;">
        <div style="font-size:10px;font-weight:700;color:#a0aec0;text-transform:uppercase;
                    letter-spacing:.07em;margin-bottom:8px;">Week-over-Week</div>
        <div style="display:flex;align-items:center;gap:8px;padding:6px 0;
                    border-bottom:1px solid #e2e8f0;margin-bottom:6px;">
          <span style="font-size:12px;color:#718096;font-weight:600;min-width:110px;">Portfolio</span>
          <span style="font-size:16px;font-weight:800;color:{ph_color};">{port_health if port_health is not None else "—"}</span>
          {'<span style="font-size:12px;font-weight:700;color:' + ('#27ae60' if (port_delta or 0) >= 0 else '#e74c3c') + ';">' + ('▲' if (port_delta or 0) > 0 else '▼' if (port_delta or 0) < 0 else '') + str(abs(port_delta) if port_delta else '') + '</span>' if port_delta is not None else ''}
        </div>
        {layer_wow_html}
      </div>
    </div>
    <script>
    (function(){{
      var ctx = document.getElementById('macroTrendChart');
      if (!ctx || typeof Chart === 'undefined') return;
      var layerDs = {layer_ds_js};
      new Chart(ctx, {{
        type: 'line',
        data: {{
          labels: {trend_dates_js},
          datasets: [{{
            label: 'Portfolio',
            data: {trend_port_js},
            borderColor: '#1a2340',
            backgroundColor: '#1a234022',
            borderWidth: 2.5,
            pointRadius: 4,
            tension: 0.3,
            fill: false,
          }}].concat(layerDs),
        }},
        options: {{
          responsive: true,
          maintainAspectRatio: true,
          interaction: {{ mode: 'index', intersect: false }},
          plugins: {{
            legend: {{ display: true, position: 'top', labels: {{ font: {{ size: 10 }}, boxWidth: 12, padding: 8 }} }},
            tooltip: {{
              callbacks: {{
                label: function(ctx) {{
                  var v = ctx.parsed.y;
                  return ctx.dataset.label + ': ' + (v !== null && v !== undefined ? v : '—');
                }}
              }}
            }},
          }},
          scales: {{
            y: {{ min: 0, max: 100, ticks: {{ stepSize: 25, font: {{ size: 10 }} }},
                  grid: {{ color: '#f0f0f0' }} }},
            x: {{ ticks: {{ font: {{ size: 10 }} }}, grid: {{ display: false }} }},
          }},
        }},
      }});
    }})();
    </script>'''

    # ── Weekly AI summary ─────────────────────────────────────────────────────
    macro_summary   = _load_macro_summary()
    summary_section = ""
    if macro_summary:
        port_text    = macro_summary.get("portfolio", "")
        layers_text  = macro_summary.get("layers", {})
        scored_date  = macro_summary.get("scored_date") or macro_summary.get("_created_at", "")
        scored_count = macro_summary.get("scored_count", "")

        layer_rows_html = ""
        for layer_num in range(1, 6):
            text = layers_text.get(str(layer_num), "")
            if not text:
                continue
            layer_key = _LAYER_NUM_TO_KEY.get(layer_num)
            if not layer_key:
                continue
            lcolor = LAYER_COLORS.get(layer_key, "#999")
            lshort = LAYER_SHORT.get(layer_key, f"L{layer_num}")
            safe_text = _html.escape(text)
            layer_rows_html += (
                f'<div style="display:flex;gap:10px;padding:8px 0;border-bottom:1px solid #f0f0f0;">'
                f'<div style="flex:0 0 auto;padding-top:2px;">'
                f'<span style="background:{lcolor}20;color:{lcolor};border:1px solid {lcolor}55;'
                f'border-radius:4px;padding:1px 6px;font-size:9px;font-weight:700;white-space:nowrap;">{lshort}</span>'
                f'</div>'
                f'<p style="margin:0;font-size:12px;color:#4a5568;line-height:1.55;">{safe_text}</p>'
                f'</div>'
            )

        if not port_text and not layer_rows_html:
            macro_summary = None  # nothing to render

        if macro_summary:
            safe_port = _html.escape(port_text) if port_text else ""
            count_label = f" · {scored_count} holdings" if scored_count else ""
            summary_section = f'''
    <div style="background:#f8fafc;border-radius:10px;border:1px solid #e2e8f0;
                padding:14px 16px;margin-bottom:20px;">
      <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:10px;">
        <div style="font-size:11px;font-weight:600;color:#a0aec0;text-transform:uppercase;letter-spacing:.07em;">
          Weekly AI Summary
        </div>
        <span style="font-size:10px;color:#a0aec0;">{scored_date}{count_label}</span>
      </div>
      {f'<p style="margin:0 0 10px;font-size:13px;font-weight:600;color:#2d3748;line-height:1.5;">{safe_port}</p>' if safe_port else ""}
      {layer_rows_html}
    </div>'''

    # ── Dimension heatmap ─────────────────────────────────────────────────────
    DIMS = [
        ("rate_sensitivity",   "Rate",      False),
        ("inflation_hedge",    "Inflation", True),
        ("dollar_sensitivity", "Dollar",    False),
        ("geopolitical_risk",  "Geo",       False),
    ]
    tickers_sorted = sorted(
        [h["ticker"] for h in today_holdings_sorted if h["ticker"] in macro_scores],
        key=lambda t: -((_compute_macro_composite(macro_scores[t]) or -1))
    )
    heatmap_rows = ""
    for ticker in tickers_sorted:
        scores = macro_scores[ticker]
        deltas = wow_deltas.get(ticker, {})
        comp = _compute_macro_composite(scores)
        comp_delta = deltas.get("composite")
        comp_color = _composite_color(comp)
        comp_delta_html = ''
        if comp_delta:
            dc = '#27ae60' if comp_delta > 0 else '#e74c3c'
            arr = '▲' if comp_delta > 0 else '▼'
            comp_delta_html = f'<span style="font-size:9px;color:{dc};margin-left:2px;">{arr}{abs(comp_delta)}</span>'
        dim_cells = ""
        for dim, _, inv in DIMS:
            dim_cells += _heatmap_cell(_extract_score(scores.get(dim)), inv, deltas.get(dim))

        heatmap_rows += (
            f'<tr style="border-bottom:1px solid #f4f4f4;">'
            f'<td style="padding:5px 8px;font-weight:600;font-size:12px;color:#1a2340;white-space:nowrap;">{ticker}</td>'
            f'{dim_cells}'
            f'<td style="text-align:center;padding:5px 8px;">'
            f'<span style="font-size:13px;font-weight:800;color:{comp_color};">'
            f'{comp if comp is not None else "—"}</span>{comp_delta_html}</td>'
            f'</tr>\n'
        )

    dim_header_cells = "".join(
        f'<th style="text-align:center;padding:6px 4px;font-size:10px;font-weight:700;'
        f'color:#718096;white-space:nowrap;">{label}<br>'
        f'<span style="font-weight:400;color:#a0aec0;font-size:9px;">{"benefit" if inv else "risk"}</span></th>'
        for _, label, inv in DIMS
    )
    heatmap_section = f'''
    <div style="margin-bottom:20px;">
      <div style="font-size:11px;font-weight:600;color:#a0aec0;text-transform:uppercase;
                  letter-spacing:.07em;margin-bottom:8px;">Dimension Heatmap — All Holdings</div>
      <div style="overflow-x:auto;">
      <table style="width:100%;border-collapse:collapse;font-size:12px;">
        <thead>
          <tr style="border-bottom:2px solid #e2e8f0;">
            <th style="text-align:left;padding:6px 8px;font-size:10px;font-weight:700;color:#718096;">Ticker</th>
            {dim_header_cells}
            <th style="text-align:center;padding:6px 4px;font-size:10px;font-weight:700;color:#718096;">Health<br><span style="font-weight:400;color:#a0aec0;font-size:9px;">0–100</span></th>
          </tr>
        </thead>
        <tbody>{heatmap_rows}</tbody>
      </table>
      </div>
      <div style="font-size:10px;color:#a0aec0;margin-top:6px;">
        Rate, Dollar, Geo: lower score = better (green). Inflation: higher score = better (green). ▲▼ = change from prior run.
      </div>
    </div>'''

    # ── Per-ticker cards ──────────────────────────────────────────────────────
    DIM_CFG = [
        ("rate_sensitivity",   "Rate Sensitivity", False),
        ("inflation_hedge",    "Inflation Hedge",  True),
        ("dollar_sensitivity", "Dollar Sensitivity", False),
        ("geopolitical_risk",  "Geopolitical Risk",  False),
    ]
    cards_sorted = sorted(
        [h for h in today_holdings_sorted if macro_scores.get(h["ticker"])],
        key=lambda h: (h["layer"], -((_compute_macro_composite(macro_scores[h["ticker"]]) or -1)))
    )

    # Group into per-layer sections (dict preserves insertion order, Python 3.7+)
    layer_sections_html = ""
    layer_groups: dict = {}
    for h in cards_sorted:
        layer_groups.setdefault(h["layer"], []).append(h)

    for layer_key in layer_groups:
        holdings_in_layer = layer_groups[layer_key]
        lcolor  = LAYER_COLORS.get(layer_key, "#999")
        lshort  = LAYER_SHORT.get(layer_key, layer_key)
        l_scores = [s for s in
                    [_compute_macro_composite(macro_scores[h["ticker"]]) for h in holdings_in_layer]
                    if s is not None]
        layer_avg       = round(sum(l_scores) / len(l_scores)) if l_scores else None
        layer_avg_color = _composite_color(layer_avg)
        avg_html = (
            f'<span style="font-size:13px;font-weight:700;color:{layer_avg_color};">{layer_avg}</span>'
            f'<span style="font-size:10px;color:#a0aec0;margin-left:2px;">avg</span>'
        ) if layer_avg is not None else ''

        layer_cards_html = ""
        for h in holdings_in_layer:
            ticker    = h["ticker"]
            scores    = macro_scores.get(ticker)
            comp      = _compute_macro_composite(scores)
            comp_color = _composite_color(comp)
            comp_delta = wow_deltas.get(ticker, {}).get("composite")
            comp_delta_html = _wow_delta_badge(comp_delta)
            ticker_hist = macro_history.get(ticker, [])

            dim_cells_html = ""
            for dim, label, inv in DIM_CFG:
                sv = _extract_score(scores.get(dim))
                if sv is None:
                    dim_cells_html += '<div></div>'
                    continue
                dim_color = _dim_score_color(sv, inv)
                fill_pct  = round(sv / 10 * 100)
                sp = _sparkline_svg(_historical_dim_scores(ticker_hist, dim), dim_color, w=40, h=16)
                dim_delta = wow_deltas.get(ticker, {}).get(dim)
                ddelta_html = ''
                if dim_delta is not None and dim_delta != 0:
                    better = (dim_delta < 0) if not inv else (dim_delta > 0)
                    dc  = '#27ae60' if better else '#e74c3c'
                    arr = '▲' if dim_delta > 0 else '▼'
                    ddelta_html = f'<span style="font-size:8px;color:{dc};">{arr}{abs(dim_delta)}</span>'
                dim_cells_html += (
                    f'<div style="background:#f8f9fa;border-radius:6px;padding:5px 7px;min-width:0;overflow:hidden;">'
                    f'<div style="display:flex;align-items:center;gap:3px;margin-bottom:3px;">'
                    f'<span style="font-size:9px;color:#718096;font-weight:600;flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">{label}</span>'
                    f'<div style="display:flex;align-items:center;gap:2px;flex-shrink:0;">'
                    f'{sp}'
                    f'<span style="font-size:10px;font-weight:700;color:{dim_color};white-space:nowrap;">{sv}/10</span>'
                    f'{ddelta_html}'
                    f'</div>'
                    f'</div>'
                    f'<div style="height:4px;background:#e2e8f0;border-radius:2px;overflow:hidden;">'
                    f'<div style="width:{fill_pct}%;height:100%;background:{dim_color};border-radius:2px;opacity:0.85;"></div>'
                    f'</div>'
                    f'</div>'
                )

            layer_cards_html += (
                f'<div style="background:#fff;border-radius:10px;border:1px solid #e8ecf0;'
                f'border-left:4px solid {comp_color};overflow:hidden;">'
                f'<div style="display:flex;align-items:center;gap:10px;padding:10px 12px 8px;">'
                f'<div style="font-size:15px;font-weight:800;color:#1a2340;flex:1;">{ticker}</div>'
                f'<div style="text-align:right;white-space:nowrap;">'
                f'<span style="font-size:22px;font-weight:900;color:{comp_color};line-height:1;">'
                f'{comp if comp is not None else "—"}</span>'
                f'<span style="font-size:10px;color:#a0aec0;">/100{comp_delta_html}</span>'
                f'</div>'
                f'</div>'
                f'<div style="display:grid;grid-template-columns:1fr 1fr;gap:4px;padding:0 8px 8px;">'
                f'{dim_cells_html}'
                f'</div>'
                f'</div>'
            )

        layer_sections_html += (
            f'<div style="margin-bottom:24px;">'
            f'<div style="display:flex;align-items:center;gap:10px;padding:7px 12px;'
            f'background:{lcolor}15;border-radius:7px;border-left:4px solid {lcolor};margin-bottom:10px;">'
            f'<span style="font-size:12px;font-weight:700;color:{lcolor};">{lshort}</span>'
            f'<div style="margin-left:auto;">{avg_html}</div>'
            f'</div>'
            f'<div style="display:grid;grid-template-columns:repeat(auto-fill,minmax(260px,1fr));gap:8px;">'
            f'{layer_cards_html}'
            f'</div>'
            f'</div>'
        )

    if run_count > 0:
        scored_label = f'Last scored {last_date} · {run_count} week{"s" if run_count != 1 else ""} of history'
    else:
        scored_label = 'No scoring data yet'

    regime_stress_section = _build_regime_stress_section(macro_scores, today_holdings_sorted)
    health_card_html = _build_macro_health_card(macro_health_snap or {})

    return f'''
  <!-- Macro Risk Dashboard -->
  <div class="card" id="macro-risk-card">
    <h2 style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:8px;">
      <span>Macro Risk Dashboard</span>
      <span style="font-size:12px;font-weight:400;color:#a0aec0;">{scored_label}</span>
    </h2>
    {health_card_html}
    {trend_section}
    {summary_section}
    {heatmap_section}
    {regime_stress_section}
    <div>
      <div style="font-size:11px;font-weight:600;color:#a0aec0;text-transform:uppercase;
                  letter-spacing:.07em;margin-bottom:12px;">Per-Holding Detail</div>
      {layer_sections_html}
    </div>
  </div>'''


def build_dashboard(portfolio, layers, holdings, *, include_valuation=False):
    today = portfolio[-1] if portfolio else {}
    today_date = today.get("day", "")

    csv_holdings = load_csv_holdings()
    _holdings_mtime = datetime.fromtimestamp(os.path.getmtime(HOLDINGS_CSV), tz=ZoneInfo("America/New_York"))
    holdings_updated_str = _holdings_mtime.strftime("%b %d, %Y %I:%M %p ET")
    today_holdings, today_layers, total_value_csv = rebuild_today_holdings(today_date, holdings, csv_holdings)
    macro_scores = _load_macro_scores()
    macro_history = _load_macro_score_history()
    macro_health_snap = _load_macro_health_snapshot()

    today_holdings_sorted = sorted(today_holdings, key=lambda h: (h["layer"], -h["value"]))
    portfolio_health = _compute_portfolio_macro_health(today_holdings_sorted, macro_scores)

    # Load thesis data for all held tickers (health score + pillars for inline cards)
    thesis_data_map: dict[str, dict] = {}
    for h in today_holdings_sorted:
        t = agent_db.get_thesis(h["ticker"])
        if t:
            thesis_data_map[h["ticker"]] = t
    wow_deltas  = _compute_wow_deltas(macro_scores, macro_history)
    trend_data  = _build_macro_trend_data(macro_history, today_holdings_sorted)
    macro_risk_section = _build_macro_risk_section(
        macro_scores, macro_history, wow_deltas, trend_data,
        today_holdings_sorted, portfolio_health, macro_health_snap,
    )

    from portfolio_valuation import value_portfolio
    from cc_broker_quotes import load as load_broker_quotes
    from portfolio_value_history import historical_values
    _valuation_conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=5)
    try:
        _valuation_conn.execute('BEGIN')
        valuation = value_portfolio(_valuation_conn, total_value_csv, today_date,
                                    broker_quotes=load_broker_quotes(OUT_PATH.parent / 'cc-broker-quotes.json'))
        value_history = historical_values(_valuation_conn, portfolio)
    finally:
        _valuation_conn.close()
    total_v = valuation["net_value"]
    display_v = total_v if total_v is not None else valuation["partial_net_value"]
    if display_v is None:
        display_v = valuation["gross_stock_value"]
    display_pct = min(100., max(0., display_v / 2_000_000 * 100)) if display_v is not None else 0.
    coverage = f"{valuation['priced_count']}/{valuation['open_count']} calls priced"
    partial_value = total_v is None and valuation['partial_net_value'] is not None
    display_label = 'Tracked Net Value · estimate' if total_v is not None else (f'Tracked value · {coverage}' if partial_value else 'Stock value · option adjustment incomplete')
    display_basis = 'current · tracked net estimate' if total_v is not None else (f'partial net estimate · {coverage}' if partial_value else 'stock value · option adjustment incomplete')
    display_components = f'Stocks ${total_value_csv:,.2f}'
    if valuation['known_call_liability'] is not None:
        display_components += f" · Known CC liability ${valuation['known_call_liability']:,.2f}"
    valuation_note = (
        f"{valuation['priced_count']}/{valuation['open_count']} open calls priced · "
        f"session {valuation['session']}. "
        + (f"Call liability {money(valuation['call_liability'])}. " if valuation['complete'] else
           "Partial estimate excludes unpriced liabilities: " + "; ".join(valuation['issues']) + ". ")
        + "Estimate excludes cash and untracked instruments."
        + " Uses a reported mark when available, otherwise bid/ask midpoint."
        + (" Quotes observed " + ", ".join(sorted(set(valuation['observations']))) + "."
           if valuation['observations'] else "")
    )
    valuation_note += ' ' + '; '.join(f"{call['ticker']} #{call['position_id']}: ${call['liability']:,.2f}" for call in valuation['priced_calls'])
    if not valuation['complete'] and any('QUOTE' in issue for issue in valuation['issues']):
        valuation_note += ' Missing feed coverage can be filled with a dated broker bid/ask quote for the exact contract.'
    if valuation['broker_quote_positions']:
        valuation_note += " User-supplied broker midpoint: " + ", ".join(valuation['broker_quote_positions']) + ". Dated quote; normal freshness limits apply."
    total_chg = sum(h["change_dollars"] for h in today_holdings)
    prev_total = total_value_csv - total_chg
    total_chg_pct = (total_chg / prev_total * 100.0) if prev_total else 0.0
    spy_chg = today.get("spy_change_pct", 0)

    # Market-closed days (weekends + US holidays): no price movement occurred today,
    # so daily change should be $0 / 0%.  The stored change_dollars reflects the last
    # trading session's move, not today's — clear it for display purposes only.
    _today_dt = datetime.now(ZoneInfo("America/New_York")).date()
    if _today_dt.weekday() >= 5 or _is_market_holiday(_today_dt):
        total_chg = 0.0
        total_chg_pct = 0.0
        spy_chg = 0.0
        for _h in today_holdings:
            _h["change_dollars"] = 0.0
            _h["change_pct"] = 0.0
        for _l in today_layers:
            _l["change_dollars"] = 0.0
            _l["change_pct"] = 0.0

    # ---- portfolio history chart data ----
    # TWR is computed over ALL rows (including weekends/holidays) so that
    # intermediate price snapshots bridge multi-day gaps correctly — without
    # them the algorithm sees large unexplained jumps and misclassifies
    # genuine market returns as capital flows.  Weekend spy_change_pct values
    # were zeroed at write time (send_newsletter_main.py) so compounding them
    # contributes exactly 1.0 (no inflation).  The display is then subsampled
    # to trading days only for a clean chart x-axis.
    import datetime as _dt_mod

    # Step 1: TWR over all rows.
    # Pre-load sell proceeds by date so that sells too small to cross the
    # unreliable-CF threshold are still detected as capital outflows rather
    # than being misread as market losses (which would erase realized gains).
    _sell_proceeds_by_day: dict[str, float] = {}
    _txn_markers: list[dict] = []
    try:
        _spconn = sqlite3.connect(str(DB_PATH), timeout=5)
        try:
            for _spr in _spconn.execute(
                "SELECT sell_date, shares_sold * sell_price, ticker, shares_sold, sell_price FROM sell_transactions"
            ):
                _spd, _spp = _spr[0], float(_spr[1])
                _sell_proceeds_by_day[_spd] = _sell_proceeds_by_day.get(_spd, 0.0) + _spp
                if float(_spr[1]) >= 500:
                    _txn_markers.append({"date": _spr[0], "type": "sell", "ticker": _spr[2], "shares": float(_spr[3]), "price": float(_spr[4])})
            _txn_markers.extend(purchase_markers(_spconn))
        finally:
            _spconn.close()
    except Exception:
        pass

    _twr_cum_by_day: dict[str, float] = {}
    _twr_factor = 1.0
    _sub_start  = portfolio[0]["total_value"] if portfolio else 1.0
    _twr_cum_by_day[portfolio[0]["day"]] = 0.0
    for _i in range(1, len(portfolio)):
        _prev = portfolio[_i - 1]["total_value"]
        _curr = portfolio[_i]["total_value"]
        _pchg = portfolio[_i].get("total_change_dollars", 0) or 0
        actual_delta = _curr - _prev
        if abs(actual_delta) > 1.0:
            _val_ex_cf    = _prev + _pchg
            _cf           = _curr - _val_ex_cf
            _pchg_reliable = _pchg != 0 and abs(_pchg) >= abs(actual_delta) * 0.10
            # When a sell was recorded on this day or the prior day and the
            # implied negative flow is at least 30% of the sell proceeds, use
            # the tighter reliable threshold so the outflow is detected even
            # when daily_change is small relative to the sold position's value.
            _d0 = portfolio[_i]["day"]
            _d1 = portfolio[_i - 1]["day"]
            _known_sell = (_sell_proceeds_by_day.get(_d0, 0.0)
                           + _sell_proceeds_by_day.get(_d1, 0.0))
            _sell_confirms_flow = (
                _known_sell > 100
                and _cf < 0
                and abs(_cf) >= 0.3 * _known_sell
            )
            _threshold    = (max(1000.0, 0.005 * _prev)
                             if (_pchg_reliable or _sell_confirms_flow)
                             else max(10000.0, 0.05 * _prev))
            if abs(_cf) > _threshold:
                if _sub_start:
                    _twr_factor *= _val_ex_cf / _sub_start
                _sub_start = _curr
        _within = (_curr / _sub_start) if _sub_start else 1.0
        _twr_cum_by_day[portfolio[_i]["day"]] = round((_twr_factor * _within - 1) * 100, 4)

    # Step 2: Subsample to trading days for display.
    _chart_rows = [
        r for r in portfolio
        if not _is_market_holiday(_dt_mod.date.fromisoformat(r["day"]))
    ]

    # Step 3: SPY cumulative — fetch actual unadjusted closing prices so the
    # result is cross-checkable against any financial source and immune to
    # newsletter gaps (which would lose daily changes during outages).
    # Formula: (spy_close[date] / spy_close[start_date] - 1) × 100.
    _spy_start_day = portfolio[0]["day"] if portfolio else None
    _spy_prices: dict[str, float] = {}
    if _chart_rows:
        try:
            import yfinance as _yf
            _spy_last_day = _chart_rows[-1]["day"]
            # History's end date is exclusive.
            _spy_end = (_dt_mod.date.fromisoformat(_spy_last_day)
                        + _dt_mod.timedelta(days=1)).isoformat()
            _spy_ticker = _yf.Ticker("SPY")
            _spy_hist = _spy_ticker.history(
                start=_spy_start_day, end=_spy_end, auto_adjust=False
            )
            for _ts, _px in _spy_hist["Close"].dropna().items():
                _spy_prices[str(_ts.date())] = float(_px)
            if _spy_last_day not in _spy_prices and _spy_last_day != _spy_start_day:
                # Yahoo can omit the latest close from a long history request.
                _spy_latest = _spy_ticker.history(
                    start=_spy_last_day, end=_spy_end, auto_adjust=False
                )
                for _ts, _px in _spy_latest["Close"].dropna().items():
                    if _ts.date().isoformat() == _spy_last_day:
                        _spy_prices[_spy_last_day] = float(_px)
        except Exception:
            pass

    _spy_start_px = _spy_prices.get(_spy_start_day, 0.0)

    port_dates   = [r["day"]              for r in _chart_rows]
    port_values  = [r["total_value"]      for r in _chart_rows]
    _net_history = {r['day']:r for r in value_history}
    history_net_values = [_net_history[d]['net_value'] for d in port_dates]
    history_coverage = [f"{_net_history[d]['priced_count']}/{_net_history[d]['open_count']} calls priced"
                        for d in port_dates]
    history_complete = sum(v is not None for v in history_net_values)
    port_chg_pct = [r["total_change_pct"] for r in _chart_rows]
    spy_chg_pct  = [r["spy_change_pct"]   for r in _chart_rows]
    port_cum     = [_twr_cum_by_day.get(r["day"], 0.0) for r in _chart_rows]

    spy_cum: list[float] = []
    _spy_last = 0.0
    for _r in _chart_rows:
        _px = _spy_prices.get(_r["day"])
        if _px and _spy_start_px:
            _spy_last = round((_px / _spy_start_px - 1) * 100, 4)
        spy_cum.append(_spy_last)

    # ---- layer weight history ----
    all_layer_names = sorted(set(l["layer"] for l in layers))
    layer_weight_by_date = {}
    for l in layers:
        d = l["day"]
        if d not in layer_weight_by_date:
            layer_weight_by_date[d] = {}
        layer_weight_by_date[d][l["layer"]] = l["weight_pct"]

    layer_weight_datasets = []
    for ln in all_layer_names:
        layer_weight_datasets.append({
            "label": LAYER_SHORT.get(ln, ln),
            "data": [layer_weight_by_date.get(d, {}).get(ln, 0) for d in port_dates],
            "backgroundColor": LAYER_COLORS.get(ln, "#999"),
            "borderColor": LAYER_COLORS.get(ln, "#999"),
            "fill": False,
            "tension": 0.3,
            "pointRadius": 2,
        })

    # ---- today pie ----
    pie_labels = [LAYER_SHORT.get(l["layer"], l["layer"]) for l in today_layers]
    pie_values = [l["value"] for l in today_layers]
    pie_colors = [LAYER_COLORS.get(l["layer"], "#999") for l in today_layers]

    # ---- today layer bar ----
    layer_bar_labels = [LAYER_SHORT.get(l["layer"], l["layer"]) for l in today_layers]
    layer_bar_chg = [round(l["change_pct"], 3) for l in today_layers]
    layer_bar_colors = [
        "#27ae60" if v >= 0 else "#e74c3c"
        for v in layer_bar_chg
    ]

    # ---- flags ----
    LAYER_GROSS_DOMINANCE_PCT = 50.0
    HOLDING_GROSS_DOMINANCE_PCT = 25.0
    flags = []
    total_change = total_chg

    gross_layers = sum(abs(l["change_dollars"]) for l in today_layers)
    if gross_layers > 1e-9:
        top_l = max(today_layers, key=lambda l: abs(l["change_dollars"]))
        share = abs(top_l["change_dollars"]) / gross_layers * 100
        if share > LAYER_GROSS_DOMINANCE_PCT:
            net_txt = f" (net contribution: {pct((top_l['change_dollars']/total_change)*100)})" if abs(total_change) > 1e-9 else ""
            flags.append(f"⚠️ {top_l['layer']} drove {share:.1f}% of today's gross movement{net_txt}.")

    gross_holdings = sum(abs(h["change_dollars"]) for h in today_holdings)
    if gross_holdings > 1e-9:
        top_h = max(today_holdings, key=lambda h: abs(h["change_dollars"]))
        share = abs(top_h["change_dollars"]) / gross_holdings * 100
        if share > HOLDING_GROSS_DOMINANCE_PCT:
            net_txt = f" (net contribution: {pct((top_h['change_dollars']/total_change)*100)})" if abs(total_change) > 1e-9 else ""
            flags.append(f"⚠️ {top_h['ticker']} drove {share:.1f}% of today's gross movement{net_txt}.")

    flags_html = ""
    if flags:
        flags_html = '<div class="flags">' + "".join(f'<div class="flag">{f}</div>' for f in flags) + "</div>"

    anchor = "process-consistent" if not flags else "process-stressed"
    anchor_color = "#27ae60" if not flags else "#e67e22"

    # ---- holdings table rows ----
    holdings_rows = ""
    prev_layer = None
    for h in today_holdings_sorted:
        if h["layer"] != prev_layer:
            lcolor = LAYER_COLORS.get(h["layer"], "#999")
            layer_composite = portfolio_health["layers"].get(h["layer"])
            layer_health_html = (
                f'<span style="float:right;font-size:11px;font-weight:400;color:#718096;">'
                f'Macro Risk Exposure {_composite_badge(layer_composite)}</span>'
            )
            holdings_rows += f'<tr class="layer-header"><td colspan="13" style="background:{lcolor}22;border-left:4px solid {lcolor};padding:6px 10px;font-weight:600;color:#333">{h["layer"]}{layer_health_html}</td></tr>\n'
            prev_layer = h["layer"]
        daily_class = "pos" if h["change_pct"] >= 0 else "neg"
        gain_class  = "pos" if h["total_gain_pct"] >= 0 else "neg"
        # Macro scores cell
        ticker_scores = macro_scores.get(h["ticker"], {})
        safe_id = h["ticker"].replace(".", "_")
        # 0504: fund/ETF receives unsupported record — render badge, skip score panels
        if ticker_scores and (ticker_scores.get("evidence_quality") == "unsupported"
                              or ticker_scores.get("macro_supported") is False
                              or ticker_scores.get("is_fund")):
            _tk_title = h["ticker"]
            macro_cell = (
                f'<td class="col-hide-sm" style="white-space:nowrap;" '
                f'title="{_tk_title} is an ETF/fund — structural scores not supported">'
                f'<span style="font-size:10px;color:#94a3b8;font-style:italic;">Unsupported&nbsp;—&nbsp;Fund/ETF</span>'
                f'</td>'
            )
            detail_row = ''
        elif ticker_scores:
            rate = ticker_scores.get("rate_sensitivity")
            infl = ticker_scores.get("inflation_hedge")
            dlr  = ticker_scores.get("dollar_sensitivity")
            geo  = ticker_scores.get("geopolitical_risk")
            note = ticker_scores.get("note", "")
            rate_v = _extract_score(rate)
            infl_v = _extract_score(infl)
            dlr_v  = _extract_score(dlr)
            geo_v  = _extract_score(geo)
            composite_score = _compute_macro_composite(ticker_scores)
            ticker_wow = wow_deltas.get(h["ticker"], {})
            comp_delta = ticker_wow.get("composite")
            wow_html = _wow_delta_badge(comp_delta)
            macro_cell = (
                f'<td class="col-hide-sm" onclick="toggleMacroDetail(\'{safe_id}\')" '
                f'style="cursor:pointer;white-space:nowrap;" title="Macro Health (higher means lower exposure): {composite_score if composite_score is not None else "—"}/100 · Click for details">'
                f'{_composite_badge(composite_score)}{wow_html}</td>'
            )
            # Build sparklines from history (larger for expand panel)
            ticker_hist = macro_history.get(h["ticker"], [])
            rate_sp = _sparkline_svg(_historical_dim_scores(ticker_hist, "rate_sensitivity"),  _dim_score_color(rate_v, False), w=100, h=24)
            infl_sp = _sparkline_svg(_historical_dim_scores(ticker_hist, "inflation_hedge"),   _dim_score_color(infl_v, True),  w=100, h=24)
            dlr_sp  = _sparkline_svg(_historical_dim_scores(ticker_hist, "dollar_sensitivity"),_dim_score_color(dlr_v,  False), w=100, h=24)
            geo_sp  = _sparkline_svg(_historical_dim_scores(ticker_hist, "geopolitical_risk"), _dim_score_color(geo_v,  False), w=100, h=24)
            # Build detail expand row (with per-dim WoW deltas)
            ticker_wow = wow_deltas.get(h["ticker"], {})
            detail_html = (
                _dim_panel("Rate Sensitivity",  rate, inverted=False, sparkline=rate_sp, dim_delta=ticker_wow.get("rate_sensitivity")) +
                _dim_panel("Inflation Hedge",   infl, inverted=True,  sparkline=infl_sp, dim_delta=ticker_wow.get("inflation_hedge")) +
                _dim_panel("Dollar Sensitivity", dlr,  inverted=False, sparkline=dlr_sp, dim_delta=ticker_wow.get("dollar_sensitivity")) +
                _dim_panel("Geopolitical Risk",  geo,  inverted=False, sparkline=geo_sp, dim_delta=ticker_wow.get("geopolitical_risk"))
            )
            run_count = len(ticker_hist)
            history_note = f' · {run_count} week{"s" if run_count != 1 else ""} of history' if run_count else ''
            note_html = f'<div style="font-size:11px;color:#718096;border-top:1px solid #e2e8f0;padding-top:6px;margin-top:2px;line-height:1.4;"><strong>Summary:</strong> {note}</div>' if note else ''
            detail_row = (
                f'<tr class="macro-detail-row" id="macro-detail-{safe_id}" style="display:none;">'
                f'<td colspan="13" style="padding:0;">'
                f'<div style="padding:12px 16px;background:#f8f9fa;border-bottom:1px solid #e2e8f0;">'
                f'<div style="font-size:10px;font-weight:700;color:#a0aec0;letter-spacing:.07em;text-transform:uppercase;margin-bottom:8px;">Macro Risk — {h["ticker"]}{history_note}</div>'
                f'<div style="display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-bottom:8px;">{detail_html}</div>'
                f'{note_html}'
                f'</div></td></tr>\n'
            )
        else:
            macro_cell = '<td class="col-hide-sm" style="color:#ccc;font-size:10px;">—</td>'
            detail_row = ''
        if ticker_scores:
            ticker_cell = (
                f'<td onclick="toggleMacroDetail(\'{safe_id}\')" style="cursor:pointer;" title="Tap for macro details">'
                f'{h["ticker"]}<span class="macro-mobile-hint">ⓘ</span></td>'
            )
        else:
            ticker_cell = f'<td>{h["ticker"]}</td>'
        holdings_rows += f"""<tr>
          {ticker_cell}
          <td class="col-hide-sm">{h["shares"]:,.2f}</td>
          <td class="col-hide-sm">${h["avg_cost"]:,.2f}</td>
          <td>${h["price"]:,.2f}</td>
          <td>{money(h["value"])}</td>
          <td class="holding-gain {gain_class}">{pct(h["total_gain_pct"])} <span id="stlt-{h["ticker"]}"></span></td>
          <td class="{daily_class}">{pct(h["change_pct"])}</td>
          <td class="col-hide-sm">{h["weight_pct"]:.1f}%</td>
          <td class="col-hide-sm" id="earn-{h["ticker"]}" style="font-size:12px;color:#7f8c8d;">—</td>
          <td><span onclick="openLayerModal('{h["ticker"]}', {h["layer_num"]})"
            style="cursor:pointer;background:{lcolor}18;color:{lcolor};border:1px solid {lcolor}66;border-radius:4px;padding:2px 8px;font-size:10px;font-weight:700;white-space:nowrap;"
            title="Click to reassign layer">L{h["layer_num"]}</span></td>
          <td class="col-hide-sm"><button onclick="openLotsModal('{h["ticker"]}', {h["price"]:.4f})" style="font-size:10px;padding:2px 8px;background:#f4f6f9;border:1px solid #dde;border-radius:4px;cursor:pointer;color:#555;" title="View / edit tax lots">Lots</button></td>
          <td class="col-hide-sm">{_thesis_badge(h["ticker"], thesis_data_map)}</td>
          {macro_cell}
        </tr>\n""" + _thesis_health_detail_row(h["ticker"], thesis_data_map.get(h["ticker"])) + detail_row

    # ---- layer summary rows ----
    layer_rows = ""
    for l in today_layers:
        lcolor    = LAYER_COLORS.get(l["layer"], "#999")
        chg_class = "pos" if l["change_pct"] >= 0 else "neg"
        layer_num = l["layer"].split()[1].rstrip(":")  # "Layer 3: ..." → "3"
        layer_rows += f"""<tr>
          <td><span class="dot" style="background:{lcolor}"></span>{LAYER_SHORT.get(l["layer"], l["layer"])}</td>
          <td>{money(l["value"])}</td>
          <td>{l["weight_pct"]:.1f}%</td>
          <td class="{chg_class}">{money(l["change_dollars"])}</td>
          <td class="{chg_class}">{pct(l["change_pct"])}</td>
          <td id="layer-earn-{layer_num}" style="font-size:12px;color:#7f8c8d;">—</td>
        </tr>\n"""

    # ---- JSON for charts ----
    layer_weights_by_num = {}
    for _l in today_layers:
        try:
            _n = int(_l["layer"].split()[1].rstrip(":"))
            layer_weights_by_num[_n] = {"weight": round(_l["weight_pct"], 2), "value": round(_l["value"], 2)}
        except Exception:
            pass

    l4_positions = [
        {"ticker": h["ticker"], "value": round(h["value"], 2), "weight": round(h["value"] / total_value_csv * 100, 2) if total_value_csv else 0}
        for h in today_holdings if h.get("layer_num") == 4
    ]

    layer_targets_data = LAYER_TARGETS

    chart_data = json.dumps({
        "dates": port_dates,
        "portValues": port_values,
        "historyNetValues": history_net_values,
        "historyCoverage": history_coverage,
        "portCum": port_cum,
        "spyCum": spy_cum,
        "portChgPct": port_chg_pct,
        "spyChgPct": spy_chg_pct,
        "pieLabels": pie_labels,
        "pieValues": pie_values,
        "pieColors": pie_colors,
        "layerBarLabels": layer_bar_labels,
        "layerBarChg": layer_bar_chg,
        "layerBarColors": layer_bar_colors,
        "layerWeightDatasets": layer_weight_datasets,
        "layerWeightsByNum":   layer_weights_by_num,
        "layerTargets":        layer_targets_data,
        "layerColorsByNum":    LAYER_COLORS_BY_NUM,
        "l4Positions":         l4_positions,
        "totalValue":          total_v,
        "grossStockValue":     round(total_value_csv, 2),
        "valuation":          valuation,
        "holdings":            [{"ticker": h["ticker"], "layer": h["layer_num"]} for h in today_holdings],
        "txns":                _txn_markers,
    }, default=float)

    # Covered call ticker dropdown — all holdings sorted alphabetically
    cc_ticker_options = "\n        ".join(
        f'<option value="{h["ticker"]}">{h["ticker"]} ({h["shares"]:,.0f} shares)</option>'
        for h in sorted(today_holdings, key=lambda x: x["ticker"])
        if h["shares"] >= 100
    )

    # Total gain vs cost basis
    total_cost_basis  = sum(h["cost_basis"] for h in today_holdings)
    total_gain_dollars = total_value_csv - total_cost_basis
    total_gain_pct     = (total_gain_dollars / total_cost_basis * 100.0) if total_cost_basis else 0.0
    gain_class_main    = "pos" if total_gain_dollars >= 0 else "neg"

    # ---- CC income KPI ----
    cc_ytd = 0.0
    cc_lifetime = 0.0
    cc_trade_count = 0
    try:
        _cc_conn = sqlite3.connect(str(DB_PATH), timeout=5)
        try:
            _cc_conn.row_factory = sqlite3.Row
            _cur_year = today_date[:4] if today_date else str(datetime.now(TZ).year)
            _ytd = _cc_conn.execute(
                """SELECT sum(net_premium) as t FROM cc_positions
               WHERE status IN ('closed','expired','assigned')
                 AND net_premium IS NOT NULL
                 AND COALESCE(closed_date, expiry) LIKE ?""",
                (f"{_cur_year}%",)
            ).fetchone()
            _life = _cc_conn.execute(
                """SELECT sum(net_premium) as t, count(*) as n FROM cc_positions
               WHERE status IN ('closed','expired','assigned')
                 AND net_premium IS NOT NULL"""
            ).fetchone()
        finally:
            _cc_conn.close()
        cc_ytd        = float(_ytd["t"]  or 0)
        cc_lifetime   = float(_life["t"] or 0)
        cc_trade_count = int(_life["n"]  or 0)
    except Exception:
        pass

    # Macro attribution stub (0495) — load latest result if available
    macro_attr_html = _load_macro_attribution_html()

    from site_help import render_glossary, help_assets
    from dashboard_cc_income import income_assets
    from dashboard_advisor import advisor_assets
    valuation_js = (PROJECT_DIR / 'static' / 'portfolio_valuation.js').read_text()
    generated_at = datetime.now(TZ).strftime("%A, %B %d, %Y at %I:%M %p ET")
    chg_class_main = "pos" if total_chg >= 0 else "neg"
    spy_class = "pos" if spy_chg >= 0 else "neg"
    _btn_style = "padding:3px 9px;border-radius:12px;border:1px solid #dde;background:#f5f6fa;color:#555;font-size:11px;font-weight:600;cursor:pointer;transition:all .15s"
    wt_tf_buttons_html = "".join(
        f'<button class="wt-tf" data-tf="{tf}" style="{_btn_style}" onclick="setWeightTf(this)">{tf}</button>'
        for tf in ["1M", "3M", "6M", "YTD", "1Y", "All"]
    )
    cum_tf_buttons_html = "".join(
        f'<button class="cum-tf" data-tf="{tf}" style="{_btn_style}" onclick="setCumTf(this)">{tf}</button>'
        for tf in ["1M", "3M", "6M", "YTD", "1Y", "All"]
    )

    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Investment Dashboard — {today_date}</title>
  <link rel="icon" type="image/svg+xml" href="../favicon.svg">
  <script src="../chart.umd.min.js"></script>
  {income_assets()}
  <script>{valuation_js}</script>
  {advisor_assets()}
  <style>
    *, *::before, *::after {{ box-sizing: border-box; margin: 0; padding: 0; }}
    html {{ overflow-x: hidden; }}
    body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Arial, sans-serif; background: #f4f6f9; color: #2c3e50; font-size: 14px; overflow-x: hidden; }}
    h1 {{ font-size: 1.4rem; font-weight: 700; }}
    h2 {{ font-size: 1rem; font-weight: 600; text-transform: uppercase; letter-spacing: .05em; color: #7f8c8d; margin-bottom: 12px; }}

    header {{ background: #1a2340; color: #fff; padding: 18px 28px; display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 8px; }}
    #dash-tab-nav {{ background:#1a2340;padding:0 24px;display:flex;gap:2px;border-bottom:2px solid #2d3a55;position:relative; }}
    .dash-tab-btn {{ background:none;border:none;color:#a0aec0;font-size:13px;font-weight:600;padding:10px 18px;cursor:pointer;border-bottom:3px solid transparent;margin-bottom:-2px;transition:color .15s,border-color .15s; }}
    .dash-tab-btn:hover {{ color:#e2e8f0; }}
    .dash-tab-btn.active {{ color:#fff;border-bottom-color:#4fa3e0; }}
    .dash-tab-content {{ display:block; }}
    #nav-hamburger {{ display:none;margin-left:auto;background:none;border:none;color:#a0aec0;font-size:22px;padding:8px 4px;cursor:pointer;line-height:1; }}
    #nav-dropdown {{ display:none;position:absolute;top:100%;left:0;right:0;background:#1a2340;border-top:1px solid #2d3a55;z-index:200;flex-direction:column; }}
    #nav-dropdown.open {{ display:flex; }}
    .nav-dd-btn {{ background:none;border:none;border-bottom:1px solid #2d3a55;color:#a0aec0;font-size:14px;font-weight:600;padding:13px 24px;cursor:pointer;text-align:left; }}
    .nav-dd-btn:hover,.nav-dd-btn.active {{ color:#fff;background:rgba(255,255,255,.05); }}
    .im-fb-btn {{ font-size:11px;padding:4px 10px;border-radius:5px;cursor:pointer;border:1px solid;font-weight:600;transition:opacity .1s; }}
    .im-fb-btn:disabled {{ cursor:not-allowed; }}
    .im-fb-confirm {{ background:#f0fff4;color:#276749;border-color:#9ae6b4; }}
    .im-fb-confirm:hover:not(:disabled) {{ background:#c6f6d5; }}
    .im-fb-reject {{ background:#fff5f5;color:#c53030;border-color:#fc8181; }}
    .im-fb-reject:hover:not(:disabled) {{ background:#fed7d7; }}
    .im-fb-suppress {{ background:#f7f8fa;color:#4a5568;border-color:#cbd5e0; }}
    .im-fb-suppress:hover:not(:disabled) {{ background:#e2e8f0; }}
    #dash-footer {{ text-align:center;padding:28px 24px 20px;font-size:12px;color:#a0aec0;border-top:1px solid #e2e8f0;margin-top:8px; }}
    #dash-footer a {{ color:#4fa3e0;text-decoration:none; }}
    #dash-footer a:hover {{ text-decoration:underline; }}
    @media (max-width: 600px) {{
      .dash-tab-btn {{ display:none; }}
      #nav-hamburger {{ display:block; }}
    }}
    header .subtitle {{ font-size: .85rem; color: #a0aec0; margin-top: 2px; }}
    .gloss-container {{ max-width:860px;margin:32px auto;padding:0 20px 60px; }}
    .gloss-intro {{ background:#fff;border-radius:10px;padding:16px 20px;margin-bottom:24px;border:1px solid #e8ecf0;font-size:13px;color:#555; }}
    .gloss-new-tag {{ background:#6c5ce7;color:#fff;font-size:10px;font-weight:600;padding:1px 6px;border-radius:3px;margin-left:6px;vertical-align:middle; }}
    .gloss-h2 {{ font-size:.85rem;font-weight:700;color:#1a2340;margin:28px 0 12px;padding-bottom:5px;border-bottom:2px solid #e8ecf0;text-transform:uppercase;letter-spacing:.05em; }}
    .gloss-h2-new {{ border-bottom-color:#6c5ce7;color:#6c5ce7; }}
    .gloss-term {{ background:#fff;border-radius:8px;border:1px solid #e8ecf0;padding:12px 16px;margin-bottom:8px; }}
    .gloss-term-new {{ border-left:3px solid #6c5ce7; }}
    .gloss-term-name {{ font-weight:700;font-size:13px;color:#1a2340; }}
    .gloss-formula {{ font-family:"SF Mono","Fira Code",monospace;font-size:11px;background:#f4f6f9;border-radius:4px;padding:3px 8px;margin:5px 0;display:inline-block;color:#2d3a55; }}
    .gloss-term-body {{ font-size:13px;color:#444;margin-top:4px; }}
    .gloss-term-body b {{ color:#1a2340; }}

    .grid {{ display: grid; gap: 18px; padding: 20px 28px; }}
    .kpi-row {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 12rem), 1fr)); gap: 14px; }}
    .two-col {{ display: grid; grid-template-columns: 1fr 1fr; gap: 18px; }}
    .three-col {{ display: grid; grid-template-columns: 2fr 1fr; gap: 18px; }}
    .goals-grid {{ display: grid; grid-template-columns: 1.65fr 1fr; gap: 16px; align-items: start; }}

    .card {{ background: #fff; border-radius: 10px; padding: 20px; box-shadow: 0 1px 4px rgba(0,0,0,.07); min-width: 0; }}
    .kpi {{ background: #fff; border-radius: 10px; padding: 16px 20px; box-shadow: 0 1px 4px rgba(0,0,0,.07); min-width: 0; overflow-wrap: anywhere; }}
    .kpi .label {{ font-size: .78rem; color: #7f8c8d; text-transform: uppercase; letter-spacing: .04em; }}
    .kpi .value {{ font-size: 1.5rem; font-weight: 700; margin-top: 4px; }}
    .kpi .sub {{ font-size: .82rem; margin-top: 2px; }}
    .kpi-link {{ cursor: pointer; transition: box-shadow .15s, transform .15s; }}
    .kpi-link:hover {{ box-shadow: 0 4px 12px rgba(0,0,0,.13); transform: translateY(-1px); }}

    .pos {{ color: #27ae60; }}
    .neg {{ color: #e74c3c; }}

    canvas {{ max-height: 260px; }}
    #cumChart {{ max-height: 320px; }}
    @media (max-width: 600px) {{ #cumChart {{ max-height: 240px; }} }}

    .table-scroll {{ overflow-x: auto; -webkit-overflow-scrolling: touch; }}
    table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
    th {{ text-align: left; padding: 7px 10px; border-bottom: 2px solid #eee; color: #7f8c8d; font-weight: 600; font-size: .75rem; text-transform: uppercase; white-space: nowrap; background: #fff; }}
    td {{ padding: 7px 10px; border-bottom: 1px solid #f2f4f7; }}
    tr:last-child td {{ border-bottom: none; }}
    .layer-header td {{ font-size: .8rem; }}
    .holding-gain {{ font-weight: 600; font-variant-numeric: tabular-nums; white-space: nowrap; }}
    .holding-tax-badge {{
      display: inline-block; vertical-align: middle; padding: 1px 5px;
      border: 1px solid; border-radius: 4px; font-size: 9px; font-weight: 700;
      line-height: 1.25; letter-spacing: .03em;
    }}
    .holding-tax-badge--mixed {{ background: #fff3cd; color: #7d5a00; border-color: #e6ac00; }}
    .holding-tax-badge--st {{ background: #fff0f0; color: #a61b1b; border-color: #fcc; }}
    .holding-tax-badge--lt {{ background: #f0fff4; color: #17653a; border-color: #ade; }}
    .dot {{ display: inline-block; width: 9px; height: 9px; border-radius: 50%; margin-right: 7px; vertical-align: middle; }}

    .flags {{ margin-top: 10px; }}
    .flag {{ background: #fff8e1; border-left: 3px solid #f39c12; padding: 8px 12px; margin-bottom: 6px; border-radius: 4px; font-size: .85rem; }}

    .anchor-bar {{ background: #fff; border-radius: 10px; padding: 14px 20px; box-shadow: 0 1px 4px rgba(0,0,0,.07); display: flex; align-items: center; gap: 10px; }}
    .anchor-dot {{ width: 12px; height: 12px; border-radius: 50%; background: {anchor_color}; flex-shrink: 0; }}
    .anchor-bar span {{ font-size: .88rem; }}

    .generated {{ text-align: right; font-size: .75rem; color: #a0aec0; padding: 0 28px 16px; }}

    @media (max-width: 1200px) {{
      .three-col {{ grid-template-columns: 1fr; }}
      .grid {{ padding: 16px 20px; gap: 14px; }}
    }}
    @media (max-width: 900px) {{
      .two-col, .three-col, .goals-grid {{ grid-template-columns: 1fr; }}
      .grid {{ padding: 12px 14px; gap: 12px; }}
      header {{ padding: 14px 16px; }}
    }}
    @media (max-width: 600px) {{
      .kpi {{ padding: 12px 14px; }}
      .kpi .label {{ font-size: .72rem; }}
      .kpi .value {{ font-size: 1.1rem; }}
      .kpi .sub {{ font-size: .78rem; }}
      .card {{ padding: 14px; }}
      .grid {{ padding: 8px 10px; gap: 10px; }}
      header {{ padding: 10px 12px; gap: 6px; }}
      h1 {{ font-size: 1.1rem; }}
      h2 {{ font-size: .85rem; margin-bottom: 8px; }}
      .generated {{ padding: 0 10px 12px; }}
      .col-hide-sm {{ display: none; }}
      #macro-bar {{ padding: 0 0 10px; }}
      .macro-chip {{ padding: 2px 8px; }}
      #ai-insight-card, #ai-news-card {{ padding: 12px 14px; }}
      #ai-insight-card h2, #ai-news-card h2 {{ flex-wrap: wrap; row-gap: 6px; margin-bottom: 10px; }}
      #ai-insight-card h2 > span:first-child, #ai-news-card h2 > span:first-child {{ flex: 1 1 auto; min-width: 0; }}
      #ai-insight-card h2 > span:last-child, #ai-news-card h2 > span:last-child {{ margin-left: 0; }}
      .ai-news-link {{ font-size: 11px; }}
    }}
    @keyframes spin {{ from {{ transform: rotate(0deg); }} to {{ transform: rotate(360deg); }} }}
    @keyframes agent-pulse {{ 0%,100% {{ opacity:1 }} 50% {{ opacity:0.35 }} }}

    /* ── Invest Chat Panel ─────────────────────────────────────────────────── */
    #invest-chat-panel {{
      position: fixed; right: 0; top: 0; bottom: 0; width: 380px;
      background: #fff; border-left: 1px solid #dde;
      display: flex; flex-direction: column; z-index: 1200;
      box-shadow: -4px 0 24px rgba(0,0,0,.14);
    }}
    #invest-chat-header {{
      display: flex; align-items: center; justify-content: space-between;
      gap: .75rem; padding: .8rem 1rem;
      border-bottom: 1px solid #e8edf4; background: #f5f7fa; flex-shrink: 0;
    }}
    #invest-chat-header-text {{ display: flex; flex-direction: column; gap: 1px; min-width: 0; }}
    #invest-chat-label {{
      font-size: 10px; font-weight: 700; letter-spacing: .08em;
      text-transform: uppercase; color: #6c5ce7;
    }}
    #invest-chat-title {{
      font-size: 13px; font-weight: 600; color: #1a2340;
      white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
    }}
    #invest-chat-header-btns {{ display: flex; align-items: center; gap: .4rem; flex-shrink: 0; }}
    #invest-chat-clear {{
      background: none; border: 1px solid #dde; border-radius: 5px;
      padding: .15rem .5rem; font-size: 11px; color: #7f8c8d; cursor: pointer;
    }}
    #invest-chat-clear:hover {{ color: #1a2340; border-color: #aab; }}
    #invest-chat-close {{
      background: none; border: none; font-size: 1.4rem; line-height: 1;
      color: #7f8c8d; cursor: pointer; padding: 0 .2rem;
    }}
    #invest-chat-close:hover {{ color: #1a2340; }}
    #invest-chat-body {{ flex: 1; overflow-y: auto; display: flex; flex-direction: column; }}
    #invest-chat-empty {{
      flex: 1; display: flex; align-items: center; justify-content: center;
      padding: 2rem 1.5rem; text-align: center;
      color: #7f8c8d; font-size: 13px; line-height: 1.6;
    }}
    #invest-chat-messages {{ padding: .75rem; display: flex; flex-direction: column; gap: .6rem; }}
    .ic-msg {{
      max-width: 86%; padding: .5rem .75rem; border-radius: 10px;
      font-size: 13px; line-height: 1.55; white-space: pre-wrap; word-break: break-word;
    }}
    .ic-msg-user {{
      align-self: flex-end; background: #6c5ce7; color: #fff; border-bottom-right-radius: 3px;
    }}
    .ic-msg-assistant {{
      align-self: flex-start; background: #f0f2f8; color: #1a2340; border-bottom-left-radius: 3px;
    }}
    .ic-cursor {{
      display: inline-block; width: 2px; height: .9em;
      background: #7f8c8d; margin-left: 2px; vertical-align: text-bottom;
      animation: ic-blink .9s step-end infinite;
    }}
    @keyframes ic-blink {{ 0%,100% {{ opacity:1 }} 50% {{ opacity:0 }} }}
    #invest-chat-error {{
      font-size: 11px; color: #c0392b; background: #fdf2f2;
      border: 1px solid #f5c6c6; border-radius: 6px;
      padding: .4rem .65rem; margin: .5rem .75rem 0;
    }}
    #invest-chat-input-area {{
      border-top: 1px solid #e8edf4; padding: .65rem;
      display: flex; flex-direction: column; gap: .5rem;
      flex-shrink: 0; background: #f5f7fa;
    }}
    #invest-chat-chips {{ display: flex; flex-wrap: wrap; gap: .35rem; }}
    .ic-chip {{
      background: none; border: 1px solid #dde; border-radius: 20px;
      padding: .25rem .65rem; font-size: 11px; color: #555; cursor: pointer;
      transition: color .15s, border-color .15s;
    }}
    .ic-chip:hover:not(:disabled) {{ color: #6c5ce7; border-color: #6c5ce7; }}
    .ic-chip:disabled {{ opacity: .5; cursor: default; }}
    #invest-chat-input-row {{ display: flex; gap: .4rem; align-items: flex-end; }}
    #invest-chat-input {{
      flex: 1; border: 1px solid #dde; border-radius: 8px; padding: .45rem .65rem;
      font-size: 13px; font-family: inherit; background: #fff; color: #1a2340;
      resize: none; line-height: 1.5;
    }}
    #invest-chat-input:focus {{ outline: none; border-color: #6c5ce7; }}
    #invest-chat-input:disabled {{ opacity: .6; }}
    #invest-chat-send {{
      width: 34px; height: 34px; border-radius: 50%; border: none;
      background: #6c5ce7; color: #fff; font-size: .95rem; font-weight: 700;
      cursor: pointer; flex-shrink: 0; display: flex; align-items: center; justify-content: center;
    }}
    #invest-chat-send:disabled {{ opacity: .4; cursor: default; }}
    .btn-invest-chat {{
      background: none; border: 1.5px solid #6c5ce7; color: #6c5ce7;
      font-size: 11px; font-weight: 600; padding: 3px 10px; border-radius: 6px;
      cursor: pointer; transition: background .15s, color .15s; touch-action: manipulation;
    }}
    .btn-invest-chat:hover {{ background: #6c5ce7; color: #fff; }}
    @media (max-width: 600px) {{
      #invest-chat-panel {{
        top: auto; left: 0; right: 0; width: 100%; height: 72vh;
        border-left: none; border-top: 1px solid #dde;
        border-radius: 14px 14px 0 0;
        box-shadow: 0 -4px 24px rgba(0,0,0,.15);
      }}
    }}

    /* ── Macro Indicators Bar ─────────────────────────────────────────────── */
    /* ── Macro bar (now inside AI insight card) ────────────────────────────── */
    #macro-bar {{
      display: flex; align-items: center; gap: 5px; flex-wrap: wrap;
      font-size: 12px; color: #a0aec0; overflow: hidden;
      padding: 0 0 14px;
    }}
    .macro-chip {{
      background: rgba(255,255,255,.07); border-radius: 6px;
      padding: 3px 10px; white-space: nowrap; display: flex; align-items: center; gap: 5px;
    }}
    .macro-chip .mc-label {{ color: #718096; font-size: 10px; text-transform: uppercase; letter-spacing: .05em; }}
    .macro-chip .mc-val {{ color: #e2e8f0; font-weight: 600; }}
    .mc-green {{ color: #68d391 !important; }}
    .mc-yellow {{ color: #f6e05e !important; }}
    .mc-red {{ color: #fc8181 !important; }}
    .macro-bar-loading {{ color: #718096; font-size: 11px; }}

    /* ── AI Holdings News sub-section ──────────────────────────────────────── */
    /* ── Holdings News Card ─────────────────────────────────────────────────── */
    #ai-news-card {{
      background: linear-gradient(135deg, #1a2340 0%, #243050 100%);
      border-radius: 10px; padding: 18px 22px;
      box-shadow: 0 2px 8px rgba(0,0,0,.12); color: #e2e8f0;
    }}
    #ai-news-card h2 {{ color: #a0aec0; }}
    #ai-news-card.collapsed #ai-news-body,
    #ai-news-card.collapsed #ai-news-status {{ display: none; }}
    #ai-news-collapse-btn {{
      background: none; border: none; color: #718096; cursor: pointer;
      font-size: 16px; padding: 0 4px; line-height: 1; transition: transform .2s;
    }}
    #ai-news-card.collapsed #ai-news-collapse-btn {{ transform: rotate(-90deg); }}
    .ai-news-ticker {{ margin-bottom: 10px; }}
    .ai-news-ticker-label {{
      font-size: 10px; font-weight: 700; text-transform: uppercase;
      letter-spacing: .08em; color: #a0aec0; margin-bottom: 4px;
    }}
    .ai-news-item {{
      padding: 5px 0; border-bottom: 1px solid rgba(255,255,255,.05);
      display: flex; align-items: baseline; gap: 6px;
    }}
    .ai-news-item:last-child {{ border-bottom: none; }}
    .ai-news-source {{ font-size: 10px; color: #718096; white-space: nowrap; flex-shrink: 0; }}
    .ai-news-link {{ font-size: 12px; color: #c9b8ff; text-decoration: none; line-height: 1.4; }}
    .ai-news-link:hover {{ color: #e2e8f0; text-decoration: underline; }}
    #ai-news-loading {{ color: #718096; font-size: 12px; }}
    .ai-news-summary {{ font-size: 12px; color: #cbd5e0; margin: 4px 0 6px; line-height: 1.5; }}
    .ai-news-macro {{ font-size: 11px; color: #718096; margin-bottom: 6px; border-left: 2px solid rgba(108,92,231,.4); padding-left: 7px; line-height: 1.4; }}
    .macro-mobile-hint {{ display: none; font-size: 9px; color: #718096; vertical-align: middle; margin-left: 3px; }}
    @media (max-width: 600px) {{ .macro-mobile-hint {{ display: inline; }} }}
    .ai-news-factor {{ font-size: 11px; color: #a0b0c8; margin: 3px 0; line-height: 1.5; padding-left: 7px; border-left: 2px solid rgba(255,255,255,.12); }}
    .ai-news-factor-label {{ font-size: 10px; font-weight: 700; text-transform: uppercase; letter-spacing: .05em; color: #718096; margin-right: 5px; }}
    .legislative-outlook-banner {{ background: #1e1535; border-left: 3px solid #7c3aed; border-radius: 6px; padding: 12px 14px; margin-bottom: 16px; }}
    .legislative-outlook-label {{ font-size: 10px; font-weight: 700; color: #a78bfa; text-transform: uppercase; letter-spacing: .07em; }}
    .legislative-outlook-body {{ font-size: 12px; color: #c4b5fd; margin-top: 5px; line-height: 1.5; }}
    .news-outlook-panel {{ display: grid; grid-template-columns: 1fr 1fr; gap: 8px; margin-bottom: 10px; }}
    @media (max-width: 600px) {{ .news-outlook-panel {{ grid-template-columns: 1fr; }} }}
    .news-outlook-cell {{ border-radius: 5px; padding: 8px 10px; }}
    .news-outlook-cell-label {{ font-size: 10px; font-weight: 700; text-transform: uppercase; letter-spacing: .06em; margin-bottom: 4px; }}
    .news-outlook-cell-body {{ font-size: 11px; line-height: 1.5; }}
    .news-outlook-risk {{ background: #2d1515; border-left: 3px solid #e74c3c; }}
    .news-outlook-risk .news-outlook-cell-label {{ color: #fc8181; }}
    .news-outlook-risk .news-outlook-cell-body {{ color: #feb2b2; }}
    .news-outlook-opp {{ background: #14291a; border-left: 3px solid #27ae60; }}
    .news-outlook-opp .news-outlook-cell-label {{ color: #68d391; }}
    .news-outlook-opp .news-outlook-cell-body {{ color: #9ae6b4; }}
    .news-outlook-tax {{ background: #1e1535; border-left: 3px solid #9f7aea; }}
    .news-outlook-tax .news-outlook-cell-label {{ color: #b794f4; }}
    .news-outlook-tax .news-outlook-cell-body {{ color: #d6bcfa; }}
    .news-action-list {{ border-top: 1px solid rgba(255,255,255,.08); padding-top: 8px; margin-top: 4px; }}
    .news-action-list-label {{ font-size: 10px; font-weight: 700; color: #a78bfa; text-transform: uppercase; letter-spacing: .07em; margin-bottom: 6px; }}
    .news-action-item {{ font-size: 11px; color: #e2e8f0; line-height: 1.6; padding: 2px 0; }}
    .ai-news-leg-risk {{ border-left-color: rgba(231,76,60,.4) !important; }}
    .ai-news-leg-risk .ai-news-factor-label {{ color: #fc8181 !important; }}
    .ai-news-leg-opp {{ border-left-color: rgba(39,174,96,.4) !important; }}
    .ai-news-leg-opp .ai-news-factor-label {{ color: #68d391 !important; }}
    .ai-news-tax {{ border-left-color: rgba(159,122,234,.4) !important; }}
    .ai-news-tax .ai-news-factor-label {{ color: #b794f4 !important; }}
    #ai-news-refresh {{
      background: none; border: 1px solid rgba(255,255,255,.15); color: #718096;
      border-radius: 4px; padding: 2px 8px; font-size: 10px; cursor: pointer;
      margin-left: auto;
    }}
    #ai-news-refresh:hover {{ background: rgba(255,255,255,.08); color: #e2e8f0; }}
    /* ── Intelligence bucket layout (0587) ─────────────────────────────────── */
    .news-bucket {{ margin-bottom: 16px; }}
    .news-bucket-header {{
      font-size: 10px; font-weight: 700; text-transform: uppercase; letter-spacing: .08em;
      color: #718096; margin-bottom: 8px; padding-bottom: 4px;
      border-bottom: 1px solid rgba(255,255,255,.08);
      display: flex; align-items: center; gap: 6px; cursor: pointer;
    }}
    .news-bucket-nothing .news-bucket-header {{ color: #4a5568; }}
    .news-bucket-count {{
      font-size: 9px; background: rgba(255,255,255,.08); border-radius: 9px;
      padding: 1px 6px; font-weight: 400; letter-spacing: 0;
    }}
    .news-bucket-nothing.collapsed .news-bucket-body {{ display: none; }}
    .news-intel-card {{
      background: rgba(255,255,255,.04); border-radius: 6px;
      margin-bottom: 8px; overflow: hidden;
      border: 1px solid rgba(255,255,255,.07);
    }}
    .news-intel-card.risk-card {{ border-left: 3px solid #e74c3c; }}
    .news-intel-card.opp-card  {{ border-left: 3px solid #27ae60; }}
    .news-intel-card.thesis-card {{ border-left: 3px solid #f6ad55; }}
    .news-intel-card.watch-card {{ border-left: 3px solid #718096; }}
    .news-intel-header {{
      padding: 8px 10px; display: flex; align-items: center; gap: 8px;
      cursor: pointer; justify-content: space-between;
    }}
    .news-intel-ticker {{
      font-size: 12px; font-weight: 700; color: #e2e8f0; letter-spacing: .04em;
    }}
    .news-intel-badges {{ display: flex; gap: 4px; align-items: center; flex-wrap: wrap; }}
    .news-badge {{
      font-size: 9px; font-weight: 700; text-transform: uppercase; letter-spacing: .05em;
      padding: 1px 5px; border-radius: 3px;
    }}
    .badge-risk    {{ background: rgba(231,76,60,.25);  color: #fc8181; }}
    .badge-opp     {{ background: rgba(39,174,96,.25);  color: #68d391; }}
    .badge-thesis  {{ background: rgba(246,173,85,.2);  color: #f6ad55; }}
    .badge-watch   {{ background: rgba(113,128,150,.2); color: #a0aec0; }}
    .badge-new        {{ background: rgba(159,122,234,.2); color: #b794f4; }}
    .badge-confirming {{ background: rgba(99,179,237,.2);  color: #63b3ed; }}
    .badge-accel      {{ background: rgba(246,173,85,.25); color: #f6ad55; }}
    .badge-reversing  {{ background: rgba(246,173,85,.2);  color: #fbd38d; }}
    .badge-fading     {{ background: rgba(113,128,150,.15);color: #718096; }}
    .badge-multi {{ background: rgba(39,174,96,.2); color: #68d391; }}
    .badge-soft  {{ background: rgba(99,179,237,.15); color: #63b3ed; }}
    .badge-contradicted {{ background: rgba(231,76,60,.15); color: #fc8181; }}
    .news-signal-bar {{
      font-size: 9px; color: #4a5568; white-space: nowrap;
    }}
    .news-intel-body {{ padding: 0 10px 10px; }}
    .news-intel-section {{ margin-top: 7px; }}
    .news-intel-section-label {{
      font-size: 9px; font-weight: 700; text-transform: uppercase; letter-spacing: .07em;
      color: #4a5568; margin-bottom: 2px;
    }}
    .news-intel-section-body {{ font-size: 11px; color: #a0b0c8; line-height: 1.5; }}
    .news-intel-thesis {{ color: #f6ad55; }}
    .news-intel-confirm-multi {{ color: #68d391; }}
    .news-intel-confirm-contra {{ color: #fc8181; font-style: italic; }}
    .news-evidence-toggle {{
      font-size: 10px; color: #4a5568; cursor: pointer; margin-top: 6px; display: inline-block;
    }}
    .news-evidence-toggle:hover {{ color: #718096; }}
    .news-evidence-list {{ display: none; margin-top: 4px; }}
    .news-evidence-list.open {{ display: block; }}
    .news-evidence-item {{ font-size: 10px; color: #4a5568; padding: 1px 0; }}
    .news-portfolio-theme {{
      background: #1e2840; border: 1px solid rgba(246,173,85,.3);
      border-left: 3px solid #f6ad55; border-radius: 6px; padding: 8px 12px;
      margin-bottom: 8px;
    }}
    .news-portfolio-theme-label {{
      font-size: 10px; font-weight: 700; color: #f6ad55; text-transform: uppercase;
      letter-spacing: .07em; margin-bottom: 3px;
    }}
    .news-portfolio-theme-body {{ font-size: 11px; color: #cbd5e0; line-height: 1.5; }}

    /* ── AI Insight Card ─────────────────────────────────────────────────── */
    #ai-insight-card {{
      background: linear-gradient(135deg, #1a2340 0%, #243050 100%);
      border-radius: 10px; padding: 18px 22px;
      box-shadow: 0 2px 8px rgba(0,0,0,.12); color: #e2e8f0;
    }}
    #ai-insight-card h2 {{ color: #a0aec0; }}
    #ai-insight-card.collapsed #ai-insight-body {{ display: none; }}
    #ai-collapse-btn {{
      background: none; border: none; color: #718096; cursor: pointer;
      font-size: 16px; padding: 0 4px; line-height: 1; transition: transform .2s;
    }}
    #ai-insight-card.collapsed #ai-collapse-btn {{ transform: rotate(-90deg); }}
    .ai-section {{ margin-bottom: 14px; }}
    .ai-section-label {{ font-size: 10px; font-weight: 700; text-transform: uppercase;
      letter-spacing: .08em; color: #718096; margin-bottom: 6px; display: flex;
      align-items: center; gap: 6px; }}
    .ai-section-body {{ font-size: 13px; line-height: 1.6; color: #e2e8f0; }}
    .ai-headline {{ font-size: 14px; font-weight: 600; color: #e2e8f0; margin-bottom: 14px;
      padding: 10px 14px; border-radius: 8px; background: rgba(255,255,255,.05); }}
    .ai-state-stable {{ border-left: 3px solid #48bb78; }}
    .ai-state-attention {{ border-left: 3px solid #f6ad55; }}
    .ai-state-urgent {{ border-left: 3px solid #fc8181; }}
    .ai-changed {{ background: rgba(72,187,120,.08); border-left: 3px solid #48bb78;
      padding: 3px 8px; margin-bottom: 3px; border-radius: 3px; font-size: 12px; color: #9ae6b4; }}
    .ai-attention-item, .ai-opp-item, .ai-watch-item {{
      padding: 8px 10px; margin-bottom: 6px; border-radius: 6px; font-size: 12px; }}
    .ai-attention-item {{ background: rgba(252,129,74,.12); border-left: 3px solid #fc814a; color: #fbd38d; }}
    .ai-opp-item {{ background: rgba(72,187,120,.12); border-left: 3px solid #48bb78; color: #9ae6b4; }}
    .ai-watch-item {{ background: rgba(113,128,150,.12); border-left: 3px solid #4a5568; color: #a0aec0; }}
    .ai-watch-signal {{ font-size: 12px; line-height: 1.5; padding: 3px 0; word-break: break-word;
      border-top: 1px solid rgba(255,255,255,.05); margin-top: 4px; }}
    .ai-watch-signal:first-child {{ border-top: none; margin-top: 0; }}
    .ai-attention-signal {{ font-size: 12px; line-height: 1.5; padding: 3px 0; word-break: break-word;
      border-top: 1px solid rgba(252,129,74,.15); margin-top: 4px; }}
    .ai-attention-signal:first-child {{ border-top: none; margin-top: 0; }}
    .ai-item-ticker {{ font-weight: 700; color: #e2e8f0; margin-right: 6px; }}
    .ai-watch-item .ai-item-ticker,
    .ai-attention-item .ai-item-ticker {{ display: block; margin-right: 0; margin-bottom: 4px; font-size: 12px; letter-spacing: .04em; }}
    .ai-item-meta {{ font-size: 10px; color: #718096; margin-top: 3px; }}
    .ai-new-badge {{ display: inline-block; background: rgba(66,153,225,.25);
      color: #90cdf4; font-size: 9px; font-weight: 700; padding: 1px 5px;
      border-radius: 3px; margin-right: 4px; letter-spacing: .05em; }}
    .ai-dismissed-badge {{ display: inline-block; background: rgba(113,128,150,.2);
      color: #718096; font-size: 9px; font-weight: 700; padding: 1px 5px;
      border-radius: 3px; margin-right: 4px; }}
    .ai-respond-btns {{ display: flex; gap: 4px; margin-top: 5px; }}
    .ai-respond-btn {{
      font-size: 10px; padding: 2px 8px; border-radius: 4px; border: none;
      cursor: pointer; font-weight: 600; transition: background .15s;
    }}
    .ai-respond-btn.act {{ background: rgba(72,187,120,.2); color: #9ae6b4; }}
    .ai-respond-btn.act:hover {{ background: rgba(72,187,120,.4); }}
    .ai-respond-btn.dismiss {{ background: rgba(113,128,150,.2); color: #718096; }}
    .ai-respond-btn.dismiss:hover {{ background: rgba(113,128,150,.4); }}
    .ai-respond-btn.defer {{ background: rgba(246,173,85,.15); color: #f6ad55; }}
    .ai-respond-btn.defer:hover {{ background: rgba(246,173,85,.3); }}
    .ai-key-question {{
      background: rgba(108,92,231,.18); border: 1px solid rgba(108,92,231,.4);
      border-radius: 8px; padding: 10px 14px; font-size: 13px; color: #c9b8ff;
      font-style: italic; margin-top: 4px;
    }}
    .ai-evidence-footer {{ font-size: 10px; color: #4a5568; margin-top: 14px;
      padding-top: 10px; border-top: 1px solid rgba(255,255,255,.06);
      display: flex; flex-wrap: wrap; gap: 10px; }}
    .ai-freshness-dot {{ width: 6px; height: 6px; border-radius: 50%;
      display: inline-block; margin-right: 3px; vertical-align: middle; }}
    .ai-freshness-dot.current {{ background: #48bb78; }}
    .ai-freshness-dot.stale {{ background: #f6ad55; }}
    .ai-freshness-dot.degraded {{ background: #fc8181; }}
    .ai-loading {{ color: #718096; font-size: 13px; }}
    @keyframes ai-spin {{ to {{ transform: rotate(360deg); }} }}
    .ai-spinner {{
      display: inline-block; width: 14px; height: 14px;
      border: 2px solid rgba(113,128,150,.3); border-top-color: #718096;
      border-radius: 50%; animation: ai-spin .8s linear infinite;
      vertical-align: middle; margin-right: 7px;
    }}
    .ai-loading-wrap {{ display: flex; align-items: center; gap: 6px; color: #718096; font-size: 13px; }}
    .ai-refresh-btn {{
      background: rgba(255,255,255,.08); border: 1px solid rgba(255,255,255,.15);
      color: #a0aec0; border-radius: 5px; padding: 3px 10px; font-size: 11px;
      cursor: pointer; margin-left: 8px;
    }}
    .ai-refresh-btn:hover {{ background: rgba(255,255,255,.15); color: #e2e8f0; }}

    /* ── Portfolio Chat FAB + Drawer ─────────────────────────────────────── */
    #pc-fab {{
      position: fixed; bottom: 24px; right: 24px; z-index: 1100;
      width: 52px; height: 52px; border-radius: 50%;
      background: #1a2340; color: #fff; border: none;
      font-size: 22px; cursor: pointer; box-shadow: 0 4px 16px rgba(0,0,0,.25);
      display: flex; align-items: center; justify-content: center;
      transition: background .2s, transform .15s;
    }}
    #pc-fab:hover {{ background: #243050; transform: scale(1.07); }}
    #pc-drawer {{
      display: none; flex-direction: column;
      position: fixed; right: 0; top: 0; bottom: 0; width: 420px;
      background: #fff; border-left: 1px solid #dde;
      z-index: 1150; box-shadow: -4px 0 24px rgba(0,0,0,.14);
    }}
    #pc-header {{
      display: flex; align-items: center; justify-content: space-between;
      padding: .8rem 1rem; border-bottom: 1px solid #e8edf4;
      background: #1a2340; color: #e2e8f0; flex-shrink: 0;
    }}
    #pc-header-label {{ font-size: 10px; font-weight: 700; letter-spacing: .08em;
      text-transform: uppercase; color: #718096; }}
    #pc-header-title {{ font-size: 13px; font-weight: 600; }}
    #pc-close {{
      background: none; border: none; font-size: 1.4rem; color: #a0aec0;
      cursor: pointer; padding: 0 .2rem; line-height: 1;
    }}
    #pc-close:hover {{ color: #fff; }}
    #pc-body {{ flex: 1; overflow-y: auto; display: flex; flex-direction: column; }}
    #pc-empty {{
      flex: 1; display: flex; align-items: center; justify-content: center;
      padding: 2rem; text-align: center; color: #7f8c8d; font-size: 13px; line-height: 1.6;
    }}
    #pc-messages {{ padding: .75rem; display: flex; flex-direction: column; gap: .6rem; }}
    .pc-msg {{
      max-width: 88%; padding: .5rem .75rem; border-radius: 10px;
      font-size: 13px; line-height: 1.55; white-space: pre-wrap; word-break: break-word;
    }}
    .pc-msg-user {{ align-self: flex-end; background: #1a2340; color: #e2e8f0; border-bottom-right-radius: 3px; }}
    .pc-msg-ai {{ align-self: flex-start; background: #f0f2f8; color: #1a2340; border-bottom-left-radius: 3px; line-height: 1.55; }}
    .pc-msg-ai p {{ margin: .25rem 0; }}
    .pc-msg-ai ul {{ margin: .3rem 0 .3rem 1.1rem; padding: 0; }}
    .pc-msg-ai li {{ margin-bottom: .25rem; }}
    .pc-thinking {{ color: #888; font-style: italic; }}
    .pc-thinking::after {{ content: ''; animation: pcDots 1.2s steps(4,end) infinite; }}
    @keyframes pcDots {{ 0%,20% {{ content:''; }} 40% {{ content:'.'; }} 60% {{ content:'..'; }} 80%,100% {{ content:'...'; }} }}
    #pc-input-area {{
      border-top: 1px solid #e8edf4; padding: .65rem;
      display: flex; flex-direction: column; gap: .5rem;
      flex-shrink: 0; background: #f5f7fa;
    }}
    #pc-chips {{ display: flex; flex-wrap: wrap; gap: .35rem; }}
    .pc-chip {{
      background: none; border: 1px solid #dde; border-radius: 20px;
      padding: .25rem .65rem; font-size: 11px; color: #555; cursor: pointer;
    }}
    .pc-chip:hover:not(:disabled) {{ color: #1a2340; border-color: #1a2340; }}
    .pc-chip:disabled {{ opacity: .5; cursor: default; }}
    #pc-input-row {{ display: flex; gap: .4rem; align-items: flex-end; }}
    #pc-input {{
      flex: 1; border: 1px solid #dde; border-radius: 8px; padding: .45rem .65rem;
      font-size: 13px; font-family: inherit; background: #fff; resize: none; line-height: 1.5;
    }}
    #pc-input:focus {{ outline: none; border-color: #1a2340; }}
    #pc-send {{
      width: 34px; height: 34px; border-radius: 50%; border: none;
      background: #1a2340; color: #fff; font-size: .95rem; font-weight: 700;
      cursor: pointer; flex-shrink: 0; display: flex; align-items: center; justify-content: center;
    }}
    #pc-send:disabled {{ opacity: .4; cursor: default; }}
    #pc-error {{
      font-size: 11px; color: #c0392b; background: #fdf2f2;
      border: 1px solid #f5c6c6; border-radius: 6px;
      padding: .4rem .65rem; margin: .5rem .75rem 0;
    }}
    @media (max-width: 600px) {{
      #pc-drawer {{ left: 0; width: 100%; top: auto; height: 72vh;
        border-left: none; border-top: 1px solid #dde;
        border-radius: 14px 14px 0 0; }}
      #pc-fab {{ bottom: 16px; right: 16px; }}
      #dq-section {{ padding: 14px 14px; }}
      #dj-section {{ padding: 14px 14px; }}
      #dj-summary-strip {{ gap: 6px; }}
      #dj-summary-strip > div {{ padding: 4px 8px; }}
    }}
  .cmp-col-tip {{
    display: none;
    position: absolute;
    top: calc(100% + 4px);
    left: 0;
    z-index: 200;
    min-width: 220px;
    background: #1a202c;
    color: #e2e8f0;
    font-size: 11px;
    font-weight: 400;
    line-height: 1.6;
    text-transform: none;
    letter-spacing: 0;
    padding: 10px 12px;
    border-radius: 6px;
    box-shadow: 0 4px 16px rgba(0,0,0,0.35);
    pointer-events: none;
    white-space: normal;
    cursor: default;
  }}
  th:hover .cmp-col-tip {{ display: block; }}
  @media (max-width: 600px) {{
    .dj-col-type {{ display: none !important; }}
    .dj-col-ret  {{ display: none !important; }}
    .dj-col-opp  {{ display: none !important; }}
  }}
  </style>
</head>
<body>

<!-- ── Investment Thesis Modal ────────────────────────────────────────────── -->
<div id="thesis-modal-overlay" onclick="closeThesisModal(event)" style="display:none;position:fixed;inset:0;background:rgba(0,0,0,.5);z-index:1100;align-items:flex-start;justify-content:center;overflow-y:auto;padding:32px 16px;">
  <div onclick="event.stopPropagation()" style="background:#fff;border-radius:12px;max-width:760px;width:100%;box-shadow:0 8px 40px rgba(0,0,0,.25);position:relative;">
    <div style="display:flex;align-items:center;justify-content:space-between;padding:20px 24px 0;">
      <div>
        <h2 id="thesis-modal-title" style="font-size:1.1rem;font-weight:700;color:#1a2340;margin:0;text-transform:none;letter-spacing:0;">Investment Thesis</h2>
        <div id="thesis-modal-subtitle" style="font-size:12px;color:#7f8c8d;margin-top:2px;"></div>
      </div>
      <button onclick="closeThesisModal()" style="background:none;border:none;font-size:20px;cursor:pointer;color:#aaa;padding:4px 8px;">✕</button>
    </div>
    <div id="thesis-modal-body" style="padding:20px 24px 24px;">
      <!-- Populated by JS -->
    </div>
  </div>
</div>

<!-- ── Tax Lots Modal ─────────────────────────────────────────────────────── -->
<div id="lots-modal-overlay" onclick="closeLots(event)" style="display:none;position:fixed;inset:0;background:rgba(0,0,0,.45);z-index:1000;align-items:center;justify-content:center;">
  <div onclick="event.stopPropagation()" style="background:#fff;border-radius:12px;padding:28px 32px;max-width:760px;width:95%;max-height:88vh;overflow-y:auto;box-shadow:0 8px 40px rgba(0,0,0,.2);position:relative;">
    <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:18px;">
      <div>
        <h2 id="lots-modal-title" style="font-size:1.1rem;font-weight:700;color:#1a2340;margin:0;text-transform:none;letter-spacing:0;"></h2>
        <div id="lots-modal-subtitle" style="font-size:12px;color:#7f8c8d;margin-top:3px;"></div>
      </div>
      <button onclick="closeLotsModal()" style="background:none;border:none;font-size:20px;cursor:pointer;color:#aaa;padding:4px 8px;">✕</button>
    </div>

    <!-- Summary bar -->
    <div id="lots-summary" style="display:none;background:#f8fafc;border-radius:8px;padding:12px 16px;margin-bottom:16px;font-size:13px;display:flex;gap:24px;flex-wrap:wrap;"></div>

    <!-- Existing lots table -->
    <div id="lots-table-wrap"></div>

    <!-- Add lot form -->
    <div style="margin-top:20px;padding-top:16px;border-top:1px solid #eee;">
      <div style="font-size:11px;font-weight:700;color:#7f8c8d;text-transform:uppercase;letter-spacing:.05em;margin-bottom:10px;">Add a Lot</div>
      <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:10px;margin-bottom:10px;">
        <div>
          <label style="font-size:10px;color:#aaa;text-transform:uppercase;">Purchased</label>
          <input id="lot-date" type="date" style="width:100%;margin-top:3px;padding:6px 8px;border:1px solid #dde;border-radius:5px;font-size:13px;">
        </div>
        <div>
          <label style="font-size:10px;color:#aaa;text-transform:uppercase;">Shares</label>
          <input id="lot-shares" type="number" step="0.001" min="0.001" placeholder="50" style="width:100%;margin-top:3px;padding:6px 8px;border:1px solid #dde;border-radius:5px;font-size:13px;">
        </div>
        <div>
          <label style="font-size:10px;color:#aaa;text-transform:uppercase;">Cost / Share ($)</label>
          <input id="lot-cost" type="number" step="0.01" min="0.01" placeholder="85.00" style="width:100%;margin-top:3px;padding:6px 8px;border:1px solid #dde;border-radius:5px;font-size:13px;">
        </div>
        <div>
          <label style="font-size:10px;color:#aaa;text-transform:uppercase;">Notes (optional)</label>
          <input id="lot-notes" placeholder="e.g. DRIP" style="width:100%;margin-top:3px;padding:6px 8px;border:1px solid #dde;border-radius:5px;font-size:13px;">
        </div>
      </div>
      <button onclick="addLot()" style="padding:7px 18px;background:#1a2340;color:#fff;border:none;border-radius:6px;font-size:13px;font-weight:600;cursor:pointer;">Add Lot</button>
      <span id="lot-status" style="margin-left:10px;font-size:12px;color:#7f8c8d;"></span>
    </div>

    <!-- ── Record a Sale ─────────────────────────────────────────────────── -->
    <div style="margin-top:20px;padding-top:16px;border-top:2px solid #f0f0f0;">
      <div style="font-size:11px;font-weight:700;color:#7f8c8d;text-transform:uppercase;letter-spacing:.05em;margin-bottom:10px;">Record a Sale (FIFO)</div>
      <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:10px;margin-bottom:10px;">
        <div>
          <label style="font-size:10px;color:#aaa;text-transform:uppercase;">Date Sold</label>
          <input id="sell-date" type="date" style="width:100%;margin-top:3px;padding:6px 8px;border:1px solid #dde;border-radius:5px;font-size:13px;">
        </div>
        <div>
          <label style="font-size:10px;color:#aaa;text-transform:uppercase;">Shares Sold</label>
          <input id="sell-shares" type="number" step="0.001" min="0.001" placeholder="50" style="width:100%;margin-top:3px;padding:6px 8px;border:1px solid #dde;border-radius:5px;font-size:13px;">
        </div>
        <div>
          <label style="font-size:10px;color:#aaa;text-transform:uppercase;">Sell Price ($)</label>
          <input id="sell-price" type="number" step="0.01" min="0.01" placeholder="95.00" style="width:100%;margin-top:3px;padding:6px 8px;border:1px solid #dde;border-radius:5px;font-size:13px;">
        </div>
        <div>
          <label style="font-size:10px;color:#aaa;text-transform:uppercase;">Notes (optional)</label>
          <input id="sell-notes" placeholder="e.g. rebalance" style="width:100%;margin-top:3px;padding:6px 8px;border:1px solid #dde;border-radius:5px;font-size:13px;">
        </div>
      </div>
      <button onclick="showFifoPreview()" style="padding:7px 18px;background:#e67e22;color:#fff;border:none;border-radius:6px;font-size:13px;font-weight:600;cursor:pointer;">Preview FIFO →</button>
      <span id="sell-status" style="margin-left:10px;font-size:12px;color:#7f8c8d;"></span>
      <div id="fifo-preview-wrap" style="margin-top:12px;"></div>
    </div>

    <!-- ── Sell History ──────────────────────────────────────────────────── -->
    <div style="margin-top:20px;padding-top:16px;border-top:1px solid #eee;">
      <div style="font-size:11px;font-weight:700;color:#7f8c8d;text-transform:uppercase;letter-spacing:.05em;margin-bottom:8px;">Sell History</div>
      <div id="sell-history-wrap"><span style="font-size:13px;color:#aaa;">No sales recorded.</span></div>
    </div>
  </div>
</div>

<!-- ── CC Close Modal ──────────────────────────────────────────────────────── -->
<div id="cc-close-overlay" onclick="closeCCModal(event)"
  style="display:none;position:fixed;inset:0;background:rgba(0,0,0,.45);z-index:1000;align-items:center;justify-content:center;">
  <div onclick="event.stopPropagation()"
    style="background:#fff;border-radius:12px;padding:28px 32px;max-width:480px;width:95%;box-shadow:0 8px 40px rgba(0,0,0,.2);position:relative;">
    <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:18px;">
      <h2 id="cc-close-title" style="font-size:1.05rem;font-weight:700;color:#1a2340;margin:0;">Close Position</h2>
      <button onclick="closeCCModal()" style="background:none;border:none;font-size:20px;cursor:pointer;color:#aaa;padding:4px 8px;">✕</button>
    </div>
    <div id="cc-close-summary" style="background:#f8fafc;border-radius:8px;padding:12px 16px;margin-bottom:18px;font-size:13px;"></div>

    <div style="font-size:10px;font-weight:700;color:#7f8c8d;text-transform:uppercase;letter-spacing:.05em;margin-bottom:8px;">How did it close?</div>
    <div style="display:flex;gap:8px;margin-bottom:18px;">
      <button id="cc-type-expired"  onclick="setCCCloseType('expired')"
        style="flex:1;padding:8px;border:2px solid #dde;border-radius:7px;background:#fff;font-size:12px;font-weight:600;cursor:pointer;">
        Expired Worthless<br><span style="font-weight:400;color:#888;">Full premium kept</span>
      </button>
      <button id="cc-type-buyback"  onclick="setCCCloseType('buyback')"
        style="flex:1;padding:8px;border:2px solid #dde;border-radius:7px;background:#fff;font-size:12px;font-weight:600;cursor:pointer;">
        Bought Back<br><span style="font-weight:400;color:#888;">Partial profit</span>
      </button>
      <button id="cc-type-assigned" onclick="setCCCloseType('assigned')"
        style="flex:1;padding:8px;border:2px solid #dde;border-radius:7px;background:#fff;font-size:12px;font-weight:600;cursor:pointer;">
        Assigned<br><span style="font-weight:400;color:#888;">Stock called away</span>
      </button>
    </div>

    <div id="cc-buyback-row" style="display:none;margin-bottom:14px;">
      <label style="font-size:10px;color:#aaa;text-transform:uppercase;">Buy-back Price / Contract ($)</label>
      <input id="cc-close-price" type="number" step="0.01" min="0" placeholder="0.09"
        style="width:100%;margin-top:4px;padding:7px 10px;border:1px solid #dde;border-radius:6px;font-size:14px;font-weight:600;">
    </div>

    <div style="margin-bottom:18px;">
      <label style="font-size:10px;color:#aaa;text-transform:uppercase;">Close Date</label>
      <input id="cc-close-date" type="date"
        style="width:100%;margin-top:4px;padding:7px 10px;border:1px solid #dde;border-radius:6px;font-size:13px;">
    </div>

    <!-- Shown only when Assigned is selected -->
    <div id="cc-assign-sell-row" style="display:none;background:#fff8e1;border:1px solid #ffe082;border-radius:8px;padding:12px 14px;margin-bottom:14px;">
      <div style="font-size:12px;font-weight:700;color:#7a5c00;margin-bottom:6px;">Assignment = stock sale at strike</div>
      <div style="font-size:12px;color:#555;margin-bottom:10px;" id="cc-assign-sell-desc"></div>
      <label style="display:flex;align-items:flex-start;gap:8px;cursor:pointer;font-size:13px;">
        <input type="checkbox" id="cc-assign-fifo-check" checked style="margin-top:2px;width:15px;height:15px;cursor:pointer;flex-shrink:0;">
        <span>Record the stock sale in the FIFO tracker<br>
          <span style="font-size:11px;color:#888;">The stock capital gain/loss will appear in the ST/LT gain section above the CC premium income.</span>
        </span>
      </label>
    </div>

    <div id="cc-close-preview" style="display:none;background:#f0fff4;border:1px solid #ade;border-radius:7px;padding:10px 14px;margin-bottom:14px;font-size:13px;"></div>

    <button id="cc-close-confirm" onclick="confirmCCClose()"
      style="width:100%;padding:10px;background:#1a2340;color:#fff;border:none;border-radius:7px;font-size:14px;font-weight:700;cursor:pointer;">
      Confirm Close
    </button>
    <div id="cc-close-status" style="margin-top:8px;font-size:12px;color:#888;text-align:center;"></div>
  </div>
</div>

<!-- CC Edit Modal -->
<div id="cc-edit-overlay" onclick="closeCCEditModal(event)"
  style="display:none;position:fixed;inset:0;background:rgba(0,0,0,.45);z-index:1000;align-items:center;justify-content:center;">
  <div onclick="event.stopPropagation()"
    style="background:#fff;border-radius:12px;padding:28px 32px;max-width:500px;width:95%;box-shadow:0 8px 40px rgba(0,0,0,.2);position:relative;">
    <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:18px;">
      <h2 style="font-size:1.05rem;font-weight:700;color:#1a2340;margin:0;">Edit Position</h2>
      <button onclick="closeCCEditModal()" style="background:none;border:none;font-size:20px;cursor:pointer;color:#aaa;padding:4px 8px;">✕</button>
    </div>
    <div style="display:grid;grid-template-columns:1fr 1fr;gap:12px;margin-bottom:14px;">
      <div>
        <label style="font-size:10px;color:#aaa;text-transform:uppercase;">Ticker</label>
        <input id="cc-edit-ticker" type="text" placeholder="AAPL" maxlength="10"
          style="width:100%;margin-top:4px;padding:7px 10px;border:1px solid #dde;border-radius:6px;font-size:14px;font-weight:700;text-transform:uppercase;box-sizing:border-box;">
      </div>
      <div>
        <label style="font-size:10px;color:#aaa;text-transform:uppercase;">Contracts</label>
        <input id="cc-edit-contracts" type="number" min="1" step="1"
          style="width:100%;margin-top:4px;padding:7px 10px;border:1px solid #dde;border-radius:6px;font-size:14px;box-sizing:border-box;">
      </div>
      <div>
        <label style="font-size:10px;color:#aaa;text-transform:uppercase;">Strike ($)</label>
        <input id="cc-edit-strike" type="number" step="0.01" min="0"
          style="width:100%;margin-top:4px;padding:7px 10px;border:1px solid #dde;border-radius:6px;font-size:14px;box-sizing:border-box;">
      </div>
      <div>
        <label style="font-size:10px;color:#aaa;text-transform:uppercase;">Expiry</label>
        <input id="cc-edit-expiry" type="date"
          style="width:100%;margin-top:4px;padding:7px 10px;border:1px solid #dde;border-radius:6px;font-size:13px;box-sizing:border-box;">
      </div>
      <div>
        <label style="font-size:10px;color:#aaa;text-transform:uppercase;">Premium / Contract ($)</label>
        <input id="cc-edit-premium" type="number" step="0.01" min="0"
          style="width:100%;margin-top:4px;padding:7px 10px;border:1px solid #dde;border-radius:6px;font-size:14px;box-sizing:border-box;">
      </div>
      <div>
        <label style="font-size:10px;color:#aaa;text-transform:uppercase;">Opened Date</label>
        <input id="cc-edit-opened-date" type="date"
          style="width:100%;margin-top:4px;padding:7px 10px;border:1px solid #dde;border-radius:6px;font-size:13px;box-sizing:border-box;">
      </div>
    </div>
    <div style="margin-bottom:18px;">
      <label style="font-size:10px;color:#aaa;text-transform:uppercase;">Notes</label>
      <input id="cc-edit-notes" type="text" placeholder="optional"
        style="width:100%;margin-top:4px;padding:7px 10px;border:1px solid #dde;border-radius:6px;font-size:13px;box-sizing:border-box;">
    </div>
    <button onclick="saveCCEdit()"
      style="width:100%;padding:10px;background:#1a2340;color:#fff;border:none;border-radius:7px;font-size:14px;font-weight:700;cursor:pointer;">
      Save Changes
    </button>
    <button id="cc-edit-assign" onclick="correctCCAssignment()" hidden
      style="width:100%;margin-top:8px;padding:9px;background:#fff;color:#1a2340;border:1px solid #dde;border-radius:7px;font-size:13px;font-weight:600;cursor:pointer;">
      Record Assignment
    </button>
    <button onclick="deleteCCPosition()"
      style="width:100%;margin-top:8px;padding:9px;background:#fff;color:#e74c3c;border:1px solid #fcc;border-radius:7px;font-size:13px;font-weight:600;cursor:pointer;">
      Delete Position
    </button>
    <div id="cc-edit-status" style="margin-top:8px;font-size:12px;color:#888;text-align:center;"></div>
  </div>
</div>

{REVIEW_PANEL}
<!-- Unified Tax Transactions Modal -->
<div id="txn-overlay" onclick="txnOverlayClick(event)"
  style="display:none;position:fixed;inset:0;background:rgba(0,0,0,.55);z-index:1100;align-items:flex-start;justify-content:center;padding:40px 16px;overflow-y:auto;">
  <div onclick="event.stopPropagation()"
    style="background:#fff;border-radius:14px;width:100%;max-width:1000px;box-shadow:0 12px 48px rgba(0,0,0,.25);overflow:hidden;">
    <div style="background:#1a2340;padding:20px 28px;display:flex;align-items:center;justify-content:space-between;">
      <div>
        <div style="color:#fff;font-size:1.1rem;font-weight:700;">📋 All Tax-Impacting Transactions</div>
        <div id="txn-subtitle" style="color:#8899bb;font-size:12px;margin-top:3px;">—</div>
      </div>
      <button onclick="closeTxnModal()" style="background:rgba(255,255,255,.1);border:none;color:#fff;font-size:18px;width:32px;height:32px;border-radius:50%;cursor:pointer;line-height:32px;text-align:center;">✕</button>
    </div>
    <div style="padding:24px 28px;">
      <div id="txn-modal-content"></div>
    </div>
  </div>
</div>

<!-- Layer reassignment modal -->
<div id="layer-change-overlay" onclick="closeLayerModal(event)"
  style="display:none;position:fixed;inset:0;background:rgba(0,0,0,.45);z-index:1000;align-items:center;justify-content:center;">
  <div onclick="event.stopPropagation()"
    style="background:#fff;border-radius:12px;padding:28px 32px;max-width:460px;width:95%;box-shadow:0 8px 40px rgba(0,0,0,.2);">
    <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:16px;">
      <h2 style="font-size:1.05rem;font-weight:700;color:#1a2340;margin:0;">Reassign Layer</h2>
      <button onclick="closeLayerModal()" style="background:none;border:none;font-size:20px;cursor:pointer;color:#aaa;padding:4px 8px;">✕</button>
    </div>
    <div id="layer-change-summary" style="background:#f8fafc;border-radius:8px;padding:10px 14px;margin-bottom:18px;font-size:13px;"></div>
    <div style="font-size:10px;font-weight:700;color:#7f8c8d;text-transform:uppercase;letter-spacing:.05em;margin-bottom:10px;">Move to layer</div>
    <div style="display:flex;flex-direction:column;gap:8px;margin-bottom:20px;">
      <button id="lbtn-1" onclick="pickLayer(1)" style="text-align:left;padding:10px 14px;border:2px solid #dde;border-radius:7px;background:#fff;cursor:pointer;font-size:13px;">
        <span style="font-weight:700;color:#4A90D9;">L1</span> &nbsp;Structural Ballast
      </button>
      <button id="lbtn-2" onclick="pickLayer(2)" style="text-align:left;padding:10px 14px;border:2px solid #dde;border-radius:7px;background:#fff;cursor:pointer;font-size:13px;">
        <span style="font-weight:700;color:#50C878;">L2</span> &nbsp;Cash-Flow Engines
      </button>
      <button id="lbtn-3" onclick="pickLayer(3)" style="text-align:left;padding:10px 14px;border:2px solid #dde;border-radius:7px;background:#fff;cursor:pointer;font-size:13px;">
        <span style="font-weight:700;color:#F5A623;">L3</span> &nbsp;Compounders
      </button>
      <button id="lbtn-4" onclick="pickLayer(4)" style="text-align:left;padding:10px 14px;border:2px solid #dde;border-radius:7px;background:#fff;cursor:pointer;font-size:13px;">
        <span style="font-weight:700;color:#E74C3C;">L4</span> &nbsp;Convexity / Optionality
      </button>
      <button id="lbtn-5" onclick="pickLayer(5)" style="text-align:left;padding:10px 14px;border:2px solid #dde;border-radius:7px;background:#fff;cursor:pointer;font-size:13px;">
        <span style="font-weight:700;color:#9B59B6;">L5</span> &nbsp;Shock Absorbers / Regime Hedges
      </button>
    </div>
    <div style="font-size:11px;color:#aaa;margin-bottom:14px;line-height:1.5;">
      History is rewritten retroactively — the layer weight chart will show this holding as always having been in the new layer, with no artificial spike.
    </div>
    <button onclick="confirmLayerChange()"
      style="width:100%;padding:10px;background:#1a2340;color:#fff;border:none;border-radius:7px;font-size:14px;font-weight:700;cursor:pointer;">
      Confirm Reassignment
    </button>
    <div id="layer-change-status" style="margin-top:8px;font-size:12px;color:#888;text-align:center;"></div>
  </div>
</div>

<!-- ── Tax Loss Harvesting Modal ──────────────────────────────────────────── -->
<div id="tlh-overlay" onclick="tlhOverlayClick(event)" style="display:none;position:fixed;inset:0;background:rgba(0,0,0,.55);z-index:1100;align-items:flex-start;justify-content:center;padding:40px 16px;overflow-y:auto;">
  <div onclick="event.stopPropagation()" style="background:#fff;border-radius:14px;width:100%;max-width:960px;box-shadow:0 12px 48px rgba(0,0,0,.25);overflow:hidden;">

    <!-- Header -->
    <div style="background:#1a2340;padding:20px 28px;display:flex;align-items:center;justify-content:space-between;">
      <div>
        <div style="color:#fff;font-size:1.1rem;font-weight:700;">✂ Tax Loss Harvesting</div>
        <div style="color:#8899bb;font-size:12px;margin-top:3px;">Model the tax impact of selling positions · bracket: <span id="tlh-bracket-label">—</span></div>
      </div>
      <button onclick="closeTLH()" style="background:rgba(255,255,255,.1);border:none;color:#fff;font-size:18px;width:32px;height:32px;border-radius:50%;cursor:pointer;line-height:32px;text-align:center;">✕</button>
    </div>

    <!-- Body -->
    <div style="padding:24px 28px;">

      <!-- Loading / error states -->
      <div id="tlh-loading" style="text-align:center;padding:40px;color:#888;">Loading positions…</div>
      <div id="tlh-error"   style="display:none;color:#e74c3c;padding:20px;font-size:13px;"></div>

      <!-- Main content (hidden until loaded) -->
      <div id="tlh-content" style="display:none;">

        <!-- Summary -->
        <div style="background:#f4f6fb;border-radius:10px;padding:20px 24px;margin-bottom:24px;">
          <div style="font-size:11px;font-weight:700;color:#7f8c8d;text-transform:uppercase;letter-spacing:.05em;margin-bottom:16px;">Harvest Summary — Selected Positions</div>

          <div style="display:grid;grid-template-columns:1fr 1fr;gap:20px;margin-bottom:20px;">
            <!-- Left: Loss / gain buckets -->
            <div>
              <div style="font-size:12px;color:#888;margin-bottom:10px;font-weight:600;">What you'd realize</div>
              <div style="display:grid;grid-template-columns:1fr 1fr;gap:10px;">
                <div style="background:#fff;border-radius:8px;padding:12px 14px;border-left:3px solid #e74c3c;">
                  <div style="font-size:10px;color:#aaa;text-transform:uppercase;margin-bottom:4px;">ST Losses</div>
                  <div id="tlh-st-loss" style="font-size:16px;font-weight:700;color:#e74c3c;">$0</div>
                </div>
                <div style="background:#fff;border-radius:8px;padding:12px 14px;border-left:3px solid #e67e22;">
                  <div style="font-size:10px;color:#aaa;text-transform:uppercase;margin-bottom:4px;">LT Losses</div>
                  <div id="tlh-lt-loss" style="font-size:16px;font-weight:700;color:#e67e22;">$0</div>
                </div>
                <div style="background:#fff;border-radius:8px;padding:12px 14px;border-left:3px solid #27ae60;">
                  <div style="font-size:10px;color:#aaa;text-transform:uppercase;margin-bottom:4px;">ST Gains</div>
                  <div id="tlh-st-gain" style="font-size:16px;font-weight:700;color:#27ae60;">$0</div>
                </div>
                <div style="background:#fff;border-radius:8px;padding:12px 14px;border-left:3px solid #2980b9;">
                  <div style="font-size:10px;color:#aaa;text-transform:uppercase;margin-bottom:4px;">LT Gains</div>
                  <div id="tlh-lt-gain" style="font-size:16px;font-weight:700;color:#2980b9;">$0</div>
                </div>
              </div>
            </div>

            <!-- Right: Tax impact -->
            <div>
              <div style="font-size:12px;color:#888;margin-bottom:10px;font-weight:600;">Tax impact</div>
              <div style="background:#fff;border-radius:8px;padding:16px;font-size:13px;line-height:2;">
                <div style="display:flex;justify-content:space-between;border-bottom:1px solid #f0f0f0;padding-bottom:6px;margin-bottom:6px;">
                  <span style="color:#666;">Current est. tax bill</span>
                  <span id="tlh-current-tax" style="font-weight:600;color:#c0392b;">—</span>
                </div>
                <div style="display:flex;justify-content:space-between;border-bottom:1px solid #f0f0f0;padding-bottom:6px;margin-bottom:6px;">
                  <span style="color:#666;">Net ST (ordinary rate <span id="tlh-st-rate">—</span>)</span>
                  <span id="tlh-net-st" style="font-weight:600;">—</span>
                </div>
                <div style="display:flex;justify-content:space-between;border-bottom:1px solid #f0f0f0;padding-bottom:6px;margin-bottom:6px;">
                  <span style="color:#666;">Net LT (qualified rate <span id="tlh-lt-rate">—</span>)</span>
                  <span id="tlh-net-lt" style="font-weight:600;">—</span>
                </div>
                <div id="tlh-ordinary-row" style="display:none;justify-content:space-between;border-bottom:1px solid #f0f0f0;padding-bottom:6px;margin-bottom:6px;">
                  <span style="color:#666;">Ordinary income offset (≤$3k)</span>
                  <span id="tlh-ordinary-save" style="font-weight:600;color:#27ae60;"></span>
                </div>
                <div id="tlh-carryforward-row" style="display:none;justify-content:space-between;border-bottom:1px solid #f0f0f0;padding-bottom:6px;margin-bottom:6px;">
                  <span style="color:#666;">Loss carry-forward</span>
                  <span id="tlh-carryforward" style="font-weight:600;color:#8899bb;"></span>
                </div>
                <div style="display:flex;justify-content:space-between;border-bottom:1px solid #f0f0f0;padding-bottom:6px;margin-bottom:6px;">
                  <span style="font-weight:600;color:#1a2340;">Harvest tax impact</span>
                  <span id="tlh-total-savings" style="font-weight:700;font-size:15px;color:#888;">$0</span>
                </div>
                <div style="display:flex;justify-content:space-between;margin-top:4px;">
                  <span style="font-weight:700;color:#1a2340;">Est. tax after harvest</span>
                  <span id="tlh-tax-after" style="font-weight:700;font-size:16px;color:#c0392b;">—</span>
                </div>
              </div>
            </div>
          </div>

          <!-- Wash sale warning -->
          <div id="tlh-wash-warning" style="display:none;background:#fff8e1;border:1px solid #f9a825;border-radius:8px;padding:12px 16px;font-size:12px;color:#795548;">
            <strong>⚠ Wash Sale Rule:</strong> <span id="tlh-wash-tickers"></span>
            You cannot repurchase these securities (or substantially identical ones) within 30 days before or after the sale.
          </div>
        </div>

        <!-- Positions table -->
        <div style="font-size:11px;font-weight:700;color:#7f8c8d;text-transform:uppercase;letter-spacing:.05em;margin-bottom:10px;">
          Positions &nbsp;<span style="font-weight:400;color:#aaa;text-transform:none;">(check to include in harvest model)</span>
        </div>
        <div style="overflow-x:auto;margin-bottom:24px;">
          <table id="tlh-table" style="width:100%;border-collapse:collapse;font-size:13px;">
            <thead>
              <tr style="border-bottom:2px solid #e8eaf0;text-align:right;">
                <th style="text-align:left;padding:8px 6px;color:#7f8c8d;font-weight:600;font-size:11px;text-transform:uppercase;">
                  <input type="checkbox" id="tlh-check-all" onchange="tlhToggleAll(this.checked)" style="cursor:pointer;"> Ticker
                </th>
                <th style="padding:8px 6px;color:#7f8c8d;font-weight:600;font-size:11px;text-transform:uppercase;">Shares</th>
                <th style="padding:8px 6px;color:#7f8c8d;font-weight:600;font-size:11px;text-transform:uppercase;">Avg Cost</th>
                <th style="padding:8px 6px;color:#7f8c8d;font-weight:600;font-size:11px;text-transform:uppercase;">Price</th>
                <th style="padding:8px 6px;color:#7f8c8d;font-weight:600;font-size:11px;text-transform:uppercase;">Mkt Value</th>
                <th style="padding:8px 6px;color:#7f8c8d;font-weight:600;font-size:11px;text-transform:uppercase;">ST P&L</th>
                <th style="padding:8px 6px;color:#7f8c8d;font-weight:600;font-size:11px;text-transform:uppercase;">LT P&L</th>
                <th style="padding:8px 6px;color:#7f8c8d;font-weight:600;font-size:11px;text-transform:uppercase;">Total P&L</th>
                <th style="padding:8px 6px;color:#7f8c8d;font-weight:600;font-size:11px;text-transform:uppercase;">Lots</th>
              </tr>
            </thead>
            <tbody id="tlh-tbody"></tbody>
          </table>
        </div>

      </div><!-- /tlh-content -->
    </div><!-- /body -->
  </div>
</div>

<!-- Lineage Modal -->
<div id="lineage-overlay" onclick="closeLineage(event)" style="display:none;position:fixed;inset:0;background:rgba(0,0,0,.55);z-index:1100;align-items:flex-start;justify-content:center;padding:40px 16px;overflow-y:auto;">
  <div onclick="event.stopPropagation()" style="background:#fff;border-radius:14px;width:100%;max-width:820px;box-shadow:0 12px 48px rgba(0,0,0,.25);overflow:hidden;">
    <div style="background:#1a2340;padding:18px 24px;display:flex;align-items:center;justify-content:space-between;">
      <div>
        <div id="lineage-title" style="color:#fff;font-size:1.05rem;font-weight:700;">Recommendation History</div>
        <div id="lineage-subtitle" style="color:#8899bb;font-size:12px;margin-top:2px;"></div>
      </div>
      <button onclick="closeLineage()" style="background:rgba(255,255,255,.1);border:none;color:#fff;font-size:18px;width:32px;height:32px;border-radius:50%;cursor:pointer;line-height:32px;text-align:center;">✕</button>
    </div>
    <div id="lineage-body" style="padding:20px 24px 24px;max-height:70vh;overflow-y:auto;"></div>
  </div>
</div>

<header>
  <div>
    <h1>Investment Dashboard</h1>
    <div class="subtitle">{today_date} &nbsp;·&nbsp; {len(today_holdings)} holdings across 5 layers</div>
  </div>
  <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;justify-content:flex-end;">
    <button id="refreshBtn" onclick="refreshDashboard()" style="font-size:12px;padding:5px 12px;border:none;border-radius:5px;background:#2d3a55;color:#e2e8f0;cursor:pointer;font-weight:500;white-space:nowrap;">↻ Refresh</button>
    <div style="display:flex;align-items:center;gap:6px;">
    <label style="font-size:11px;color:#a0aec0;white-space:nowrap;">Tax Bracket</label>
    <select onchange="onTaxBracketChange(this)" style="font-size:12px;padding:5px 10px;border:none;border-radius:5px;background:#2d3a55;color:#e2e8f0;cursor:pointer;">
      <option value="0">$150k MFJ</option>
      <option value="1">$300k MFJ</option>
      <option value="2" selected>$500k MFJ</option>
      <option value="3">$750k MFJ</option>
      <option value="4">$1M+ MFJ</option>
    </select>
    </div>
  </div>
</header>

<nav id="dash-tab-nav">
  <a href="https://optiplex.tailb97cdb.ts.net:9443/engineering/projects/investment" style="padding:10px;color:inherit;">Development Agent</a>
  <button class="dash-tab-btn active" id="tab-btn-portfolio" onclick="showDashTab('portfolio')">Portfolio</button>
  <button class="dash-tab-btn" id="tab-btn-decisions" onclick="showDashTab('decisions')">Decisions</button>
  <button class="dash-tab-btn" id="tab-btn-macro" onclick="showDashTab('macro')">📊 Macro Risk</button>
  <button class="dash-tab-btn" id="tab-btn-shadow" onclick="showDashTab('shadow');loadShadowPanel();loadAlpacaRuns()">⚙️ Agent Engine</button>
  <button class="dash-tab-btn" id="tab-btn-learning" onclick="showDashTab('learning');loadLearningPanel()">📈 Learning Lab</button>
  <button id="nav-hamburger" onclick="toggleNavMenu(event)" aria-label="Menu">&#9776;</button>
  <div id="nav-dropdown">
    <button class="nav-dd-btn" id="tab-dd-btn-portfolio" onclick="showDashTab('portfolio');closeNavMenu()">Portfolio</button>
    <button class="nav-dd-btn" id="tab-dd-btn-decisions" onclick="showDashTab('decisions');closeNavMenu()">Decisions</button>
    <button class="nav-dd-btn" id="tab-dd-btn-macro" onclick="showDashTab('macro');closeNavMenu()">📊 Macro Risk</button>
    <button class="nav-dd-btn" id="tab-dd-btn-shadow" onclick="showDashTab('shadow');loadShadowPanel();closeNavMenu()">⚙️ Agent Engine</button>
    <button class="nav-dd-btn" id="tab-dd-btn-learning" onclick="showDashTab('learning');loadLearningPanel();closeNavMenu()">📈 Learning Lab</button>
    <button class="nav-dd-btn" id="tab-dd-btn-glossary" onclick="showDashTab('glossary');closeNavMenu()">📖 Glossary</button>
  </div>
</nav>

<div id="tab-portfolio" class="dash-tab-content">
<div class="grid">

  <!-- Portfolio Decision Brief (above Holdings News per 0621) -->
  <div id="ai-insight-card">
    <h2 style="display:flex;align-items:center;justify-content:space-between;margin-bottom:14px;">
      <span style="display:flex;align-items:center;gap:6px;cursor:pointer;" onclick="toggleAiInsight()">
        <button id="ai-collapse-btn" tabindex="-1">▾</button>
        Portfolio Decision Brief
        <span id="ai-insight-timestamp" style="font-size:10px;font-weight:400;color:#718096;font-style:italic;"></span>
      </span>
      <span>
        <button class="ai-refresh-btn" onclick="loadAiInsight(true)">↻ Refresh</button>
        <button class="ai-refresh-btn" onclick="openPortfolioChat()" style="margin-left:4px;">💬 Chat</button>
      </span>
    </h2>
    <div id="macro-bar"><span class="macro-bar-loading">Loading indicators…</span></div>
    <div id="ai-insight-body"><span class="ai-loading">Loading brief…</span></div>
  </div>

  <!-- Holdings News -->
  <div id="ai-news-card">
    <h2 style="display:flex;align-items:center;justify-content:space-between;margin-bottom:14px;">
      <span style="display:flex;align-items:center;gap:6px;cursor:pointer;" onclick="toggleAiNews()">
        <button id="ai-news-collapse-btn" tabindex="-1">▾</button>
        Holdings News
        <span id="ai-news-timestamp" style="font-size:10px;font-weight:400;color:#718096;font-style:italic;"></span>
      </span>
      <span>
        <button id="ai-news-refresh" class="ai-refresh-btn" onclick="loadHoldingNews(true)">↻ Refresh</button>
      </span>
    </h2>
    <div id="ai-news-body"><span id="ai-news-loading">Loading news…</span></div>
  </div>

  <!-- KPI row -->
  <div class="kpi-row">
    <div class="kpi">
      <div class="label" id="kpi-net-label">{_html.escape(display_label)}</div>
      <div class="value" id="kpi-net-value">{f'${display_v:,.2f}' if display_v is not None else "Unavailable"}</div>
      <div class="sub" id="kpi-gross-value">{_html.escape(display_components)}</div>
      <details style="font-size:11px;line-height:1.5;margin-top:5px;"><summary>Sources &amp; coverage</summary><div id="kpi-net-status">{_html.escape(valuation_note)}</div></details>
    </div>
    <div class="kpi">
      <div class="label" id="kpi-daily-label">Daily P&amp;L · loading</div>
      <div class="value" id="kpi-daily-value" data-stock-chg="{round(total_chg, 2)}" data-stock-session="{today_date}" data-prev-total="{round(prev_total, 2)}">—</div>
      <div class="sub" id="kpi-daily-pct">—</div>
      <details style="font-size:11px;color:#7f8c8d;line-height:1.5;margin-top:5px;"><summary style="cursor:pointer;">Sources &amp; coverage</summary><div id="kpi-daily-status">Session {today_date} · tracked holdings</div></details>
    </div>
    <div class="kpi">
      <div class="label">SPY Change</div>
      <div class="value {spy_class}">{pct(spy_chg)}</div>
    </div>
    <div class="kpi kpi-link" onclick="document.getElementById('holdings-table').scrollIntoView({{behavior:'smooth',block:'start'}})">
      <div class="label">Stock Gain vs Cost</div>
      <div class="value {gain_class_main}">{money(total_gain_dollars)}</div>
      <div class="sub {gain_class_main}">{pct(total_gain_pct)}</div>
    </div>
    <div class="kpi kpi-link" onclick="document.getElementById('div-card').scrollIntoView({{behavior:'smooth',block:'start'}})">
      <div class="label">Est. Annual Dividends (After-Tax)</div>
      <div class="value" id="kpi-div-value" style="color:#27ae60;">—</div>
      <div class="sub" id="kpi-div-yield" style="color:#aaa;"></div>
    </div>
    <div class="kpi kpi-link" onclick="document.getElementById('cc-tracker-card').scrollIntoView({{behavior:'smooth',block:'start'}})">
      <div class="label">CC Income (YTD)</div>
      <div class="value" style="color:{'#27ae60' if cc_ytd > 0 else '#aaa'};">{money(cc_ytd) if cc_ytd else "—"}</div>
      <div class="sub" style="color:#aaa;">{f"Lifetime: {money(cc_lifetime)} · {cc_trade_count} trades" if cc_lifetime else "No closed positions yet"}</div>
    </div>
    <div class="kpi kpi-link" onclick="document.getElementById('realized-gains-card').scrollIntoView({{behavior:'smooth',block:'start'}})">
      <div class="label" id="kpi-tax-label">Est. Tax Bill</div>
      <button type="button" id="review-count" onclick="event.stopPropagation();openLossReviews()" hidden
        style="background:none;border:none;padding:2px 0;color:#195684;font-size:12px;text-decoration:underline;cursor:pointer"></button>
      <div class="value" id="kpi-tax-value" style="color:#c0392b;">—</div>
      <div class="sub" id="kpi-tax-sub" style="color:#aaa;font-size:11px;"></div>
    </div>
  </div>

  <!-- Investment Goals & Strategy -->
  <div class="card" id="goals-card">
    <h2 style="display:flex;align-items:center;justify-content:space-between;margin-bottom:14px;">
      Investment Goals &amp; Strategy
      <span style="font-size:11px;color:#aaa;font-weight:400;">auto-updates with dividend data</span>
    </h2>

    <div class="goals-grid">

      <!-- Dividend Goal (wide left column) -->
      <div style="background:#f8fffe;border:1px solid #d4edda;border-radius:8px;padding:14px 16px;">
        <div style="font-size:11px;font-weight:700;color:#27ae60;text-transform:uppercase;letter-spacing:.05em;margin-bottom:8px;">
          Dividend Goal — $2,500 / mo by 2036
        </div>
        <!-- current status row -->
        <div style="display:flex;align-items:center;gap:16px;margin-bottom:10px;">
          <div>
            <div style="display:flex;align-items:baseline;gap:6px;">
              <span id="goal-div-monthly" style="font-size:26px;font-weight:700;color:#1a2340;">—</span>
              <span style="font-size:12px;color:#7f8c8d;">/ mo gross</span>
            </div>
            <div id="goal-div-net" style="font-size:11px;color:#7f8c8d;">after tax: —</div>
          </div>
          <div style="flex:1;">
            <div style="background:#e8f5e9;border-radius:4px;height:8px;overflow:hidden;margin-bottom:4px;">
              <div id="goal-div-bar" style="height:100%;background:linear-gradient(90deg,#27ae60,#1abc9c);border-radius:4px;width:0%;transition:width .5s;"></div>
            </div>
            <div style="display:flex;justify-content:space-between;font-size:10px;">
              <span id="goal-div-pct" style="color:#27ae60;font-weight:600;">0% of target</span>
              <span style="color:#aaa;">$2,500/mo by 2036</span>
            </div>
          </div>
        </div>
        <div id="goal-div-gap"  style="font-size:11px;color:#7f8c8d;margin-bottom:2px;"></div>
        <div id="goal-div-cagr" style="font-size:11px;color:#7f8c8d;margin-bottom:10px;"></div>

        <!-- Portfolio Value Goal -->
        <div style="border-top:1px dashed #c8e6c9;padding-top:10px;margin-bottom:10px;">
          <div style="font-size:11px;font-weight:700;color:#2980b9;text-transform:uppercase;letter-spacing:.05em;margin-bottom:6px;">
            Portfolio Value Goal — $2M by 2036
          </div>
          <div style="display:flex;align-items:center;gap:16px;">
            <div>
              <div style="display:flex;align-items:baseline;gap:5px;">
                <span id="goal-port-value" style="font-size:22px;font-weight:700;color:#1a2340;">{f'${display_v:,.0f}' if display_v is not None else '—'}</span>
                <span id="goal-port-basis" style="font-size:11px;color:#7f8c8d;">{display_basis}</span>
              </div>
            </div>
            <div style="flex:1;">
              <div style="background:#dbeafe;border-radius:4px;height:8px;overflow:hidden;margin-bottom:4px;">
                <div id="goal-port-bar" style="height:100%;background:linear-gradient(90deg,#2980b9,#3498db);border-radius:4px;width:{display_pct}%;transition:width .5s;"></div>
              </div>
              <div style="display:flex;justify-content:space-between;font-size:10px;">
                <span id="goal-port-pct" style="color:#2980b9;font-weight:600;">{f'{display_pct:.1f}% of $2M target' if display_v is not None else 'Portfolio value unavailable'}</span>
                <span style="color:#aaa;">$2,000,000 by 2036</span>
              </div>
            </div>
          </div>
          <div id="goal-port-cagr" style="font-size:11px;color:#7f8c8d;margin-top:4px;"></div>
        </div>

        <!-- Quarterly targets (dividend + portfolio combined) -->
        <div id="goal-div-milestones" style="font-size:11px;"></div>
      </div>

      <!-- Right column: Barbell + Principles stacked -->
      <div style="display:flex;flex-direction:column;gap:14px;">

        <!-- Layer Allocation vs Target -->
        <div style="background:#fff;border:1px solid #e0e7ef;border-radius:8px;padding:12px 14px;">
          <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:12px;">
            <div style="font-size:11px;font-weight:700;color:#1a2340;text-transform:uppercase;letter-spacing:.05em;">
              Layer Allocation vs Target
            </div>
            <div style="font-size:9px;color:#bbb;letter-spacing:.03em;">bar scale: 0–50%</div>
          </div>
          <div id="goal-layer-alloc" style="font-size:11px;">
            <div style="color:#aaa;font-style:italic;">Loading…</div>
          </div>
        </div>

      </div><!-- end right column -->

    </div>
  </div>

  <!-- Main charts row -->
  <div class="card">
    <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:8px;margin-bottom:4px;">
      <h2 style="margin:0;">Stocks vs SPY — Cumulative Return <span style="font-size:11px;font-weight:400;color:#aaa;">(time-weighted stock history; excludes options and cash, since Feb 11 2026)</span></h2>
      <div id="cum-tf-btns" style="display:flex;gap:4px;">
        {cum_tf_buttons_html}
      </div>
    </div>
    <canvas id="cumChart"></canvas>
  </div>

  <!-- Layer weight drift + today bar -->
  <div class="two-col">
    <div class="card">
      <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:8px;margin-bottom:4px;">
        <h2 style="margin:0;">Layer Weight Over Time (%)</h2>
        <div id="wt-tf-btns" style="display:flex;gap:4px;">
          {wt_tf_buttons_html}
        </div>
      </div>
      <canvas id="weightChart"></canvas>
    </div>
    <div class="card">
      <h2>Today's Layer Performance</h2>
      <canvas id="layerBar"></canvas>
    </div>
  </div>

  <!-- Layer table -->
  <div class="card">
    <h2>Layer Summary — {today_date}</h2>
    <div class="table-scroll">
    <table>
      <thead><tr><th>Layer</th><th>Value</th><th>Weight</th><th>Δ $</th><th>Δ %</th><th>Next Earnings</th></tr></thead>
      <tbody>{layer_rows}</tbody>
    </table>
    </div>
  </div>

  <!-- Holdings table -->
  <div class="card">
    <h2 style="display:flex;align-items:baseline;gap:12px;flex-wrap:wrap;">Holdings — {today_date}<span style="font-size:11px;font-weight:400;color:#aaa;">holdings.csv updated {holdings_updated_str}</span></h2>
    {_portfolio_health_chip(portfolio_health["portfolio"])}

    <!-- Add position form -->
    <details style="margin-bottom:16px;">
      <summary style="cursor:pointer;font-size:12px;font-weight:600;color:#7f8c8d;text-transform:uppercase;letter-spacing:.05em;padding:6px 0;">
        + Add Position
      </summary>
      <div style="margin-top:12px;padding:14px 16px;background:#f8fafc;border-radius:8px;border:1px solid #eee;">
        <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:10px;margin-bottom:12px;">
          <div>
            <label style="font-size:10px;color:#aaa;text-transform:uppercase;">Ticker</label>
            <input id="add-pos-ticker" placeholder="e.g. AAPL" autocomplete="off"
              style="width:100%;margin-top:3px;padding:6px 8px;border:1px solid #dde;border-radius:5px;font-size:13px;text-transform:uppercase;">
          </div>
          <div>
            <label style="font-size:10px;color:#aaa;text-transform:uppercase;">Shares</label>
            <input id="add-pos-shares" type="number" step="0.001" min="0" placeholder="100"
              style="width:100%;margin-top:3px;padding:6px 8px;border:1px solid #dde;border-radius:5px;font-size:13px;">
          </div>
          <div>
            <label style="font-size:10px;color:#aaa;text-transform:uppercase;">Avg Cost / Share ($)</label>
            <input id="add-pos-cost" type="number" step="0.01" min="0" placeholder="150.00"
              style="width:100%;margin-top:3px;padding:6px 8px;border:1px solid #dde;border-radius:5px;font-size:13px;">
          </div>
          <div>
            <label style="font-size:10px;color:#aaa;text-transform:uppercase;">Layer</label>
            <select id="add-pos-layer"
              style="width:100%;margin-top:3px;padding:6px 8px;border:1px solid #dde;border-radius:5px;font-size:13px;background:#fff;">
              <option value="1">L1 — Structural Ballast</option>
              <option value="2">L2 — Cash-Flow Engines</option>
              <option value="3" selected>L3 — Compounders</option>
              <option value="4">L4 — Convexity / Optionality</option>
              <option value="5">L5 — Shock Absorbers / Hedges</option>
            </select>
          </div>
        </div>
        <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;">
          <button onclick="addHolding()"
            style="padding:7px 18px;background:#1a2340;color:#fff;border:none;border-radius:6px;font-size:13px;font-weight:600;cursor:pointer;">
            Add Position
          </button>
          <span id="add-pos-status" style="font-size:12px;color:#7f8c8d;"></span>
        </div>
        <div style="font-size:11px;color:#aaa;margin-top:10px;line-height:1.5;">
          After adding, use <b>Lots</b> to record the tax purchase date(s) and cost basis for each lot.
          The current market price is fetched automatically — the position will appear in the table after saving.
        </div>
      </div>
    </details>

    <!-- Track Candidate form -->
    <details style="margin-bottom:16px;">
      <summary style="cursor:pointer;font-size:12px;font-weight:600;color:#7f8c8d;text-transform:uppercase;letter-spacing:.05em;padding:6px 0;">
        + Track Candidate
      </summary>
      <div style="margin-top:12px;padding:14px 16px;background:#f8fafc;border-radius:8px;border:1px solid #eee;">
        <div style="font-size:11px;color:#888;margin-bottom:10px;line-height:1.5;">
          Add any ticker to the candidate universe. Fundamentals will be fetched automatically and the opportunity pipeline runs when available.
        </div>
        <div style="display:flex;align-items:flex-end;gap:10px;flex-wrap:wrap;">
          <div>
            <label style="font-size:10px;color:#aaa;text-transform:uppercase;">Ticker</label>
            <input id="cand-ticker" placeholder="e.g. INCY" maxlength="12" autocomplete="off"
              style="display:block;margin-top:3px;padding:6px 10px;border:1px solid #dde;border-radius:5px;font-size:13px;text-transform:uppercase;width:110px;">
          </div>
          <div style="flex:1;min-width:160px;">
            <label style="font-size:10px;color:#aaa;text-transform:uppercase;">Why interested? (optional)</label>
            <input id="cand-notes" placeholder="e.g. strong moat, undervalued" autocomplete="off"
              style="display:block;margin-top:3px;padding:6px 10px;border:1px solid #dde;border-radius:5px;font-size:13px;width:100%;">
          </div>
          <button onclick="addCandidate()"
            style="padding:7px 18px;background:#1a2340;color:#fff;border:none;border-radius:6px;font-size:13px;font-weight:600;cursor:pointer;white-space:nowrap;">
            Track
          </button>
          <span id="cand-status" style="font-size:12px;color:#7f8c8d;"></span>
        </div>
      </div>
    </details>

    <div class="table-scroll" id="holdings-scroll-wrap">
    <table id="holdings-table">
      <thead id="holdings-thead"><tr><th>Ticker</th><th class="col-hide-sm">Shares</th><th class="col-hide-sm">Avg Cost</th><th>Price</th><th>Value</th><th>Total Gain</th><th>Daily Δ</th><th class="col-hide-sm">Weight</th><th class="col-hide-sm">Next Earnings</th><th>Layer</th><th class="col-hide-sm">Tax Lots</th><th class="col-hide-sm">Thesis</th><th class="col-hide-sm" title="Macro risk scores: Rate · Inflation · Dollar · Geo (hover each row for details)">Macro ⓘ</th></tr></thead>
      <tbody>{holdings_rows}</tbody>
    </table>
    </div>
    <p style="font-size:11px;color:#aaa;margin-top:8px;">ST = short-term (&lt;1yr) · LT = long-term (≥1yr) — derived from your tax lots. Click <b>Lots</b> to add or view purchase history.</p>
  </div>

  <!-- Realized Gains & Tax Estimate -->
  <div class="card" id="realized-gains-card">
    <h2 style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:8px;">
      <span>Realized Gains &amp; Tax Estimate</span>
      <div style="display:flex;gap:8px;align-items:center;">
        <select id="gains-year-filter" onchange="renderRealizedGains()" style="font-size:12px;padding:4px 8px;border:1px solid #dde;border-radius:5px;background:#f9f9f9;cursor:pointer;">
          <option value="cur">This Year</option>
          <option value="all">All Time</option>
        </select>
        <button onclick="renderRealizedGains()" style="font-size:11px;padding:4px 12px;background:#f4f6f9;border:1px solid #dde;border-radius:5px;cursor:pointer;color:#555;">↻</button>
        <button class="reviewLink" onclick="openLossReviews()">Review calls</button>
        <button onclick="openTxnModal()" style="font-size:11px;padding:4px 12px;background:#f4f6f9;border:1px solid #dde;border-radius:5px;cursor:pointer;color:#555;font-weight:600;">📋 All Transactions</button>
        <button onclick="openTLH()" style="font-size:11px;padding:4px 12px;background:#1a2340;border:none;border-radius:5px;cursor:pointer;color:#fff;font-weight:600;">✂ Tax Harvesting</button>
      </div>
    </h2>

    <!-- KPI row -->
    <div style="display:grid;grid-template-columns:repeat(3,1fr);gap:12px;margin-bottom:18px;" id="gains-kpi-row">
      <div style="background:#f8fafc;border-radius:8px;padding:14px 16px;">
        <div style="font-size:10px;color:#aaa;text-transform:uppercase;letter-spacing:.05em;margin-bottom:4px;">Total Realized G/L</div>
        <div id="gains-total" style="font-size:22px;font-weight:700;color:#1a2340;">—</div>
        <div id="gains-txn-count" style="font-size:11px;color:#aaa;margin-top:2px;"></div>
      </div>
      <div style="background:#fff0f0;border-radius:8px;padding:14px 16px;border-left:3px solid #e74c3c;">
        <div style="font-size:10px;color:#aaa;text-transform:uppercase;letter-spacing:.05em;margin-bottom:4px;">Short-Term (&lt;1yr)</div>
        <div id="gains-st" style="font-size:22px;font-weight:700;color:#e74c3c;">—</div>
        <div id="gains-st-sub" style="font-size:11px;color:#aaa;margin-top:2px;">Taxed as ordinary income</div>
      </div>
      <div style="background:#f0fff4;border-radius:8px;padding:14px 16px;border-left:3px solid #27ae60;">
        <div style="font-size:10px;color:#aaa;text-transform:uppercase;letter-spacing:.05em;margin-bottom:4px;">Long-Term (≥1yr)</div>
        <div id="gains-lt" style="font-size:22px;font-weight:700;color:#27ae60;">—</div>
        <div style="font-size:11px;color:#aaa;margin-top:2px;">Preferred cap gains rate</div>
      </div>
    </div>

    <!-- Tax estimate row -->
    <div style="background:#f4f6f9;border-radius:8px;padding:14px 18px;margin-bottom:16px;">
      <div style="font-size:10px;font-weight:700;color:#7f8c8d;text-transform:uppercase;letter-spacing:.05em;margin-bottom:10px;">
        Estimated Federal Tax
        <span style="font-weight:400;text-transform:none;letter-spacing:0;margin-left:6px;color:#bbb;">Adjust rates for your bracket · saved in browser</span>
      </div>
      <div style="display:flex;gap:20px;flex-wrap:wrap;align-items:flex-end;">
        <div>
          <label style="font-size:10px;color:#aaa;text-transform:uppercase;">ST Rate</label>
          <div style="display:flex;align-items:center;gap:4px;margin-top:3px;">
            <input id="tax-st-rate" type="number" min="0" max="60" step="0.5" value="35"
              oninput="renderRealizedGains()"
              style="width:64px;padding:5px 7px;border:1px solid #dde;border-radius:5px;font-size:13px;font-weight:600;">
            <span style="font-size:13px;color:#555;">%</span>
          </div>
        </div>
        <div>
          <label style="font-size:10px;color:#aaa;text-transform:uppercase;">LT Rate</label>
          <div style="display:flex;align-items:center;gap:4px;margin-top:3px;">
            <input id="tax-lt-rate" type="number" min="0" max="40" step="0.5" value="20"
              oninput="renderRealizedGains()"
              style="width:64px;padding:5px 7px;border:1px solid #dde;border-radius:5px;font-size:13px;font-weight:600;">
            <span style="font-size:13px;color:#555;">%</span>
          </div>
        </div>
        <div>
          <label style="font-size:10px;color:#aaa;text-transform:uppercase;">NIIT (3.8%)</label>
          <div style="margin-top:6px;">
            <label style="display:flex;align-items:center;gap:6px;cursor:pointer;font-size:13px;">
              <input id="tax-niit" type="checkbox" onchange="renderRealizedGains()" style="width:15px;height:15px;cursor:pointer;">
              <span style="color:#555;">Include</span>
            </label>
          </div>
        </div>
        <div style="padding-bottom:2px;">
          <div style="font-size:10px;color:#aaa;text-transform:uppercase;margin-bottom:4px;">Est. ST Tax</div>
          <div id="tax-est-st" style="font-size:18px;font-weight:700;color:#c0392b;">—</div>
        </div>
        <div style="padding-bottom:2px;">
          <div style="font-size:10px;color:#aaa;text-transform:uppercase;margin-bottom:4px;">Est. LT Tax</div>
          <div id="tax-est-lt" style="font-size:18px;font-weight:700;color:#27ae60;">—</div>
        </div>
        <div style="padding-bottom:2px;border-left:2px solid #dde;padding-left:18px;">
          <div style="font-size:10px;color:#aaa;text-transform:uppercase;margin-bottom:4px;">Total Est. Tax</div>
          <div id="tax-est-total" style="font-size:22px;font-weight:700;color:#1a2340;">—</div>
        </div>
      </div>
      <div style="font-size:10px;color:#bbb;margin-top:8px;">Federal only · does not include state taxes · consult a tax advisor</div>
    </div>
  </div>

  <!-- Buffett Deep-Dive Analyzer -->
  <div class="card" id="buffett-deep-card">
    <h2 style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:8px;">
      <span>Buffett Deep-Dive Analyzer</span>
      <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;">
        <div style="display:flex;background:#f0f2f5;border-radius:6px;padding:3px;gap:2px;">
          <button id="deep-mode-btn-annual" onclick="setDeepMode('annual')"
            style="padding:4px 12px;border:none;border-radius:4px;font-size:12px;font-weight:600;cursor:pointer;background:#1a2340;color:#fff;">Annual</button>
          <button id="deep-mode-btn-ttm" onclick="setDeepMode('ttm')"
            style="padding:4px 12px;border:none;border-radius:4px;font-size:12px;font-weight:600;cursor:pointer;background:transparent;color:#888;">TTM</button>
        </div>
        <input id="deep-ticker-input" placeholder="e.g. AAPL" maxlength="10"
          style="width:100px;padding:5px 10px;border:1px solid #dde;border-radius:5px;font-size:13px;text-transform:uppercase;"
          onkeydown="if(event.key==='Enter')runDeepAnalysis()">
        <button onclick="runDeepAnalysis()"
          style="padding:5px 16px;background:#1a2340;color:#fff;border:none;border-radius:5px;font-size:13px;font-weight:600;cursor:pointer;">
          Analyze
        </button>
      </div>
    </h2>
    <div id="deep-status" style="font-size:13px;color:#7f8c8d;min-height:20px;"></div>

    <!-- Summary bar (hidden until result loads) -->
    <div id="deep-summary" style="display:none;align-items:center;gap:20px;flex-wrap:wrap;
         background:#f8fafc;border-radius:8px;padding:14px 18px;margin:14px 0;">
      <div>
        <div style="font-size:10px;color:#aaa;text-transform:uppercase;letter-spacing:.04em;">Ticker</div>
        <div id="deep-ticker-label" style="font-size:22px;font-weight:800;color:#1a2340;"></div>
      </div>
      <div>
        <div style="font-size:10px;color:#aaa;text-transform:uppercase;letter-spacing:.04em;">Price</div>
        <div id="deep-price-label" style="font-size:22px;font-weight:700;color:#1a2340;"></div>
      </div>
      <div style="border-left:2px solid #dde;padding-left:18px;">
        <div style="font-size:10px;color:#aaa;text-transform:uppercase;letter-spacing:.04em;">Buffett Score</div>
        <div id="deep-score-label" style="font-size:28px;font-weight:800;"></div>
      </div>
      <div id="deep-score-bar-wrap" style="flex:1;min-width:180px;">
        <div style="background:#e8ecf0;border-radius:4px;height:8px;overflow:hidden;">
          <div id="deep-score-bar" style="height:8px;border-radius:4px;transition:width .4s;"></div>
        </div>
        <div id="deep-score-label2" style="font-size:11px;color:#888;margin-top:4px;"></div>
        <div id="deep-source-label" style="font-size:10px;color:#bbb;margin-top:3px;"></div>
      </div>
    </div>

    <!-- Results table -->
    <div id="deep-results-wrap"></div>
  </div>

  <!-- Covered Call Analyzer -->
  <div class="card" id="cc-card">
    <h2>Covered Call Analyzer</h2>
    <div style="display:flex;gap:12px;align-items:center;flex-wrap:wrap;margin-bottom:14px;">
      <select id="cc-ticker" onchange="onCCTickerChange(this.value)" style="padding:8px 12px;border:1px solid #dde;border-radius:6px;font-size:13px;background:#fff;color:#2c3e50;min-width:160px;">
        <option value="">Select a holding…</option>
        {cc_ticker_options}
      </select>
      <button id="cc-btn" onclick="analyzeCoveredCall()"
        style="padding:8px 18px;background:#1a2340;color:#fff;border:none;border-radius:6px;font-size:13px;font-weight:600;cursor:pointer;">
        Get Recommendations
      </button>
      <button id="cc-refresh-btn" onclick="analyzeCoveredCall(true)" style="display:none;padding:6px 12px;background:#fff;color:#555;border:1px solid #dde;border-radius:6px;font-size:12px;cursor:pointer;">
        ↺ Force Refresh
      </button>
      <button id="cc-ai-btn" onclick="getAIAnalysis()" disabled
        style="padding:8px 18px;background:#b0a8e0;color:#fff;border:none;border-radius:6px;font-size:13px;font-weight:600;cursor:not-allowed;opacity:0.6;">
        🤖 AI Analysis
      </button>
      <span id="cc-status" style="font-size:12px;color:#7f8c8d;"></span>
    </div>
    <div id="cc-results"></div>
    <div id="cc-ai-panel" style="display:none;margin-top:1rem;border:1.5px solid #6c5ce7;border-radius:8px;padding:1rem;background:#f8f7ff;">
      <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:0.75rem;">
        <div style="font-weight:700;color:#6c5ce7;font-size:14px;">
          🤖 AI Analysis
          <span id="cc-ai-model" style="font-size:11px;background:#e8e5ff;padding:2px 7px;border-radius:4px;color:#6c5ce7;margin-left:0.5rem;font-weight:500;"></span>
        </div>
        <button class="btn-invest-chat"
          onclick="openInvestChat('cc',document.getElementById('cc-ticker').value,document.getElementById('cc-ticker').value+' — Covered Call Chat',['Is now a good time to sell?','What if the stock drops 5%?','Explain the regret probability','Should I pick a different strike?'])">💬 Chat</button>
      </div>
      <div id="cc-ai-content"></div>
    </div>
  </div>

  <!-- ── AI Chat Panel (fixed right drawer, shared by winner + CC contexts) ── -->
  <div id="invest-chat-panel" style="display:none;flex-direction:column;">
    <div id="invest-chat-header">
      <div id="invest-chat-header-text">
        <span id="invest-chat-label">AI Chat</span>
        <span id="invest-chat-title"></span>
      </div>
      <div id="invest-chat-header-btns">
        <button id="invest-chat-clear" onclick="icClear()" style="display:none;">Clear</button>
        <button id="invest-chat-close" onclick="closeInvestChat()">×</button>
      </div>
    </div>
    <div id="invest-chat-body">
      <div id="invest-chat-empty">Ask follow-up questions about this analysis.</div>
      <div id="invest-chat-messages"></div>
      <div id="invest-chat-error" style="display:none;"></div>
    </div>
    <div id="invest-chat-input-area">
      <div id="invest-chat-chips"></div>
      <div id="invest-chat-input-row">
        <textarea id="invest-chat-input" rows="2" placeholder="Ask something… (Enter to send, Shift+Enter for newline)"></textarea>
        <button id="invest-chat-send" onclick="icSend()" title="Send">↑</button>
      </div>
    </div>
  </div>

  <!-- Covered Call Position Tracker -->
  <div class="card" id="cc-tracker-card">
    <h2 class="cc-tracker-heading">
      Covered Call Position Tracker
      <span class="cc-tracker-actions">
        <button onclick="evaluateCCPositions()" id="cc-eval-btn" style="font-size:11px;padding:4px 12px;background:#e8f5e9;border:1px solid #a5d6a7;border-radius:5px;cursor:pointer;color:#2e7d32;font-weight:600;">🔄 Evaluate Positions</button>
        <button onclick="importCCFromCSV()" style="font-size:11px;padding:4px 12px;background:#f4f6f9;border:1px solid #dde;border-radius:5px;cursor:pointer;color:#555;font-weight:500;">⬆ Import CSV</button>
        <button onclick="loadCCPositions()" style="font-size:11px;padding:4px 12px;background:#f4f6f9;border:1px solid #dde;border-radius:5px;cursor:pointer;color:#555;font-weight:500;">↻ Refresh</button>
      </span>
    </h2>

    <!-- Evaluate positions panel -->
    <div id="cc-eval-panel" style="display:none;margin-bottom:1rem;border:1.5px solid #27ae60;border-radius:8px;padding:1rem;background:#f0fdf4;">
      <div style="font-weight:700;color:#27ae60;margin-bottom:0.75rem;font-size:14px;">🔄 Position Evaluations</div>
      <div id="cc-eval-content"></div>
    </div>

    <!-- Log new position form -->
    <details style="margin-bottom:16px;">
      <summary style="cursor:pointer;font-size:12px;font-weight:600;color:#7f8c8d;text-transform:uppercase;letter-spacing:.05em;padding:6px 0;">
        + Log New Position
      </summary>
      <div style="margin-top:12px;padding:14px 16px;background:#f8fafc;border-radius:8px;border:1px solid #eee;">
        <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:10px;margin-bottom:10px;">
          <div><label style="font-size:10px;color:#aaa;text-transform:uppercase;">Ticker</label>
            <input id="cc-log-ticker" placeholder="e.g. EW" style="width:100%;margin-top:3px;padding:6px 8px;border:1px solid #dde;border-radius:5px;font-size:13px;text-transform:uppercase;"></div>
          <div><label style="font-size:10px;color:#aaa;text-transform:uppercase;">Contracts</label>
            <input id="cc-log-contracts" type="number" min="1" placeholder="1" style="width:100%;margin-top:3px;padding:6px 8px;border:1px solid #dde;border-radius:5px;font-size:13px;"></div>
          <div><label style="font-size:10px;color:#aaa;text-transform:uppercase;">Strike ($)</label>
            <input id="cc-log-strike" type="number" step="0.5" placeholder="100.00" style="width:100%;margin-top:3px;padding:6px 8px;border:1px solid #dde;border-radius:5px;font-size:13px;"></div>
          <div><label style="font-size:10px;color:#aaa;text-transform:uppercase;">Expiry</label>
            <input id="cc-log-expiry" type="date" style="width:100%;margin-top:3px;padding:6px 8px;border:1px solid #dde;border-radius:5px;font-size:13px;"></div>
          <div><label style="font-size:10px;color:#aaa;text-transform:uppercase;">Premium / Contract ($)</label>
            <input id="cc-log-premium" type="number" step="0.01" placeholder="2.50" style="width:100%;margin-top:3px;padding:6px 8px;border:1px solid #dde;border-radius:5px;font-size:13px;"></div>
          <div><label style="font-size:10px;color:#aaa;text-transform:uppercase;">Opened</label>
            <input id="cc-log-date" type="date" style="width:100%;margin-top:3px;padding:6px 8px;border:1px solid #dde;border-radius:5px;font-size:13px;"></div>
        </div>
        <div style="margin-bottom:10px;">
          <label style="font-size:10px;color:#aaa;text-transform:uppercase;">Notes (optional)</label>
          <input id="cc-log-notes" placeholder="e.g. earnings next week" style="width:100%;margin-top:3px;padding:6px 8px;border:1px solid #dde;border-radius:5px;font-size:13px;">
        </div>
        <button onclick="logCCPosition()"
          style="padding:7px 18px;background:#1a2340;color:#fff;border:none;border-radius:6px;font-size:13px;font-weight:600;cursor:pointer;">
          Log Position
        </button>
        <span id="cc-log-status" style="margin-left:10px;font-size:12px;color:#7f8c8d;"></span>
      </div>
    </details>

    <!-- Positions table -->
    <div id="cc-tracker-status" style="font-size:12px;color:#7f8c8d;">Loading…</div>
    <div id="cc-tracker-results"></div>

  </div>

  <!-- Dividend Timeline Chart -->
  <div class="card">
    <h2>Dividend Income by Month</h2>
    <div id="div-timeline-status" style="font-size:12px;color:#7f8c8d;">Loading…</div>
    <canvas id="divTimelineChart" style="max-height:220px;display:none;"></canvas>
  </div>

  <!-- Dividends -->
  <div class="card" id="div-card">
    <h2 style="display:flex;align-items:center;justify-content:space-between;">
      Upcoming Dividends
      <button onclick="loadDividends()" style="font-size:11px;padding:4px 12px;background:#f4f6f9;border:1px solid #dde;border-radius:5px;cursor:pointer;color:#555;font-weight:500;">↻ Refresh</button>
    </h2>
    <div id="div-status" style="font-size:12px;color:#7f8c8d;">Loading…</div>
    <div id="div-results"></div>

    <!-- Ticker Lookup -->
    <div style="margin-top:24px;padding-top:18px;border-top:1px solid #eee;">
      <h2 style="margin-bottom:12px;">Dividend Lookup</h2>
      <div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap;">
        <input id="lookup-ticker" type="text" placeholder="Ticker (e.g. VYM)"
          style="padding:7px 12px;border:1px solid #dde;border-radius:6px;font-size:13px;width:130px;text-transform:uppercase;"
          onkeydown="if(event.key==='Enter') lookupDividend()">
        <input id="lookup-shares" type="number" placeholder="# Shares" min="1"
          style="padding:7px 12px;border:1px solid #dde;border-radius:6px;font-size:13px;width:120px;"
          onkeydown="if(event.key==='Enter') lookupDividend()">
        <button onclick="lookupDividend()"
          style="padding:7px 18px;background:#1a2340;color:#fff;border:none;border-radius:6px;font-size:13px;font-weight:600;cursor:pointer;">
          Look Up
        </button>
        <span id="lookup-status" style="font-size:12px;color:#7f8c8d;"></span>
      </div>
      <div id="lookup-results" style="margin-top:14px;"></div>
    </div>
  </div>

  <!-- Buffett Screener -->
  <div class="card" id="buffett-card">
    <h2 style="display:flex;align-items:center;justify-content:space-between;margin-bottom:12px;">
      Buffett Screener — NYSE + NASDAQ Winners
      <span style="display:flex;gap:6px;align-items:center;">
        <button id="buffett-run-btn" onclick="triggerBuffettScan()"
          style="font-size:11px;padding:4px 12px;background:#1a2340;color:#fff;border:none;border-radius:5px;cursor:pointer;font-weight:500;">
          ▶ Run Scan
        </button>
        <button onclick="loadBuffett()"
          style="font-size:11px;padding:4px 10px;background:#f4f6f9;border:1px solid #dde;border-radius:5px;cursor:pointer;color:#555;">
          ↻
        </button>
      </span>
    </h2>

    <!-- Status banner -->
    <div id="buffett-status-bar" style="margin-bottom:12px;"></div>

    <!-- Progress bar (hidden when idle) -->
    <div id="buffett-progress-wrap" style="display:none;margin-bottom:12px;">
      <div style="display:flex;justify-content:space-between;font-size:11px;color:#7f8c8d;margin-bottom:4px;">
        <span id="buffett-progress-label">Scanning…</span>
        <span id="buffett-progress-pct"></span>
      </div>
      <div style="background:#eef0f4;border-radius:4px;height:8px;overflow:hidden;">
        <div id="buffett-progress-bar"
          style="height:100%;background:linear-gradient(90deg,#2980b9,#27ae60);border-radius:4px;transition:width .4s ease;width:0%;"></div>
      </div>
      <div id="buffett-eta" style="font-size:11px;color:#7f8c8d;margin-top:4px;"></div>
    </div>

    <!-- Criteria chips -->
    <div style="display:flex;flex-wrap:wrap;gap:5px;margin-bottom:14px;">
      <span style="font-size:10px;padding:2px 7px;background:#e8f8f0;color:#27ae60;border-radius:10px;border:1px solid #b2dfcc;">Gross ≥40%</span>
      <span style="font-size:10px;padding:2px 7px;background:#f4f6f9;color:#555;border-radius:10px;border:1px solid #dde;">SG&amp;A ≤30%</span>
      <span style="font-size:10px;padding:2px 7px;background:#e8f8f0;color:#27ae60;border-radius:10px;border:1px solid #b2dfcc;">Net Income ≥20%</span>
      <span style="font-size:10px;padding:2px 7px;background:#f4f6f9;color:#555;border-radius:10px;border:1px solid #dde;">Interest ≤15%</span>
      <span style="font-size:10px;padding:2px 7px;background:#f4f6f9;color:#555;border-radius:10px;border:1px solid #dde;">CapEx ≤50%</span>
      <span style="font-size:10px;padding:2px 7px;background:#e8f8f0;color:#27ae60;border-radius:10px;border:1px solid #b2dfcc;">Cash &gt; Debt</span>
      <span style="font-size:10px;padding:2px 7px;background:#ebf5fb;color:#2980b9;border-radius:10px;border:1px solid #aed6f1;">+ P/E · P/FCF · EV/EBITDA</span>
    </div>

    <!-- Winners table -->
    <div id="buffett-results"></div>

    <!-- Log panel (collapsible) -->
    <div id="buffett-log-wrap" style="display:none;margin-top:12px;">
      <div onclick="document.getElementById('buffett-log-body').style.display = document.getElementById('buffett-log-body').style.display==='none' ? 'block' : 'none'"
        style="font-size:11px;color:#7f8c8d;cursor:pointer;user-select:none;padding:4px 0;">
        ▾ Recent screener log
      </div>
      <div id="buffett-log-body" style="display:none;background:#1a1a2e;border-radius:6px;padding:10px 12px;margin-top:4px;max-height:180px;overflow-y:auto;">
        <pre id="buffett-log-pre" style="margin:0;font-size:11px;line-height:1.6;white-space:pre-wrap;word-break:break-all;"></pre>
      </div>
    </div>
  </div>
  </div>

</div>
<div class="generated">Generated {generated_at}</div>
</div><!-- end tab-portfolio -->

<div id="tab-macro" class="dash-tab-content" style="display:none;">
  <div style="max-width:1400px;margin:0 auto;padding:16px 24px;">
    {macro_risk_section}
  </div>
</div>

<div id="tab-glossary" class="dash-tab-content" style="display:none;">
  <div class="gloss-container">{render_glossary()}</div>
</div>

<div id="tab-shadow" class="dash-tab-content" style="display:none;">
  <div style="max-width:960px;margin:0 auto;padding:20px 24px;display:flex;flex-direction:column;gap:18px;">

    <!-- Account summary -->
    <div id="shadow-account-card" style="background:linear-gradient(135deg,#1a2340 0%,#243050 100%);border-radius:10px;padding:18px 22px;box-shadow:0 2px 8px rgba(0,0,0,.12);color:#e2e8f0;">
      <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:14px;">
        <span style="font-size:11px;font-weight:700;letter-spacing:0.08em;color:#8ba4d4;text-transform:uppercase;">Agent Execution Account</span>
        <span style="font-size:10px;background:#2d4a7a;color:#90cdf4;padding:3px 10px;border-radius:12px;font-weight:700;letter-spacing:0.06em;">SHADOW MODE</span>
      </div>
      <div id="shadow-account-body" style="color:#a0aec0;font-size:13px;">Loading…</div>
    </div>

    <!-- Recent intents -->
    <div style="background:#fff;border-radius:10px;padding:18px 22px;box-shadow:0 1px 4px rgba(0,0,0,.07);">
      <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:12px;">
        <h2 style="margin:0;">Recent Intents</h2>
        <button onclick="loadShadowPanel()" style="font-size:11px;padding:4px 12px;background:#ebf8ff;color:#2b6cb0;border:1px solid #bee3f8;border-radius:6px;cursor:pointer;">Refresh</button>
      </div>
      <div id="shadow-intents-body" style="color:#718096;font-size:13px;">Loading…</div>
    </div>

    <!-- Open positions -->
    <div style="background:#fff;border-radius:10px;padding:18px 22px;box-shadow:0 1px 4px rgba(0,0,0,.07);">
      <h2 style="margin-bottom:12px;">Positions</h2>
      <div id="shadow-positions-body" style="color:#718096;font-size:13px;">Loading…</div>
    </div>

    <!-- Recent fills -->
    <div style="background:#fff;border-radius:10px;padding:18px 22px;box-shadow:0 1px 4px rgba(0,0,0,.07);">
      <h2 style="margin-bottom:12px;">Recent Fills</h2>
      <div id="shadow-fills-body" style="color:#718096;font-size:13px;">Loading…</div>
    </div>

    <!-- Runner history (shadow) -->
    <div style="background:#fff;border-radius:10px;padding:18px 22px;box-shadow:0 1px 4px rgba(0,0,0,.07);">
      <h2 style="margin-bottom:12px;">Runner History</h2>
      <div id="shadow-runs-body" style="color:#718096;font-size:13px;">Loading…</div>
    </div>

    <!-- Alpaca paper runner history -->
    <div style="background:#fff;border-radius:10px;padding:18px 22px;box-shadow:0 1px 4px rgba(0,0,0,.07);">
      <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:12px;">
        <div>
          <h2 style="margin:0;">Alpaca Paper Runner History</h2>
          <p style="margin:2px 0 0;font-size:11px;color:#718096;">ENGINE = agent-placed &nbsp;|&nbsp; Broker Obs = total fills returned by broker API &nbsp;|&nbsp; External = fills with no local order</p>
        </div>
        <button onclick="loadAlpacaRuns()" style="font-size:11px;padding:4px 12px;background:#ebf8ff;color:#2b6cb0;border:1px solid #bee3f8;border-radius:6px;cursor:pointer;">Refresh</button>
      </div>
      <div id="alpaca-runs-body" style="color:#718096;font-size:13px;">Loading…</div>
    </div>

  </div>
</div><!-- end tab-shadow -->

<div id="tab-learning" class="dash-tab-content" style="display:none;">
  <div style="max-width:1100px;margin:0 auto;padding:20px 24px;">

    <!-- ── Zone 1: Status Bar ── -->
    <div style="margin-bottom:16px;padding:14px 20px;background:#fff;border-radius:10px;box-shadow:0 1px 4px rgba(0,0,0,.07);">
      <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:10px;">
        <div style="display:flex;align-items:center;gap:8px;">
          <h2 style="margin:0;font-size:16px;font-weight:700;color:#2d3748;">Learning Lab</h2>
          <span style="font-size:11px;color:#a0aec0;font-weight:400;">· read-only</span>
        </div>
        <button id="learning-refresh-btn" onclick="loadLearningPanel(this)" style="font-size:11px;padding:3px 10px;background:#ebf8ff;color:#2b6cb0;border:1px solid #bee3f8;border-radius:6px;cursor:pointer;">Refresh</button>
      </div>
      <div style="display:flex;gap:20px;flex-wrap:wrap;">
        <div>
          <div style="font-size:10px;color:#718096;text-transform:uppercase;letter-spacing:.05em;">System</div>
          <div id="learning-status-watchdog" style="font-size:13px;font-weight:700;color:#718096;">—</div>
        </div>
        <div>
          <div style="font-size:10px;color:#718096;text-transform:uppercase;letter-spacing:.05em;">Lifecycle</div>
          <div id="learning-status-lifecycle" style="font-size:13px;font-weight:700;color:#718096;">—</div>
        </div>
        <div>
          <div style="font-size:10px;color:#718096;text-transform:uppercase;letter-spacing:.05em;">Data Health</div>
          <div id="learning-status-health" style="font-size:13px;font-weight:700;color:#718096;">—</div>
        </div>
        <div>
          <div style="font-size:10px;color:#718096;text-transform:uppercase;letter-spacing:.05em;">Next Maturity</div>
          <div id="learning-status-maturity" style="font-size:13px;font-weight:700;color:#718096;">—</div>
        </div>
        <div>
          <div style="font-size:10px;color:#718096;text-transform:uppercase;letter-spacing:.05em;">Next Training</div>
          <div id="learning-status-next-train" style="font-size:13px;font-weight:700;color:#718096;">—</div>
        </div>
      </div>
    </div>

    <!-- ── Zone 2: Primary Row — Readiness + Active Model ── -->
    <div style="display:grid;grid-template-columns:1fr 1fr;gap:16px;margin-bottom:16px;">
      <div style="background:#fff;border-radius:10px;padding:18px 22px;box-shadow:0 1px 4px rgba(0,0,0,.07);">
        <h3 style="margin:0 0 4px;font-size:14px;font-weight:700;color:#2d3748;">Learning Loop Readiness</h3>
        <p style="margin:0 0 12px;font-size:12px;color:#718096;">Lifecycle state, promotion gates, data health, and evidence maturity.</p>
        <div id="learning-readiness-card" style="color:#718096;font-size:13px;">Loading…</div>
      </div>
      <div style="background:#fff;border-radius:10px;padding:18px 22px;box-shadow:0 1px 4px rgba(0,0,0,.07);">
        <h3 style="margin:0 0 4px;font-size:14px;font-weight:700;color:#2d3748;">Active Challenger Model</h3>
        <p style="margin:0 0 12px;font-size:12px;color:#718096;">PAPER_ACTIVE model and expected alpha uncertainty band — wide bands mean limited confidence.</p>
        <div id="learning-model-card" style="color:#718096;font-size:13px;">Loading…</div>
      </div>
    </div>

    <!-- ── Zone 2.5: Promotion Roadmap ── -->
    <div style="background:#fff;border-radius:10px;padding:18px 22px;box-shadow:0 1px 4px rgba(0,0,0,.07);margin-bottom:16px;">
      <h3 style="margin:0 0 4px;font-size:14px;font-weight:700;color:#2d3748;">Promotion Roadmap</h3>
      <p style="margin:0 0 14px;font-size:12px;color:#718096;">Gate progress and cohort maturity dates required for the model to advance from TRAINED → OBSERVE → PAPER_ACTIVE.</p>
      <div id="learning-roadmap" style="color:#718096;font-size:13px;">Loading…</div>
    </div>

    <!-- ── Zone 3: Champion vs Challenger Portfolio ── -->
    <div style="background:#fff;border-radius:10px;padding:18px 22px;box-shadow:0 1px 4px rgba(0,0,0,.07);margin-bottom:16px;">
      <h3 style="margin:0 0 4px;font-size:14px;font-weight:700;color:#2d3748;">Champion vs Challenger Portfolio</h3>
      <p style="margin:0 0 12px;font-size:12px;color:#718096;">Virtual portfolio comparison — both books use identical execution assumptions. Champion follows the accepted recommendation; Challenger follows the PAPER_ACTIVE model's pick.</p>
      <div id="learning-cc-portfolio" style="color:#718096;font-size:13px;">Loading…</div>
    </div>

    <div style="background:#fff;border-radius:10px;padding:18px 22px;margin-bottom:16px;">
      <h3>Covered Call Learning Lab</h3>
      <p style="font-size:12px;color:#718096;">Decision snapshots, coverage, utility and path outcomes. Daily delta is reconstructed; open paths and unreconciled chains are censored. Low sample sizes remain visible.</p>
      <div id="learning-covered-calls">Loading…</div>
    </div>
    <!-- ── Zone 4: Calibration Evidence (tabbed) ── -->
    <div style="background:#fff;border-radius:10px;padding:18px 22px;box-shadow:0 1px 4px rgba(0,0,0,.07);margin-bottom:16px;">
      <h3 style="margin:0 0 12px;font-size:14px;font-weight:700;color:#2d3748;">Calibration Evidence</h3>
      <div style="display:flex;gap:0;margin-bottom:16px;background:#f1f5f9;border-radius:8px;padding:3px;">
        <button id="lcal-btn-score" onclick="showLCalTab('score')" style="flex:1;padding:7px 8px;font-size:12px;border:0;border-radius:6px;background:#fff;box-shadow:0 1px 3px rgba(0,0,0,.12);cursor:pointer;color:#2b6cb0;font-weight:700;outline:none;">Score</button>
        <button id="lcal-btn-feature" onclick="showLCalTab('feature')" style="flex:1;padding:7px 8px;font-size:12px;border:0;border-radius:6px;background:transparent;box-shadow:none;cursor:pointer;color:#718096;font-weight:500;outline:none;">Features</button>
        <button id="lcal-btn-llm" onclick="showLCalTab('llm')" style="flex:1;padding:7px 8px;font-size:12px;border:0;border-radius:6px;background:transparent;box-shadow:none;cursor:pointer;color:#718096;font-weight:500;outline:none;">LLM Conviction</button>
      </div>
      <div id="lcal-score">
        <p style="margin:0 0 8px;font-size:12px;color:#718096;">Mean 90-day alpha vs SPY by composite score bucket — shows whether higher scores predict better returns.</p>
        <div id="learning-score-cal" style="color:#718096;font-size:13px;">Loading…</div>
      </div>
      <div id="lcal-feature" style="display:none;">
        <p style="margin:0 0 8px;font-size:12px;color:#718096;">Mean 90-day alpha by component score bucket — which Q/V/PF/C/EC dimensions actually predict excess return.</p>
        <div id="learning-feature-attr" style="color:#718096;font-size:13px;">Loading…</div>
      </div>
      <div id="lcal-llm" style="display:none;">
        <p style="margin:0 0 8px;font-size:12px;color:#718096;">Hit rate and mean alpha by LLM conviction stars — reveals systematic over/under-confidence in model selection.</p>
        <div id="learning-llm-cal" style="color:#718096;font-size:13px;">Loading…</div>
      </div>
    </div>

    <!-- ── Zone 5: Data & Pipeline Row ── -->
    <div style="display:grid;grid-template-columns:1fr 1fr;gap:16px;margin-bottom:16px;">
      <div style="background:#fff;border-radius:10px;padding:18px 22px;box-shadow:0 1px 4px rgba(0,0,0,.07);">
        <h3 style="margin:0 0 12px;font-size:14px;font-weight:700;color:#2d3748;">Episode Dataset</h3>
        <div id="learning-overview" style="color:#718096;font-size:13px;">Loading…</div>
      </div>
      <div style="background:#fff;border-radius:10px;padding:18px 22px;box-shadow:0 1px 4px rgba(0,0,0,.07);">
        <h3 style="margin:0 0 4px;font-size:14px;font-weight:700;color:#2d3748;">Experiment Pipeline Status</h3>
        <p style="margin:0 0 12px;font-size:12px;color:#718096;">Integrity record, acceptance milestones, and episode maturity timeline.</p>
        <div id="learning-experiment-status" style="color:#718096;font-size:13px;">Loading…</div>
      </div>
    </div>

    <!-- ── Zone 6: System Watchdog (collapsible) ── -->
    <details style="background:#fff;border-radius:10px;box-shadow:0 1px 4px rgba(0,0,0,.07);margin-bottom:16px;">
      <summary style="padding:14px 22px;font-size:14px;font-weight:700;color:#2d3748;cursor:pointer;list-style:none;display:flex;align-items:center;gap:6px;">
        <span style="font-size:11px;color:#718096;">▶</span> System Watchdog <span style="font-size:11px;color:#a0aec0;font-weight:400;">· alert only</span>
      </summary>
      <div style="padding:0 22px 18px;">
        <div id="system-watchdog-panel" style="font-size:13px;">UNKNOWN · Awaiting operational check</div>
      </div>
    </details>

    <!-- ── Zone 7: Macro Experiment (collapsible) ── -->
    <details style="background:#fff;border-radius:10px;box-shadow:0 1px 4px rgba(0,0,0,.07);margin-bottom:16px;">
      <summary style="padding:14px 22px;font-size:14px;font-weight:700;color:#2d3748;cursor:pointer;list-style:none;display:flex;align-items:center;gap:6px;">
        <span style="font-size:11px;color:#718096;">▶</span> Macro Value Experiment <span style="font-size:11px;color:#a0aec0;font-weight:400;">· observe only</span>
      </summary>
      <div style="padding:0 22px 18px;">
        <div id="macro-experiment-panel" style="font-size:13px;color:#718096;">Loading…</div>
      </div>
    </details>

    <!-- ── Zone 8: Risk Gate Audit (collapsible) ── -->
    <details style="background:#fff;border-radius:10px;box-shadow:0 1px 4px rgba(0,0,0,.07);margin-bottom:16px;">
      <summary style="padding:14px 22px;font-size:14px;font-weight:700;color:#2d3748;cursor:pointer;list-style:none;display:flex;align-items:center;gap:6px;">
        <span style="font-size:11px;color:#718096;">▶</span> Risk Gate Audit <span style="font-size:11px;color:#a0aec0;font-weight:400;">· counterfactual outcomes</span>
      </summary>
      <div style="padding:0 22px 18px;">
        <p style="margin:0 0 8px;font-size:12px;color:#718096;">Outcomes for risk-rejected intents — shows which rules block bad trades vs miss good ones.</p>
        <div id="learning-risk-audit" style="color:#718096;font-size:13px;">Loading…</div>
      </div>
    </details>

    <!-- ── Zone 9: Macro Attribution (exploratory, bottom) ── -->
    <div style="background:#fff;border-radius:10px;padding:18px 22px;box-shadow:0 1px 4px rgba(0,0,0,.07);border-left:3px solid #e2e8f0;margin-bottom:16px;">
      <h3 style="margin:0 0 4px;font-size:14px;font-weight:700;color:#2d3748;">Macro Attribution <span style="font-size:11px;color:#94a3b8;font-weight:400;">· exploratory</span></h3>
      <p style="margin:0 0 10px;font-size:12px;color:#718096;">Does macro context at decision time explain subsequent alpha? Available after ≥60 resolved episodes with macro snapshots. Run <code>venv/bin/python scripts/macro_attribution.py</code> to update.</p>
      <div id="macro-attribution-stub" style="font-size:12px;color:#94a3b8;padding:8px 0;">
        {macro_attr_html}
      </div>
    </div>

  </div>
</div><!-- end tab-learning -->

<div id="tab-decisions" class="dash-tab-content" style="display:none;">
  <div style="max-width:900px;margin:0 auto;padding:20px 24px;display:flex;flex-direction:column;gap:18px;">

    <!-- Portfolio Decision Queue -->
    <div id="dq-section" style="background:linear-gradient(135deg,#1a2340 0%,#243050 100%);border-radius:10px;padding:18px 22px;box-shadow:0 2px 8px rgba(0,0,0,.12);color:#e2e8f0;">
      <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:14px;">
        <div>
          <span style="font-size:11px;font-weight:700;letter-spacing:0.08em;color:#8ba4d4;text-transform:uppercase;">Portfolio Decision Queue</span>
          <span id="dq-header-count" style="margin-left:8px;font-size:11px;color:#718096;"></span>
        </div>
        <div style="display:flex;align-items:center;gap:8px;">
          <span id="agent-status-badge" style="font-size:11px;"></span>
          <button onclick="loadDecisionQueue()" style="font-size:11px;padding:3px 9px;background:rgba(255,255,255,0.07);border:1px solid rgba(255,255,255,0.15);border-radius:5px;cursor:pointer;color:#8ba4d4;">↻</button>
        </div>
      </div>
      <div id="dq-cards"></div>
      <div id="dq-no-action" style="display:none;font-size:11px;color:#718096;text-align:center;padding:8px 0 2px;border-top:1px solid rgba(255,255,255,0.07);margin-top:10px;"></div>
    </div>

    <!-- Decision Journal -->
    <div id="dj-section" style="background:#fff;border:1px solid #e2e8f0;border-radius:10px;padding:18px 22px;box-shadow:0 1px 4px rgba(0,0,0,.06);">
      <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:14px;">
        <div>
          <span style="font-size:12px;font-weight:700;letter-spacing:0.07em;color:#2d3748;text-transform:uppercase;">Decision Journal</span>
          <span id="dj-summary-line" style="margin-left:10px;font-size:11px;color:#718096;"></span>
        </div>
        <button onclick="loadDecisionJournal()" style="font-size:11px;padding:3px 9px;background:#f7f8fa;border:1px solid #dde;border-radius:5px;cursor:pointer;color:#555;">↻</button>
      </div>
      <div id="dj-summary-strip" style="display:flex;gap:10px;flex-wrap:wrap;margin-bottom:14px;"></div>
      <div id="dj-alpha-stats" style="display:none;margin-bottom:14px;"></div>
      <div id="dj-table-wrap"></div>
    </div>

    <!-- Investor Model (collapsible) -->
    <div class="card" id="im-section">
      <div style="display:flex;align-items:center;justify-content:space-between;cursor:pointer;user-select:none;" onclick="toggleInvestorModel()">
        <span style="font-size:12px;font-weight:700;letter-spacing:0.07em;color:#2d3748;text-transform:uppercase;">🧠 Investor Model</span>
        <span id="im-toggle-icon" style="font-size:12px;color:#718096;">&#9656; expand</span>
      </div>
      <div id="im-body" style="display:none;margin-top:14px;">
        <div style="font-size:13px;color:#718096;margin-bottom:16px;">Your inferred investment preferences — based on decisions you have made. Confirm, correct, or suppress each one.</div>
        <div id="im-prefs-wrap"></div>
        <div id="im-rules-wrap" style="margin-top:32px;"></div>
      </div>
    </div>

    <!-- Candidate Comparison -->
    <div class="card" id="candidate-comparison-card" style="display:none;">
      <h2 style="display:flex;align-items:center;justify-content:space-between;margin-bottom:4px;">
        Candidate Comparison
        <button onclick="loadCandidateComparison()" style="font-size:11px;padding:4px 10px;background:#f4f6f9;border:1px solid #dde;border-radius:5px;cursor:pointer;color:#555;">↻</button>
      </h2>
      <div style="font-size:11px;color:#718096;margin-bottom:12px;">Relative ranking across active candidates — click any column to sort.</div>
      <div id="candidate-comparison-wrap">
        <div style="font-size:12px;color:#a0aec0;text-align:center;padding:20px;">Loading…</div>
      </div>
      <div id="candidate-comparison-rec" style="display:none;margin-top:14px;padding:12px 14px;background:#f0f6ff;border:1px solid #bee3f8;border-radius:8px;">
      </div>
    </div>

    <!-- Candidate Universe -->
    <div class="card" id="candidate-card">
      <h2 style="display:flex;align-items:center;justify-content:space-between;margin-bottom:12px;">
        Candidate Universe
        <button onclick="loadCandidates()" style="font-size:11px;padding:4px 10px;background:#f4f6f9;border:1px solid #dde;border-radius:5px;cursor:pointer;color:#555;">↻</button>
      </h2>
      <div id="candidate-table-wrap">
        <div style="font-size:12px;color:#a0aec0;text-align:center;padding:20px;">Loading…</div>
      </div>
    </div>

  </div>
</div>

<footer id="dash-footer">
  <a href="#" onclick="showDashTab('glossary');return false;">📖 Glossary</a>
  &nbsp;&middot;&nbsp; Investment Dashboard
</footer>

<script>
const D = {chart_data};
function checkPortfolioValuation() {{
  if (expirePortfolioValuation(D, Date.now())) {{
    renderGoalsCard();
    if (_divData) renderDividendTable();
  }}
}}
document.addEventListener('DOMContentLoaded', checkPortfolioValuation);
document.addEventListener('DOMContentLoaded', renderGoalsCard);
document.addEventListener('visibilitychange', checkPortfolioValuation);
setInterval(checkPortfolioValuation, 10000);
async function updateLivePortfolioValuation() {{
  if (await pullPortfolioValuation(D)) {{
    renderGoalsCard();
    if (_divData) renderDividendTable();
  }}
  checkPortfolioValuation();
}}
document.addEventListener('DOMContentLoaded', updateLivePortfolioValuation);
document.addEventListener('visibilitychange', updateLivePortfolioValuation);
setInterval(updateLivePortfolioValuation, 60000);
const DQ_TOTAL_POSITIONS = {len(today_holdings)};

// Cumulative return chart — with timeframe controls
let _cumChart = null;

// Pre-build transaction lookup: date string → [{{type,ticker,shares,price}}]
const _txnByDate = {{}};
for (const t of (D.txns || [])) {{
  if (!_txnByDate[t.date]) _txnByDate[t.date] = [];
  _txnByDate[t.date].push(t);
}}

function _cumFilterData(tf) {{
  const allDates = D.dates;
  if (!allDates || !allDates.length) return {{ labels: [], portCum: [], spyCum: [], buyData: [], sellData: [] }};
  const last = new Date(allDates[allDates.length - 1]);
  let cutoff = null;
  if (tf === "1M") {{ cutoff = new Date(last); cutoff.setMonth(cutoff.getMonth() - 1); }}
  else if (tf === "3M") {{ cutoff = new Date(last); cutoff.setMonth(cutoff.getMonth() - 3); }}
  else if (tf === "6M") {{ cutoff = new Date(last); cutoff.setMonth(cutoff.getMonth() - 6); }}
  else if (tf === "YTD") {{ cutoff = new Date(last.getFullYear(), 0, 1); }}
  else if (tf === "1Y") {{ cutoff = new Date(last); cutoff.setFullYear(cutoff.getFullYear() - 1); }}
  const idxStart = cutoff ? allDates.findIndex(d => new Date(d) >= cutoff) : 0;
  // Re-base cumulative returns to 0 at the start of the window
  const portSlice = (D.portCum || []).slice(idxStart);
  const spySlice  = (D.spyCum  || []).slice(idxStart);
  const portBase  = portSlice[0] ?? 0;
  const spyBase   = spySlice[0]  ?? 0;
  const labels    = allDates.slice(idxStart);
  const portCum   = portSlice.map(v => Math.round(((100 + v) / (100 + portBase) - 1) * 1000000) / 10000);
  const spyCum    = spySlice.map(v  => Math.round(((100 + v) / (100 + spyBase) - 1) * 1000000) / 10000);
  // Transaction markers — sparse arrays aligned to portCum for the window
  const buyData  = labels.map((d, i) => {{ const ts = _txnByDate[d]; return ts?.some(t => t.type==='buy')  ? portCum[i] : null; }});
  const sellData = labels.map((d, i) => {{ const ts = _txnByDate[d]; return ts?.some(t => t.type==='sell') ? portCum[i] : null; }});
  return {{ labels, portCum, spyCum, buyData, sellData }};
}}
function buildCumChart(tf) {{
  const {{ labels, portCum, spyCum, buyData, sellData }} = _cumFilterData(tf);
  if (_cumChart) {{ _cumChart.destroy(); }}
  _cumChart = new Chart(document.getElementById("cumChart"), {{
    type: "line",
    data: {{
      labels,
      datasets: [
        {{
          label: "Portfolio",
          data: portCum,
          borderColor: "#4A90D9",
          backgroundColor: "rgba(74,144,217,0.08)",
          fill: true,
          tension: 0.3,
          pointRadius: 1,
          borderWidth: 2,
        }},
        {{
          label: "SPY",
          data: spyCum,
          borderColor: "#e67e22",
          backgroundColor: "transparent",
          tension: 0.3,
          pointRadius: 1,
          borderWidth: 1.5,
          borderDash: [5,3],
        }},
        {{
          label: "Buy",
          data: buyData,
          showLine: false,
          pointStyle: "triangle",
          pointRadius: 7,
          pointHoverRadius: 10,
          pointRotation: 0,
          backgroundColor: "rgba(39,174,96,0.9)",
          borderColor: "#27ae60",
          borderWidth: 1.5,
        }},
        {{
          label: "Sell",
          data: sellData,
          showLine: false,
          pointStyle: "triangle",
          pointRadius: 7,
          pointHoverRadius: 10,
          pointRotation: 180,
          backgroundColor: "rgba(231,76,60,0.9)",
          borderColor: "#e74c3c",
          borderWidth: 1.5,
        }}
      ]
    }},
    options: {{
      responsive: true,
      interaction: {{ mode: "index", intersect: false }},
      plugins: {{
        legend: {{ position: "top", labels: {{ font: {{ size: 11 }}, boxWidth: 12, usePointStyle: true }} }},
        tooltip: {{
          filter: item => item.raw !== null,
          callbacks: {{
            label: ctx => {{
              if (ctx.dataset.label === "Buy" || ctx.dataset.label === "Sell") {{
                const isBuy = ctx.dataset.label === "Buy";
                const txns  = (_txnByDate[ctx.label] || []).filter(t => t.type === (isBuy ? "buy" : "sell"));
                return txns.map(t => `${{isBuy ? "▲ Buy" : "▼ Sell"}} ${{t.ticker}}: ${{t.shares % 1 ? t.shares.toFixed(3) : t.shares}} sh @ $${{t.price.toFixed(2)}}`);
              }}
              return `${{ctx.dataset.label}}: ${{ctx.parsed.y.toFixed(2)}}%`;
            }}
          }}
        }}
      }},
      scales: {{
        y: {{
          ticks: {{ callback: v => v.toFixed(1) + "%" }},
          grid: {{ color: "#f0f0f0" }}
        }},
        x: {{ grid: {{ display: false }}, ticks: {{ maxTicksLimit: 8 }} }}
      }}
    }}
  }});
}}
function setCumTf(btn) {{
  document.querySelectorAll(".cum-tf").forEach(b => {{
    b.style.background = "#f5f6fa"; b.style.color = "#555"; b.style.borderColor = "#dde";
  }});
  btn.style.background = "#1a2340"; btn.style.color = "#fff"; btn.style.borderColor = "#1a2340";
  buildCumChart(btn.dataset.tf);
}}
// default: All (full history)
(function() {{
  const def = document.querySelector('.cum-tf[data-tf="All"]');
  if (def) setCumTf(def);
  else buildCumChart("All");
}})();

// Layer weight over time — with timeframe controls
let _wtChart = null;
function _wtFilterData(tf) {{
  const allDates = D.dates;
  if (!allDates || !allDates.length) return {{ labels: [], datasets: [] }};
  const last = new Date(allDates[allDates.length - 1]);
  let cutoff = null;
  if (tf === "1M") {{ cutoff = new Date(last); cutoff.setMonth(cutoff.getMonth() - 1); }}
  else if (tf === "3M") {{ cutoff = new Date(last); cutoff.setMonth(cutoff.getMonth() - 3); }}
  else if (tf === "6M") {{ cutoff = new Date(last); cutoff.setMonth(cutoff.getMonth() - 6); }}
  else if (tf === "YTD") {{ cutoff = new Date(last.getFullYear(), 0, 1); }}
  else if (tf === "1Y") {{ cutoff = new Date(last); cutoff.setFullYear(cutoff.getFullYear() - 1); }}
  const idxStart = cutoff ? allDates.findIndex(d => new Date(d) >= cutoff) : 0;
  const labels = allDates.slice(idxStart);
  const datasets = (D.layerWeightDatasets || []).map(ds => ({{
    ...ds, data: ds.data.slice(idxStart)
  }}));
  return {{ labels, datasets }};
}}
function buildWeightChart(tf) {{
  const {{ labels, datasets }} = _wtFilterData(tf);
  if (_wtChart) {{ _wtChart.destroy(); }}
  _wtChart = new Chart(document.getElementById("weightChart"), {{
    type: "line",
    data: {{ labels, datasets }},
    options: {{
      responsive: true,
      interaction: {{ mode: "index", intersect: false }},
      plugins: {{ legend: {{ position: "bottom", labels: {{ font: {{ size: 11 }}, boxWidth: 12 }} }} }},
      scales: {{
        y: {{
          ticks: {{ callback: v => v.toFixed(0) + "%" }},
          grid: {{ color: "#f0f0f0" }}
        }},
        x: {{ grid: {{ display: false }}, ticks: {{ maxTicksLimit: 8 }} }}
      }}
    }}
  }});
}}
function setWeightTf(btn) {{
  document.querySelectorAll(".wt-tf").forEach(b => {{
    b.style.background = "#f5f6fa"; b.style.color = "#555"; b.style.borderColor = "#dde";
  }});
  btn.style.background = "#1a2340"; btn.style.color = "#fff"; btn.style.borderColor = "#1a2340";
  buildWeightChart(btn.dataset.tf);
}}
// default: 6M
(function() {{
  const def = document.querySelector('.wt-tf[data-tf="6M"]');
  if (def) setWeightTf(def);
  else buildWeightChart("All");
}})();

// Today's layer bar
new Chart(document.getElementById("layerBar"), {{
  type: "bar",
  data: {{
    labels: D.layerBarLabels,
    datasets: [{{
      label: "Δ % today",
      data: D.layerBarChg,
      backgroundColor: D.layerBarColors,
      borderRadius: 4,
    }}]
  }},
  options: {{
    responsive: true,
    plugins: {{ legend: {{ display: false }} }},
    scales: {{
      y: {{
        ticks: {{ callback: v => v.toFixed(2) + "%" }},
        grid: {{ color: "#f0f0f0" }}
      }},
      x: {{ grid: {{ display: false }} }}
    }}
  }}
}});

// ── Dividends ──────────────────────────────────────────────────────────────
// 2026 MFJ tax brackets (after ~$30k standard deduction)
// qualified = cap gains rate + NIIT; ordinary = marginal rate + NIIT
const TAX_BRACKETS = [
  {{ label: "$150k household",  qualified: 0.15,  niit: 0.000, ordinary: 0.22, magi: 150000 }},
  {{ label: "$300k household",  qualified: 0.15,  niit: 0.038, ordinary: 0.24, magi: 300000 }},
  {{ label: "$500k household",  qualified: 0.15,  niit: 0.038, ordinary: 0.32, magi: 500000 }},
  {{ label: "$750k household",  qualified: 0.20,  niit: 0.038, ordinary: 0.35, magi: 750000 }},
  {{ label: "$1M+ household",   qualified: 0.20,  niit: 0.038, ordinary: 0.37, magi: 1000000 }},
];
let CURRENT_BRACKET = TAX_BRACKETS[2];  // default $500k

function effectiveRate(tax_type) {{
  if (tax_type === "tax_exempt") return 0;
  if (tax_type === "ordinary")   return CURRENT_BRACKET.ordinary + CURRENT_BRACKET.niit;
  return CURRENT_BRACKET.qualified + CURRENT_BRACKET.niit;  // qualified
}}

function taxTypeLabel(tax_type) {{
  if (tax_type === "tax_exempt") return "Tax-Exempt";
  if (tax_type === "ordinary")   return "Ordinary";
  return "Qualified";
}}

// ── Dividend Lookup ───────────────────────────────────────────────────────────
async function lookupDividend() {{
  const ticker  = (document.getElementById("lookup-ticker").value || "").trim().toUpperCase();
  const shares  = parseFloat(document.getElementById("lookup-shares").value) || 0;
  const status  = document.getElementById("lookup-status");
  const results = document.getElementById("lookup-results");

  if (!ticker) {{ status.textContent = "Enter a ticker."; return; }}

  status.textContent = `Fetching ${{ticker}}…`;
  results.innerHTML  = "";

  try {{
    const res  = await fetch(`/api/dividend-lookup?ticker=${{ticker}}&shares=${{shares}}`);
    const d    = await res.json();
    if (!d.ok) {{ status.textContent = d.error || "Not found."; return; }}
    status.textContent = "";

    if (!d.annual_rate) {{
      results.innerHTML = `<p style="color:#888;font-size:13px;">
        <b>${{d.ticker}}</b> (${{d.name}}) — no dividend history found. Current price: $${{d.price?.toFixed(2) ?? "—"}}</p>`;
      return;
    }}

    const rate      = effectiveRate(d.tax_type || "qualified");
    const typeLabel = taxTypeLabel(d.tax_type || "qualified");
    const ratePct   = (rate * 100).toFixed(1) + "%";
    const tax       = d.annual_income ? d.annual_income * rate : null;
    const net       = d.annual_income ? d.annual_income * (1 - rate) : null;
    const fmt       = v => v != null ? "$" + v.toLocaleString("en-US", {{minimumFractionDigits:2, maximumFractionDigits:2}}) : "—";

    // Portfolio comparison
    const portAnnual = _divData
      ? _divData.results.reduce((s,r) => s + (r.annual_income||0), 0) : 0;
    const portNet    = _divData
      ? _divData.results.reduce((s,r) => s + (r.annual_income||0)*(1-effectiveRate(r.tax_type||"qualified")), 0) : 0;
    const newAnnual  = portAnnual + (d.annual_income || 0);
    const newNet     = portNet    + (net || 0);

    const exInfo = d.ex_div_date
      ? `${{d.ex_div_date}}${{d.days_to_ex != null ? ` (${{d.days_to_ex >= 0 ? d.days_to_ex+"d away" : Math.abs(d.days_to_ex)+"d ago"}})` : ""}}`
      : "—";
    const taxColor = d.tax_type === "tax_exempt" ? "#27ae60"
                   : d.tax_type === "ordinary"   ? "#c8102e" : "#555";

    results.innerHTML = `
      <div style="background:#f8fafc;border:1.5px solid #dde;border-radius:8px;padding:16px 20px;">
        <div style="font-size:14px;font-weight:700;margin-bottom:10px;color:#1a2340;">
          ${{d.ticker}} &nbsp;<span style="font-weight:400;color:#7f8c8d;font-size:12px;">${{d.name}}</span>
          <span style="float:right;font-size:12px;color:#555;">$${{d.price?.toFixed(2)}} / share</span>
        </div>
        <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;margin-bottom:14px;">
          ${{card("Ex-Div Date", exInfo)}}
          ${{card("Pay Date", d.pay_date || "—")}}
          ${{card("Amount / Share", d.declared_amount ? "$"+d.declared_amount.toFixed(4) : "—")}}
          ${{card("Annual Rate", d.annual_rate ? "$"+d.annual_rate.toFixed(4) : "—")}}
          ${{card("Div Yield", d.div_yield ? d.div_yield.toFixed(2)+"%" : "—")}}
          ${{card("Tax Type", `<span style="color:${{taxColor}}">${{typeLabel}} (${{ratePct}})</span>`)}}
        </div>
        ${{shares > 0 ? `
        <div style="border-top:1px solid #eee;padding-top:12px;margin-top:4px;">
          <div style="font-size:12px;font-weight:700;color:#7f8c8d;text-transform:uppercase;letter-spacing:.05em;margin-bottom:8px;">
            With ${{shares.toLocaleString()}} shares
          </div>
          <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;margin-bottom:14px;">
            ${{card("This Payout", fmt(d.total_payout))}}
            ${{card("Annual Income", fmt(d.annual_income), "#1a2340")}}
            ${{card("Est. Tax", tax ? `-${{(tax).toLocaleString("en-US",{{minimumFractionDigits:2,maximumFractionDigits:2}})}}` : "—", "#e74c3c")}}
            ${{card("Net After-Tax", fmt(net), "#27ae60")}}
          </div>
          <div style="font-size:12px;color:#555;background:#fff;border:1px solid #e8f0fe;border-radius:6px;padding:10px 14px;">
            📊 <b>Portfolio impact:</b>
            Annual income ${{fmt(portAnnual)}} → <b>${{fmt(newAnnual)}}</b> &nbsp;·&nbsp;
            After-tax ${{fmt(portNet)}} → <b style="color:#27ae60;">${{fmt(newNet)}}</b>
          </div>
        </div>` : ""}}
      </div>`;
  }} catch(e) {{
    status.textContent = "Error: " + e.message;
  }}
}}

function card(label, value, color="#2c3e50") {{
  return `<div style="background:#fff;border:1px solid #eee;border-radius:6px;padding:10px 12px;">
    <div style="font-size:10px;color:#aaa;text-transform:uppercase;letter-spacing:.08em;margin-bottom:3px;">${{label}}</div>
    <div style="font-size:13px;font-weight:600;color:${{color}}">${{value}}</div>
  </div>`;
}}

let _divData = null;

let _divStatusFilter = new Set(["upcoming", "payment_due"]);

function _divStatusOf(r) {{
  if (r.declared)    return "upcoming";
  if (r.pay_pending) return "payment_due";
  return "last_known";
}}

function _divChip(key, label, color) {{
  const on = _divStatusFilter.has(key);
  return `<span onclick="_divToggleFilter('${{key}}')"
    style="cursor:pointer;padding:2px 10px;border-radius:10px;font-size:10px;font-weight:600;user-select:none;
           border:1px solid ${{on ? color : '#dde'}};background:${{on ? color + '18' : '#f4f6f9'}};
           color:${{on ? color : '#888'}};">
    ${{label}}</span>`;
}}

function _divToggleFilter(key) {{
  if (_divStatusFilter.has(key)) _divStatusFilter.delete(key);
  else _divStatusFilter.add(key);
  renderDividendTable();
}}

function renderDividendTable() {{
  if (!_divData) return;
  const results = document.getElementById("div-results");
  const b = CURRENT_BRACKET;

  const totalAnnual   = _divData.results.reduce((s, r) => s + (r.annual_income || 0), 0);
  const totalAfterTax = _divData.results.reduce((s, r) => s + (r.annual_income || 0) * (1 - effectiveRate(r.tax_type || "qualified")), 0);
  const totalPort     = D.totalValue;
  document.getElementById("kpi-div-value").textContent =
    "$" + Math.round(totalAfterTax).toLocaleString("en-US");
  document.getElementById("kpi-div-yield").textContent =
    "gross $" + Math.round(totalAnnual).toLocaleString("en-US") +
    (totalPort > 0 ? "  ·  " + (totalAnnual / totalPort * 100).toFixed(2) + "% yield" : "");
  _flashEl("kpi-div-value");

  const filterBar = `
    <div style="display:flex;gap:6px;align-items:center;flex-wrap:wrap;margin-bottom:10px;
                padding:7px 12px;background:#f8fafc;border:1px solid #e8edf4;border-radius:8px;">
      <span style="font-size:10px;color:#aaa;font-weight:600;text-transform:uppercase;letter-spacing:.04em;">Show</span>
      ${{_divChip("upcoming",    "Upcoming",    "#1a6e38")}}
      ${{_divChip("payment_due", "Payment Due", "#1a56b0")}}
      ${{_divChip("last_known",  "Last Known",  "#888")}}
      <span style="margin-left:auto;font-size:11px;color:#aaa;" id="div-filter-count"></span>
    </div>`;

  const filtered = _divData.results.filter(r => _divStatusFilter.has(_divStatusOf(r)));

  const rows = filtered.map(r => {{
    const taxType   = r.tax_type || "qualified";
    const rate      = effectiveRate(taxType);
    const typeLabel = taxTypeLabel(taxType);
    const ratePct   = (rate * 100).toFixed(1) + "%";
    const typeColor = taxType === "tax_exempt" ? "#27ae60"
                    : taxType === "ordinary"   ? "#c8102e"
                    : "#555";
    const annualTax = r.annual_income ? r.annual_income * rate : null;
    const netIncome = r.annual_income ? r.annual_income * (1 - rate) : null;

    const badge = r.declared
      ? `<span style="background:#e8f8ee;color:#1a6e38;border:1px solid #a8e0b8;border-radius:4px;padding:1px 7px;font-size:10px;font-weight:700;">UPCOMING</span>`
      : r.pay_pending
        ? `<span style="background:#e8f0fe;color:#1a56b0;border:1px solid #a8c4f5;border-radius:4px;padding:1px 7px;font-size:10px;font-weight:700;">PAYMENT DUE</span>`
        : `<span style="background:#f4f6f9;color:#888;border:1px solid #dde;border-radius:4px;padding:1px 7px;font-size:10px;">LAST KNOWN</span>`;
    const exDiv  = r.ex_div_date || "—";
    const payDay = r.pay_date ? (r.pay_date_estimated ? "~" + r.pay_date : r.pay_date) : "—";
    const amount = r.declared_amount ? "$" + r.declared_amount.toFixed(4) : "—";
    const total  = r.total_payout  ? "$" + r.total_payout.toLocaleString("en-US", {{minimumFractionDigits:2, maximumFractionDigits:2}}) : "—";
    const income = r.annual_income ? "$" + r.annual_income.toLocaleString("en-US", {{minimumFractionDigits:2, maximumFractionDigits:2}}) : "—";
    const taxStr = taxType === "tax_exempt"
      ? `<span style="color:#27ae60;font-size:11px;">Federal Exempt</span>`
      : annualTax
        ? `<span style="color:#e74c3c;">-${{annualTax.toLocaleString("en-US",{{minimumFractionDigits:2,maximumFractionDigits:2}})}}</span>
           <br><span style="font-size:10px;color:${{typeColor}};">${{typeLabel}} ${{ratePct}}</span>`
        : "—";
    const netStr = netIncome
      ? `<b style="color:#27ae60;">${{netIncome.toLocaleString("en-US",{{minimumFractionDigits:2,maximumFractionDigits:2}})}}</b>`
      : taxType === "tax_exempt" ? `<b style="color:#27ae60;">${{income}}</b>` : "—";
    const yld = r.div_yield     ? r.div_yield.toFixed(2) + "%" : "—";
    const yoc = r.yield_on_cost ? r.yield_on_cost.toFixed(2) + "%" : "—";
    const daysTag = r.days_to_ex !== null && r.days_to_ex >= 0
      ? `<span style="color:${{r.days_to_ex <= 14 ? '#c8102e' : r.days_to_ex <= 30 ? '#e67e22' : '#27ae60'}};font-weight:600;">${{r.days_to_ex}}d away</span>`
      : r.days_to_ex !== null
        ? `<span style="color:#aaa;font-size:11px;">${{Math.abs(r.days_to_ex)}}d ago</span>`
        : "";
    return `<tr style="border-bottom:1px solid #f2f4f7;">
      <td style="padding:8px 10px;font-weight:600;">${{r.ticker}}</td>
      <td style="padding:8px 10px;">${{badge}}</td>
      <td style="padding:8px 10px;">${{exDiv}} ${{daysTag}}</td>
      <td style="padding:8px 10px;">${{payDay}}</td>
      <td style="padding:8px 10px;font-weight:600;">${{amount}}</td>
      <td style="padding:8px 10px;">${{total}}</td>
      <td style="padding:8px 10px;">${{income}}</td>
      <td style="padding:8px 10px;">${{taxStr}}</td>
      <td style="padding:8px 10px;">${{netStr}}</td>
      <td style="padding:8px 10px;">${{yld}}</td>
      <td style="padding:8px 10px;color:#888;">${{yoc}}</td>
    </tr>`;
  }}).join("");

  const qRate = ((b.qualified + b.niit) * 100).toFixed(1);
  const oRate = ((b.ordinary  + b.niit) * 100).toFixed(1);

  const noRows = filtered.length === 0
    ? `<tr><td colspan="11" style="padding:16px;text-align:center;color:#aaa;font-size:12px;">No dividends match the selected filters.</td></tr>` : "";

  results.innerHTML = filterBar + `
    <div style="overflow-x:auto;margin-top:4px;">
    <table style="width:100%;border-collapse:collapse;font-size:13px;">
      <thead id="div-thead"><tr style="background:#f4f6f9;">
        <th style="padding:7px 10px;text-align:left;font-size:11px;color:#7f8c8d;text-transform:uppercase;">Ticker</th>
        <th style="padding:7px 10px;text-align:left;font-size:11px;color:#7f8c8d;text-transform:uppercase;">Status</th>
        <th style="padding:7px 10px;text-align:left;font-size:11px;color:#7f8c8d;text-transform:uppercase;">Ex-Div Date</th>
        <th style="padding:7px 10px;text-align:left;font-size:11px;color:#7f8c8d;text-transform:uppercase;">Pay Date</th>
        <th style="padding:7px 10px;text-align:left;font-size:11px;color:#7f8c8d;text-transform:uppercase;">Amount/Share</th>
        <th style="padding:7px 10px;text-align:left;font-size:11px;color:#7f8c8d;text-transform:uppercase;">This Payout</th>
        <th style="padding:7px 10px;text-align:left;font-size:11px;color:#7f8c8d;text-transform:uppercase;">Annual Income</th>
        <th style="padding:7px 10px;text-align:left;font-size:11px;color:#7f8c8d;text-transform:uppercase;">Est. Tax</th>
        <th style="padding:7px 10px;text-align:left;font-size:11px;color:#7f8c8d;text-transform:uppercase;">Net After-Tax</th>
        <th style="padding:7px 10px;text-align:left;font-size:11px;color:#7f8c8d;text-transform:uppercase;">Yield</th>
        <th style="padding:7px 10px;text-align:left;font-size:11px;color:#7f8c8d;text-transform:uppercase;">Yield on Cost</th>
      </tr></thead>
      <tbody>${{rows}}${{noRows}}</tbody>
    </table>
    </div>
    <p style="font-size:11px;color:#aaa;margin-top:8px;">
      Tax basis: MFJ ${{b.label.replace(" household","")}} — Qualified ${{qRate}}% (cap gains + NIIT), Ordinary ${{oRate}}% (marginal + NIIT), Municipal = federal exempt.
      As of ${{_divData.as_of}}.
    </p>`;

  const countEl = document.getElementById("div-filter-count");
  if (countEl) countEl.textContent = filtered.length === _divData.results.length
    ? `${{_divData.results.length}} holdings`
    : `${{filtered.length}} of ${{_divData.results.length}} holdings`;
}}

async function loadDividends() {{
  const status = document.getElementById("div-status");
  status.textContent = "Loading dividend data…";
  document.getElementById("div-results").innerHTML = "";
  try {{
    const res  = await fetch("/api/dividends");
    const data = await res.json();
    if (!data.ok) {{ status.textContent = "Error: " + data.error; return; }}
    _divData = data;
    status.textContent = "";
    renderDividendTable();
    renderGoalsCard();
  }} catch(e) {{
    status.textContent = "Error: " + e.message;
  }}
}}

function _flashEl(id) {{
  const el = document.getElementById(id);
  if (!el) return;
  el.style.transition = "background 0.1s";
  el.style.background = "#fffbe6";
  setTimeout(() => {{ el.style.background = ""; }}, 600);
}}

function onTaxBracketChange(sel) {{
  CURRENT_BRACKET = TAX_BRACKETS[sel.value];
  renderDividendTable();
  renderGoalsCard();
  if (typeof loadDividendTimeline === "function") loadDividendTimeline();
}}

// ── Investment Goals card ──────────────────────────────────────────────────
function renderGoalsCard() {{
  // ── Dividend goal ──
  const GOAL_MONTHLY    = 2500;
  const GOAL_PORT       = 2000000;
  const GOAL_YEAR       = 2036;
  const CUR_YEAR        = new Date().getFullYear();
  const YEARS_LEFT      = Math.max(1, GOAL_YEAR - CUR_YEAR);
  const DIV_TAX_RATE = CURRENT_BRACKET.qualified + CURRENT_BRACKET.niit;

  const totalAnnual = _divData
    ? _divData.results.reduce((s, r) => s + (r.annual_income || 0) * (1 - effectiveRate(r.tax_type || "qualified")), 0) : 0;
  const totalGross  = _divData
    ? _divData.results.reduce((s, r) => s + (r.annual_income || 0), 0) : 0;
  const monthly     = totalGross / 12;
  const monthlyNet  = totalAnnual / 12;
  const pct         = Math.min(100, totalGross > 0 ? (monthly / GOAL_MONTHLY * 100) : 0);
  const gap         = GOAL_MONTHLY - monthly;
  const reqCagr     = totalGross > 0
    ? (Math.pow(GOAL_MONTHLY / monthly, 1 / YEARS_LEFT) - 1) * 100 : null;

  // ── Portfolio value goal ──
  const portDisplay = portfolioValueForDisplay(D);
  const portAvailable = portDisplay.value !== null;
  const portVal     = portAvailable ? portDisplay.value : 0;
  const portPct     = Math.min(100, portVal > 0 ? portVal / GOAL_PORT * 100 : 0);
  const portGap     = GOAL_PORT - portVal;
  const portCagr    = portVal > 0 ? (Math.pow(GOAL_PORT / portVal, 1 / YEARS_LEFT) - 1) * 100 : null;

  const fmt$ = v => "$" + v.toLocaleString("en-US", {{minimumFractionDigits:0, maximumFractionDigits:0}});
  const fmtM = v => "$" + v.toLocaleString("en-US", {{minimumFractionDigits:0, maximumFractionDigits:0}}) + "/mo";

  const mEl = document.getElementById("goal-div-monthly");
  if (mEl) mEl.textContent = fmtM(monthly);
  const nEl = document.getElementById("goal-div-net");
  if (nEl) {{ nEl.textContent = `after tax (${{(DIV_TAX_RATE*100).toFixed(1)}}% avg): ${{fmtM(monthlyNet)}}`; _flashEl("goal-div-net"); }}
  const bEl = document.getElementById("goal-div-bar");
  if (bEl) bEl.style.width = pct + "%";
  const pEl = document.getElementById("goal-div-pct");
  if (pEl) {{ pEl.textContent = pct.toFixed(1) + "% of $2,500/mo target"; pEl.style.color = pct >= 80 ? "#27ae60" : pct >= 40 ? "#e67e22" : "#e74c3c"; }}
  const gEl = document.getElementById("goal-div-gap");
  if (gEl) gEl.textContent = gap > 0 ? `Gap: ${{fmtM(gap)}} · ${{YEARS_LEFT}} yrs to ${{GOAL_YEAR}}` : `✓ Target reached!`;
  const cEl = document.getElementById("goal-div-cagr");
  if (cEl) cEl.textContent = reqCagr != null
    ? `Required div CAGR (div growth + DRIP + new capital): ${{reqCagr.toFixed(1)}}%/yr`
    : "No dividend data yet";

  // ── Portfolio Value Goal DOM updates ──
  const pvEl = document.getElementById("goal-port-value");
  if (pvEl) pvEl.textContent = portAvailable ? fmt$(portVal) : "—";
  const basisEl = document.getElementById("goal-port-basis");
  if (basisEl) basisEl.textContent = portDisplay.basis === 'PARTIAL'
    ? 'partial net estimate · '+D.valuation.priced_count+'/'+D.valuation.open_count+' calls priced'
    : portDisplay.basis === 'GROSS'
    ? 'stock value · option adjustment incomplete' : 'current · tracked net estimate';
  const pbEl = document.getElementById("goal-port-bar");
  if (pbEl) pbEl.style.width = portPct + "%";
  const ppEl = document.getElementById("goal-port-pct");
  if (ppEl) {{
    ppEl.textContent = portAvailable ? portPct.toFixed(1) + "% of $2M target" : "Portfolio value unavailable";
    ppEl.style.color = portPct >= 50 ? "#27ae60" : "#2980b9";
  }}
  const pcEl = document.getElementById("goal-port-cagr");
  if (pcEl) pcEl.textContent = portCagr != null
    ? `Required CAGR: ${{portCagr.toFixed(1)}}%/yr · ${{fmt$(portGap)}} still needed`
    : (portAvailable ? "Positive portfolio value needed for CAGR" : "Waiting for stock valuation");

  // Quarterly targets with recommendations
  const today        = new Date();
  const Q_END_MONTH  = [2, 5, 8, 11];
  const Q_END_DAY    = [31, 30, 30, 31];
  const Q_NAMES      = ["Q1","Q2","Q3","Q4"];
  const curQ         = Math.floor(today.getMonth() / 3);
  const rate         = reqCagr != null ? reqCagr / 100 : 0;
  const portYield    = (totalAnnual > 0 && D.totalValue > 0) ? totalAnnual / D.totalValue : 0;

  const msEl = document.getElementById("goal-div-milestones");
  if (msEl && reqCagr != null && monthly > 0) {{

    let yr = today.getFullYear();
    let q  = curQ;
    let rows = "";

    const pRate = portCagr != null ? portCagr / 100 : null;

    for (let i = 0; i < 8; i++) {{
      const endDate    = new Date(yr, Q_END_MONTH[q], Q_END_DAY[q]);
      const yearsAhead = (endDate - today) / (365.25 * 86400000);
      const label      = `${{Q_NAMES[q]}} ${{yr}}`;
      const isCurrent  = (i === 0);
      const isPast     = yearsAhead < 0;

      // Dividend targets
      const divTarget  = monthly * Math.pow(1 + rate, Math.max(0, yearsAhead));
      const divGap     = divTarget - monthly;
      const divOnTrack = divGap < 1;

      // Portfolio value targets
      const portTarget    = pRate != null ? portVal * Math.pow(1 + pRate, Math.max(0, yearsAhead)) : 0;
      const portQGap      = portTarget - portVal;
      const portQOnTrack  = portQGap < 500;   // within $500 counts as on track

      // Dividend status badge
      let divBadge;
      if (isCurrent) {{
        divBadge = divOnTrack
          ? `<span style="background:#eafaf1;color:#1e8449;border:1px solid #a9dfbf;border-radius:10px;padding:1px 7px;font-size:10px;font-weight:600;">✓ On track</span>`
          : `<span style="background:#fef9e7;color:#9a6700;border:1px solid #f9e79f;border-radius:10px;padding:1px 7px;font-size:10px;font-weight:600;">⚠ ${{fmtM(divGap)}} behind</span>`;
      }} else if (isPast) {{
        divBadge = divOnTrack ? `<span style="color:#27ae60;font-size:10px;">✓</span>` : `<span style="color:#e67e22;font-size:10px;">⚠</span>`;
      }} else {{
        divBadge = "";
      }}

      // Portfolio status badge
      let portBadge;
      if (pRate == null) {{
        portBadge = '<span style="color:#888;font-size:10px;">Valuation unavailable</span>';
      }} else if (isCurrent) {{
        portBadge = portQOnTrack
          ? `<span style="background:#dbeafe;color:#1d4ed8;border:1px solid #bfdbfe;border-radius:10px;padding:1px 7px;font-size:10px;font-weight:600;">✓ On track</span>`
          : `<span style="background:#fef9e7;color:#9a6700;border:1px solid #f9e79f;border-radius:10px;padding:1px 7px;font-size:10px;font-weight:600;">⚠ ${{fmt$(portQGap)}} behind</span>`;
      }} else if (isPast) {{
        portBadge = portQOnTrack ? `<span style="color:#2980b9;font-size:10px;">✓</span>` : `<span style="color:#e67e22;font-size:10px;">⚠</span>`;
      }} else {{
        portBadge = "";
      }}

      // Dividend recommendation
      let divRec = "";
      if (!divOnTrack && portYield > 0) {{
        const capitalNeeded = portYield > 0 ? (divGap * 12) / portYield : 0;
        divRec = `<span style="font-size:10px;color:#aaa;"> · deploy ~${{fmt$(capitalNeeded)}} at ${{(portYield*100).toFixed(1)}}% yield</span>`;
      }}

      const rowBg  = isCurrent ? "background:#f4f3ff;border-radius:6px;" : "";
      const fw     = isCurrent ? "600" : "400";
      const tcol   = isCurrent ? "#1a2340" : (isPast ? "#888" : "#555");
      const dotCol = isCurrent ? "#6c3fc5" : (divOnTrack && portQOnTrack ? "#27ae60" : (isPast ? "#e67e22" : "#ddd"));
      const dot    = `<span style="display:inline-block;width:8px;height:8px;border-radius:50%;background:${{dotCol}};flex-shrink:0;margin-top:4px;"></span>`;

      rows += `<div style="display:flex;gap:10px;align-items:flex-start;padding:5px 6px;${{rowBg}}margin-bottom:2px;">
        ${{dot}}
        <div style="flex:1;min-width:0;">
          <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
            <span style="font-weight:${{fw}};color:${{tcol}};font-size:11px;min-width:58px;">${{label}}</span>
            <span style="font-size:10px;color:#aaa;font-weight:400;">Div:</span>
            <span style="font-weight:${{fw}};color:${{tcol}};font-size:11px;">${{fmtM(divTarget)}}</span>
            ${{divBadge}}
            <span style="font-size:10px;color:#aaa;margin-left:4px;">Port:</span>
            <span style="font-weight:${{fw}};color:${{tcol}};font-size:11px;">${{pRate != null ? fmt$(portTarget) : '—'}}</span>
            ${{portBadge}}
          </div>
          ${{!divOnTrack ? `<div style="font-size:10px;color:#aaa;margin-top:2px;padding-left:0;">→ Need +${{fmtM(divGap)}}${{divRec}}</div>` : ""}}
        </div>
      </div>`;

      q++;
      if (q > 3) {{ q = 0; yr++; }}
    }}

    msEl.innerHTML = `
      <div style="font-size:10px;color:#aaa;text-transform:uppercase;letter-spacing:.04em;margin-bottom:8px;border-top:1px solid #e8f5e9;padding-top:10px;">
        Quarterly Targets &nbsp;·&nbsp; Div ${{reqCagr.toFixed(1)}}% CAGR &nbsp;·&nbsp; Port ${{portCagr != null ? portCagr.toFixed(1)+"%" : "—"}} CAGR &nbsp;·&nbsp; yield ${{portYield > 0 ? (portYield*100).toFixed(2)+"%" : "—"}}
      </div>
      ${{rows}}`;
  }}

  // ── Layer Allocation vs Target ──
  const lw      = D.layerWeightsByNum || {{}};
  const targets = D.layerTargets     || {{}};
  const total   = D.grossStockValue  || 0;

  const ALLOC_META = {{
    1: {{ name: "L1 Structural Ballast",  color: D.layerColorsByNum[1] }},
    2: {{ name: "L2 Cash-Flow Engines",   color: D.layerColorsByNum[2] }},
    3: {{ name: "L3 Compounders",         color: D.layerColorsByNum[3] }},
    4: {{ name: "L4 Convexity",           color: D.layerColorsByNum[4], band: "10–15% band" }},
    5: {{ name: "L5 Shock Absorbers",     color: D.layerColorsByNum[5] }},
  }};

  const allocEl = document.getElementById("goal-layer-alloc");
  if (allocEl) {{
    const rows = [1,2,3,4,5].map(n => {{
      const actual = (lw[n] || {{}}).weight || 0;
      const target = targets[n] || 0;
      const drift  = actual - target;
      const m      = ALLOC_META[n];

      const driftColor = Math.abs(drift) <= 2 ? "#27ae60" : drift > 0 ? "#e67e22" : "#2980b9";
      const driftIcon  = Math.abs(drift) <= 2 ? "✓" : drift > 0 ? "▲" : "▼";
      const driftStr   = Math.abs(drift) < 0.05 ? "on target" : `${{drift > 0 ? "+" : ""}}${{drift.toFixed(1)}}pp`;

      const barPct    = Math.min(100, (actual / 50) * 100).toFixed(1);
      const targetPct = Math.min(100, (target / 50) * 100).toFixed(1);
      const bandTag   = m.band ? `<span style="font-size:9px;color:#aaa;"> (${{m.band}})</span>` : "";

      return `
      <div style="margin-bottom:${{n < 5 ? "10px" : "0"}};">
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:3px;">
          <div style="display:flex;align-items:center;gap:5px;">
            <span style="width:7px;height:7px;border-radius:50%;background:${{m.color}};display:inline-block;flex-shrink:0;"></span>
            <span style="font-weight:600;color:#1a2340;">${{m.name}}</span>${{bandTag}}
          </div>
          <div style="display:flex;align-items:center;gap:6px;font-size:10px;white-space:nowrap;">
            <span style="color:#1a2340;font-weight:700;">${{actual.toFixed(1)}}%</span>
            <span style="color:#bbb;">/ ${{target}}%</span>
            <span style="color:${{driftColor}};font-weight:600;">${{driftIcon}} ${{driftStr}}</span>
          </div>
        </div>
        <div style="position:relative;height:6px;background:#f0f2f5;border-radius:3px;">
          <div style="position:absolute;left:0;top:0;bottom:0;width:${{barPct}}%;background:${{m.color}};border-radius:3px;opacity:0.8;transition:width .5s;"></div>
          <div style="position:absolute;left:${{targetPct}}%;top:-2px;bottom:-2px;width:2px;background:#1a2340;border-radius:1px;opacity:0.35;"></div>
        </div>
      </div>`;
    }}).join("");

    allocEl.innerHTML = rows || `<div style="color:#aaa;">No portfolio data</div>`;
  }}
}}


// Auto-load dividends on page open
window.addEventListener("load", loadDividends);

// ── Dividend Timeline Chart ─────────────────────────────────────────────────
let divTimelineChartInst = null;

async function loadDividendTimeline() {{
  const status = document.getElementById("div-timeline-status");
  const canvas = document.getElementById("divTimelineChart");
  try {{
    const res  = await fetch("/api/dividend-timeline");
    const data = await res.json();
    if (!data.ok) {{ status.textContent = "Error loading timeline."; return; }}

    status.textContent = "";
    canvas.style.display = "block";

    const labels = data.months.map(m => {{
      const [y, mo] = m.split("-");
      return new Date(+y, +mo - 1, 1).toLocaleDateString("en-US", {{month:"short", year:"2-digit"}});
    }});

    const idx    = data.this_month_idx;
    const recvd  = data.received.map((v, i) => i <= idx ? v : null);
    const expctd = data.expected.map((v, i) => i >= idx ? v : null);

    // Cumulative gross total
    const combined = data.months.map((_, i) => (data.received[i] || 0) + (data.expected[i] || 0));
    let running = 0;
    const cumulative = combined.map(v => {{ running += v; return Math.round(running * 100) / 100; }});

    // Cumulative after-tax using current bracket's qualified rate (conservative avg)
    const netRate = CURRENT_BRACKET.qualified + CURRENT_BRACKET.niit;
    let runningNet = 0;
    const cumulativeNet = combined.map(v => {{
      runningNet += v * (1 - netRate);
      return Math.round(runningNet * 100) / 100;
    }});

    if (divTimelineChartInst) divTimelineChartInst.destroy();
    divTimelineChartInst = new Chart(canvas, {{
      type: "bar",
      data: {{
        labels,
        datasets: [
          {{
            label: "Received",
            data:  recvd,
            backgroundColor: "rgba(74,144,217,0.75)",
            borderColor:     "#4A90D9",
            borderWidth: 1,
            borderRadius: 3,
            yAxisID: "y",
          }},
          {{
            label: "Expected",
            data:  expctd,
            backgroundColor: "rgba(80,200,120,0.55)",
            borderColor:     "#50C878",
            borderWidth: 1,
            borderRadius: 3,
            yAxisID: "y",
          }},
          {{
            type: "line",
            label: "Cumulative (gross)",
            data:  cumulative,
            borderColor:     "#9B59B6",
            backgroundColor: "rgba(155,89,182,0.08)",
            borderWidth: 2,
            pointRadius: 2,
            tension: 0.3,
            fill: false,
            yAxisID: "y2",
          }},
          {{
            type: "line",
            label: "Cumulative (after-tax)",
            data:  cumulativeNet,
            borderColor:     "#E67E22",
            backgroundColor: "rgba(230,126,34,0.06)",
            borderWidth: 2,
            pointRadius: 2,
            tension: 0.3,
            fill: false,
            borderDash: [5, 3],
            yAxisID: "y2",
          }},
        ]
      }},
      options: {{
        responsive: true,
        interaction: {{ mode: "index", intersect: false }},
        plugins: {{
          legend: {{ position: "top", labels: {{ font: {{ size: 11 }}, boxWidth: 12 }} }},
          tooltip: {{
            callbacks: {{
              label: ctx => ` ${{ctx.dataset.label}}: ${{ctx.parsed.y != null ? "$" + ctx.parsed.y.toLocaleString("en-US", {{minimumFractionDigits:2, maximumFractionDigits:2}}) : "—"}}`,
            }}
          }},
        }},
        scales: {{
          y: {{
            beginAtZero: true,
            position: "left",
            ticks: {{ callback: v => "$" + v.toFixed(0) }},
            grid: {{ color: "#f0f0f0" }},
            title: {{ display: true, text: "Monthly", font: {{ size: 10 }}, color: "#aaa" }},
          }},
          y2: {{
            beginAtZero: true,
            position: "right",
            ticks: {{ callback: v => "$" + (v >= 1000 ? (v/1000).toFixed(1) + "k" : v.toFixed(0)) }},
            grid: {{ drawOnChartArea: false }},
            title: {{ display: true, text: "Cumulative", font: {{ size: 10 }}, color: "#9B59B6" }},
          }},
          x: {{ grid: {{ display: false }}, ticks: {{ font: {{ size: 10 }} }} }}
        }}
      }}
    }});
  }} catch(e) {{
    status.textContent = "Error: " + e.message;
  }}
}}

window.addEventListener("load", loadDividendTimeline);

// ── Layer Earnings ──────────────────────────────────────────────────────────
async function loadLayerEarnings() {{
  try {{
    const res  = await fetch("/api/earnings");
    const data = await res.json();
    if (!data.ok) return;

    // For each layer, find the soonest earnings (upcoming preferred, else most recent past)
    const best = {{}};
    for (const item of data.results) {{
      const ln = item.layer_num;
      if (!best[ln]) {{
        best[ln] = item;
      }} else {{
        // Prefer upcoming over past; among same type, pick nearest
        const currUp  = best[ln].is_upcoming;
        const itemUp  = item.is_upcoming;
        if (itemUp && !currUp) {{
          best[ln] = item;
        }} else if (itemUp === currUp) {{
          if (Math.abs(item.days_to_earn) < Math.abs(best[ln].days_to_earn))
            best[ln] = item;
        }}
      }}
    }}

    // ── layer summary cells ──────────────────────────────────────────────────
    for (const [ln, item] of Object.entries(best)) {{
      const el = document.getElementById("layer-earn-" + ln);
      if (!el) continue;
      el.innerHTML = earnCell(item, true);
    }}

    // ── per-holding cells ────────────────────────────────────────────────────
    for (const item of data.results) {{
      const el = document.getElementById("earn-" + item.ticker);
      if (!el) continue;
      el.innerHTML = earnCell(item, false);
    }}
  }} catch(e) {{}}
}}

function earnCell(item, showTicker) {{
  const d     = new Date(item.earnings_date + "T00:00:00");
  const label = d.toLocaleDateString("en-US", {{ month:"short", day:"numeric" }});
  const days  = item.days_to_earn;
  let color = "#7f8c8d", suffix = "";
  if (item.is_upcoming) {{
    color  = days <= 7 ? "#c8102e" : days <= 21 ? "#e67e22" : "#27ae60";
    suffix = ` <span style="color:${{color}};font-size:11px;">(${{days}}d)</span>`;
  }} else {{
    suffix = ` <span style="color:#bbb;font-size:10px;">(est.)</span>`;
  }}
  const prefix = showTicker ? `<b style="color:#2c3e50;">${{item.ticker}}</b> ` : "";
  return `${{prefix}}<span style="color:${{item.is_upcoming ? color : '#7f8c8d'}};">${{label}}</span>${{suffix}}`;
}}

window.addEventListener("load", loadLayerEarnings);

// ── Tax Lot Tracker ───────────────────────────────────────────────────────
let _allLots = {{}};      // {{ ticker: [lot, ...] }}
let _lotsModalTicker = null;
let _lotsModalPrice  = null;

async function loadAllLots() {{
  try {{
    const res  = await fetch("/api/lots");
    const data = await res.json();
    if (!data.ok) return;
    _allLots = {{}};
    for (const lot of data.lots) {{
      if (!_allLots[lot.ticker]) _allLots[lot.ticker] = [];
      _allLots[lot.ticker].push(lot);
    }}
    renderAllStltBadges();
  }} catch(e) {{}}
}}

function renderAllStltBadges() {{
  const today = new Date();
  today.setHours(0,0,0,0);
  for (const [ticker, lots] of Object.entries(_allLots)) {{
    const el = document.getElementById("stlt-" + ticker);
    if (!el || !lots.length) continue;
    const hasST = lots.some(l => (today - new Date(l.purchase_date + "T00:00:00")) / 86400000 <= 365);
    const hasLT = lots.some(l => (today - new Date(l.purchase_date + "T00:00:00")) / 86400000 > 365);
    const stCount = lots.filter(l => (today - new Date(l.purchase_date + "T00:00:00")) / 86400000 <= 365).length;
    if (hasST && hasLT) {{
      el.innerHTML = `<span class="holding-tax-badge holding-tax-badge--mixed"
        title="Mixed holding: ${{stCount}} short-term lot${{stCount!==1?'s':''}} — click Lots for details">⚠ MIXED</span>`;
    }} else if (hasST) {{
      el.innerHTML = `<span class="holding-tax-badge holding-tax-badge--st" title="Short-term lots">ST</span>`;
    }} else {{
      el.innerHTML = `<span class="holding-tax-badge holding-tax-badge--lt" title="Long-term lots">LT</span>`;
    }}
  }}
}}

function openLotsModal(ticker, currentPrice) {{
  _lotsModalTicker = ticker;
  _lotsModalPrice  = currentPrice;
  document.getElementById("lots-modal-title").textContent = ticker + " — Tax Lots";
  document.getElementById("lot-notes").value = "";
  document.getElementById("lot-status").textContent = "";
  document.getElementById("sell-shares").value = "";
  document.getElementById("sell-price").value  = "";
  document.getElementById("sell-date").value   = "";
  document.getElementById("sell-notes").value  = "";
  document.getElementById("sell-status").textContent = "";
  document.getElementById("fifo-preview-wrap").innerHTML = "";
  renderLotsModal();
  renderSellHistory(ticker);
  document.getElementById("lots-modal-overlay").style.display = "flex";
}}

function closeLotsModal() {{
  document.getElementById("lots-modal-overlay").style.display = "none";
  _lotsModalTicker = null;
}}

function closeLots(e) {{
  if (e.target === document.getElementById("lots-modal-overlay")) closeLotsModal();
}}

function renderLotsModal() {{
  const ticker = _lotsModalTicker;
  const price  = _lotsModalPrice;
  const lots   = (_allLots[ticker] || []).slice().sort((a,b) => a.purchase_date.localeCompare(b.purchase_date));
  const today  = new Date(); today.setHours(0,0,0,0);

  const wrap  = document.getElementById("lots-table-wrap");
  const sumEl = document.getElementById("lots-summary");

  if (!lots.length) {{
    wrap.innerHTML = `<p style="color:#888;font-size:13px;">No lots recorded yet. Add your first lot below.</p>`;
    sumEl.style.display = "none";
    document.getElementById("lots-modal-subtitle").textContent = "";
    return;
  }}

  let totalShares = 0, totalCost = 0, totalSTShares = 0, totalLTShares = 0;
  const rows = lots.map(l => {{
    const purchaseDate = new Date(l.purchase_date + "T00:00:00");
    const daysHeld = Math.floor((today - purchaseDate) / 86400000);
    const isLT    = daysHeld > 365;
    const termBadge = isLT
      ? `<span style="background:#f0fff4;color:#27ae60;border:1px solid #ade;border-radius:3px;padding:1px 6px;font-size:10px;font-weight:700;">LT</span>`
      : `<span style="background:#fff0f0;color:#e74c3c;border:1px solid #fcc;border-radius:3px;padding:1px 6px;font-size:10px;font-weight:700;">ST</span>`;
    const lotValue    = l.shares * price;
    const lotCost     = l.shares * l.cost_per_share;
    const lotGain     = lotValue - lotCost;
    const lotGainPct  = lotCost > 0 ? (lotGain / lotCost * 100) : 0;
    const gainColor   = lotGain >= 0 ? "#27ae60" : "#e74c3c";
    const ltDate      = new Date(purchaseDate); ltDate.setFullYear(ltDate.getFullYear() + 1); ltDate.setDate(ltDate.getDate() + 1);
    const ltDaysLeft  = Math.ceil((ltDate - today) / 86400000);
    const ltStr       = isLT ? "" : `<div style="font-size:10px;color:#aaa;">LT eligible: ${{ltDate.toLocaleDateString("en-US",{{month:"short",day:"numeric",year:"numeric"}})}} (${{ltDaysLeft}}d)</div>`;

    totalShares += l.shares;
    totalCost   += lotCost;
    if (isLT) totalLTShares += l.shares; else totalSTShares += l.shares;

    return `<tr style="border-bottom:1px solid #f2f4f7;">
      <td style="padding:7px 10px;">${{l.purchase_date}}</td>
      <td style="padding:7px 10px;">${{l.shares.toLocaleString("en-US",{{minimumFractionDigits:0,maximumFractionDigits:4}})}}</td>
      <td style="padding:7px 10px;">$${{l.cost_per_share.toFixed(2)}}</td>
      <td style="padding:7px 10px;">$${{lotCost.toLocaleString("en-US",{{minimumFractionDigits:2,maximumFractionDigits:2}})}}</td>
      <td style="padding:7px 10px;color:#555;">${{daysHeld}}d ${{termBadge}}</td>
      <td style="padding:7px 10px;">${{ltStr}}
        <span style="font-weight:600;color:${{gainColor}};">${{lotGain >= 0 ? "+" : ""}}<span>$${{Math.abs(lotGain).toLocaleString("en-US",{{minimumFractionDigits:2,maximumFractionDigits:2}})}}</span>
        <span style="font-size:11px;color:${{gainColor}};"> (${{lotGainPct >= 0 ? "+" : ""}}${{lotGainPct.toFixed(1)}}%)</span>
      </td>
      <td style="padding:7px 10px;color:#aaa;font-size:11px;">${{l.notes || ""}}</td>
      <td style="padding:7px 10px;">
        <button onclick="deleteLot(${{l.id}})" style="font-size:10px;padding:2px 8px;background:#fff0f0;border:1px solid #fcc;border-radius:4px;cursor:pointer;color:#e74c3c;">✕</button>
      </td>
    </tr>`;
  }}).join("");

  wrap.innerHTML = `
    <div style="overflow-x:auto;">
    <table style="width:100%;border-collapse:collapse;font-size:13px;">
      <thead><tr style="background:#f4f6f9;">
        <th style="padding:7px 10px;text-align:left;font-size:11px;color:#7f8c8d;text-transform:uppercase;">Purchased</th>
        <th style="padding:7px 10px;text-align:left;font-size:11px;color:#7f8c8d;text-transform:uppercase;">Shares</th>
        <th style="padding:7px 10px;text-align:left;font-size:11px;color:#7f8c8d;text-transform:uppercase;">Cost/Share</th>
        <th style="padding:7px 10px;text-align:left;font-size:11px;color:#7f8c8d;text-transform:uppercase;">Total Cost</th>
        <th style="padding:7px 10px;text-align:left;font-size:11px;color:#7f8c8d;text-transform:uppercase;">Held / Term</th>
        <th style="padding:7px 10px;text-align:left;font-size:11px;color:#7f8c8d;text-transform:uppercase;">Unrealized G/L</th>
        <th style="padding:7px 10px;text-align:left;font-size:11px;color:#7f8c8d;text-transform:uppercase;">Notes</th>
        <th></th>
      </tr></thead>
      <tbody>${{rows}}</tbody>
    </table></div>`;

  const wavgCost = totalShares > 0 ? totalCost / totalShares : 0;
  const totalGain = totalShares * price - totalCost;
  const totalGainPct = totalCost > 0 ? totalGain / totalCost * 100 : 0;
  const gainColor = totalGain >= 0 ? "#27ae60" : "#e74c3c";
  sumEl.style.display = "flex";
  sumEl.innerHTML = `
    <span>Lots tracked: <b>${{lots.length}}</b></span>
    <span>Shares: <b>${{totalShares.toLocaleString("en-US",{{minimumFractionDigits:0,maximumFractionDigits:4}})}}</b></span>
    <span>Wtd avg cost: <b>$${{wavgCost.toFixed(2)}}</b></span>
    <span>ST: <b style="color:#e74c3c;">${{totalSTShares.toLocaleString("en-US",{{minimumFractionDigits:0,maximumFractionDigits:4}})}}</b> shares</span>
    <span>LT: <b style="color:#27ae60;">${{totalLTShares.toLocaleString("en-US",{{minimumFractionDigits:0,maximumFractionDigits:4}})}}</b> shares</span>
    <span>Total G/L: <b style="color:${{gainColor}};">${{totalGain >= 0 ? "+" : ""}}$${{Math.abs(totalGain).toLocaleString("en-US",{{minimumFractionDigits:2,maximumFractionDigits:2}})}} (${{totalGainPct >= 0 ? "+" : ""}}${{totalGainPct.toFixed(1)}}%)</b></span>`;

  document.getElementById("lots-modal-subtitle").textContent =
    `Current price: $${{price?.toFixed(2)}} · ${{totalSTShares > 0 && totalLTShares > 0 ? "Mixed ST/LT" : totalSTShares > 0 ? "All short-term" : "All long-term"}}`;
}}

async function addLot() {{
  const ticker = _lotsModalTicker;
  if (!ticker) return;
  const status = document.getElementById("lot-status");
  const body   = {{
    ticker,
    shares:         parseFloat(document.getElementById("lot-shares").value),
    cost_per_share: parseFloat(document.getElementById("lot-cost").value),
    purchase_date:  document.getElementById("lot-date").value,
    notes:          document.getElementById("lot-notes").value,
  }};
  if (!body.shares || !body.cost_per_share || !body.purchase_date) {{
    status.textContent = "⚠ Date, shares, and cost are required.";
    return;
  }}
  status.textContent = "Saving…";
  try {{
    const res  = await fetch("/api/lots", {{
      method: "POST", headers: {{"Content-Type":"application/json"}},
      body: JSON.stringify(body),
    }});
    const data = await res.json();
    if (!data.ok) {{ status.textContent = "Error: " + data.error; return; }}
    status.textContent = "✓ Added";
    document.getElementById("lot-shares").value = "";
    document.getElementById("lot-cost").value   = "";
    document.getElementById("lot-date").value   = "";
    document.getElementById("lot-notes").value  = "";
    setTimeout(() => {{ status.textContent = ""; }}, 1500);
    // Refresh local cache
    if (!_allLots[ticker]) _allLots[ticker] = [];
    _allLots[ticker].push({{id: data.id, ticker, ...body}});
    renderLotsModal();
    renderAllStltBadges();
  }} catch(e) {{ status.textContent = "Error: " + e.message; }}
}}

async function deleteLot(id) {{
  if (!confirm("Remove this lot?")) return;
  try {{
    const res  = await fetch(`/api/lots/${{id}}`, {{ method: "DELETE" }});
    const data = await res.json();
    if (!data.ok) {{ alert("Error: " + data.error); return; }}
    const ticker = _lotsModalTicker;
    if (ticker && _allLots[ticker]) {{
      _allLots[ticker] = _allLots[ticker].filter(l => l.id !== id);
    }}
    renderLotsModal();
    renderAllStltBadges();
  }} catch(e) {{ alert("Error: " + e.message); }}
}}

window.addEventListener("load", loadAllLots);

// ── Add Position ──────────────────────────────────────────────────────────
async function addHolding() {{
  const statusEl  = document.getElementById("add-pos-status");
  const ticker    = (document.getElementById("add-pos-ticker").value || "").trim().toUpperCase();
  const shares    = parseFloat(document.getElementById("add-pos-shares").value);
  const avg_cost  = parseFloat(document.getElementById("add-pos-cost").value);
  const layer_num = parseInt(document.getElementById("add-pos-layer").value);

  if (!ticker)         {{ statusEl.textContent = "⚠ Enter a ticker."; return; }}
  if (!(shares > 0))   {{ statusEl.textContent = "⚠ Shares must be > 0."; return; }}
  if (!(avg_cost > 0)) {{ statusEl.textContent = "⚠ Avg cost must be > 0."; return; }}

  statusEl.textContent = "Saving and fetching price…";
  try {{
    const res  = await fetch("/api/holdings", {{
      method:  "POST",
      headers: {{"Content-Type": "application/json"}},
      body:    JSON.stringify({{ ticker, shares, avg_cost, layer_num }}),
    }});
    const data = await res.json();
    if (!data.ok) {{
      statusEl.textContent = "Error: " + data.error;
      return;
    }}
    const priceNote = data.price
      ? ` · current price $$${{data.price.toFixed(2)}} · position value $$${{data.value?.toFixed(2)}}`
      : " · price will update on next newsletter run";
    statusEl.innerHTML = `<span style="color:#27ae60;">✓ ${{data.ticker}} added to ${{data.layer}}${{priceNote}}. Reloading…</span>`;
    setTimeout(() => window.location.reload(), 1200);
  }} catch(e) {{
    statusEl.textContent = "Error: " + e.message;
  }}
}}

// ── FIFO Sell Tracker ────────────────────────────────────────────────────
let _allSells = {{}};   // {{ ticker: [sell, ...] }}

async function loadAllSells() {{
  try {{
    const res  = await fetch("/api/sells");
    const data = await res.json();
    if (!data.ok) return;
    _allSells = {{}};
    for (const s of data.sells) {{
      if (!_allSells[s.ticker]) _allSells[s.ticker] = [];
      _allSells[s.ticker].push(s);
    }}
  }} catch(e) {{}}
}}

function _fifoPreviewCalc(lots, sharesToSell, sellPrice, sellDate) {{
  const sorted = [...lots].sort((a, b) =>
    a.purchase_date < b.purchase_date ? -1 : a.purchase_date > b.purchase_date ? 1 : a.id - b.id
  );
  const sellDt    = new Date(sellDate + "T00:00:00");
  let   remaining = sharesToSell;
  const allocs    = [];
  for (const lot of sorted) {{
    if (remaining <= 0.0001) break;
    const purchaseDt  = new Date(lot.purchase_date + "T00:00:00");
    const daysHeld    = Math.floor((sellDt - purchaseDt) / 86400000);
    const term        = daysHeld > 365 ? "LT" : "ST";
    const sharesUsed  = Math.min(lot.shares, remaining);
    const costBasis   = sharesUsed * lot.cost_per_share;
    const proceeds    = sharesUsed * sellPrice;
    allocs.push({{ lot_id: lot.id, purchase_date: lot.purchase_date,
      cost_per_share: lot.cost_per_share, shares: sharesUsed, days_held: daysHeld,
      term, cost_basis: costBasis, proceeds, gain: proceeds - costBasis }});
    remaining -= sharesUsed;
  }}
  if (remaining > 0.0001) return {{ error: `Only ${{sharesToSell - remaining}} shares in lots — cannot sell ${{sharesToSell}}` }};
  return {{ allocs }};
}}

function showFifoPreview() {{
  const ticker    = _lotsModalTicker;
  const lots      = _allLots[ticker] || [];
  const wrap      = document.getElementById("fifo-preview-wrap");
  const status    = document.getElementById("sell-status");
  const shares    = parseFloat(document.getElementById("sell-shares").value);
  const price     = parseFloat(document.getElementById("sell-price").value);
  const date      = document.getElementById("sell-date").value;

  status.textContent = "";
  if (!shares || !price || !date) {{ status.textContent = "⚠ Date, shares, and price are required."; return; }}

  const result = _fifoPreviewCalc(lots, shares, price, date);
  if (result.error) {{ wrap.innerHTML = `<p style="color:#e74c3c;font-size:13px;">${{result.error}}</p>`; return; }}

  const {{allocs}} = result;
  const totalGain = allocs.reduce((s, a) => s + a.gain, 0);
  const stGain    = allocs.filter(a => a.term === "ST").reduce((s, a) => s + a.gain, 0);
  const ltGain    = allocs.filter(a => a.term === "LT").reduce((s, a) => s + a.gain, 0);
  const gainColor = totalGain >= 0 ? "#27ae60" : "#e74c3c";

  const rows = allocs.map(a => {{
    const gc = a.gain >= 0 ? "#27ae60" : "#e74c3c";
    const badge = a.term === "LT"
      ? `<span style="background:#f0fff4;color:#27ae60;border:1px solid #ade;border-radius:3px;padding:1px 5px;font-size:10px;font-weight:700;">LT</span>`
      : `<span style="background:#fff0f0;color:#e74c3c;border:1px solid #fcc;border-radius:3px;padding:1px 5px;font-size:10px;font-weight:700;">ST</span>`;
    return `<tr style="border-bottom:1px solid #f5f5f5;">
      <td style="padding:5px 8px;">${{a.purchase_date}}</td>
      <td style="padding:5px 8px;">${{a.shares.toLocaleString("en-US",{{minimumFractionDigits:0,maximumFractionDigits:4}})}}</td>
      <td style="padding:5px 8px;">$${{a.cost_per_share.toFixed(2)}}</td>
      <td style="padding:5px 8px;">$${{a.cost_basis.toLocaleString("en-US",{{minimumFractionDigits:2,maximumFractionDigits:2}})}}</td>
      <td style="padding:5px 8px;">$${{a.proceeds.toLocaleString("en-US",{{minimumFractionDigits:2,maximumFractionDigits:2}})}}</td>
      <td style="padding:5px 8px;font-weight:600;color:${{gc}};">${{a.gain>=0?"+":""}}$${{Math.abs(a.gain).toLocaleString("en-US",{{minimumFractionDigits:2,maximumFractionDigits:2}})}}</td>
      <td style="padding:5px 8px;">${{badge}} ${{a.days_held}}d</td>
    </tr>`;
  }}).join("");

  wrap.innerHTML = `
    <div style="background:#fffbf0;border:1px solid #f0d080;border-radius:8px;padding:14px;">
      <div style="font-size:11px;font-weight:700;color:#7f8c8d;text-transform:uppercase;margin-bottom:8px;">FIFO Lot Allocation Preview</div>
      <div style="overflow-x:auto;">
      <table style="width:100%;border-collapse:collapse;font-size:12px;">
        <thead><tr style="background:#f9f3e0;">
          <th style="padding:5px 8px;text-align:left;color:#888;font-size:10px;text-transform:uppercase;">Lot Date</th>
          <th style="padding:5px 8px;text-align:left;color:#888;font-size:10px;text-transform:uppercase;">Shares</th>
          <th style="padding:5px 8px;text-align:left;color:#888;font-size:10px;text-transform:uppercase;">Cost/Share</th>
          <th style="padding:5px 8px;text-align:left;color:#888;font-size:10px;text-transform:uppercase;">Cost Basis</th>
          <th style="padding:5px 8px;text-align:left;color:#888;font-size:10px;text-transform:uppercase;">Proceeds</th>
          <th style="padding:5px 8px;text-align:left;color:#888;font-size:10px;text-transform:uppercase;">Gain / Loss</th>
          <th style="padding:5px 8px;text-align:left;color:#888;font-size:10px;text-transform:uppercase;">Term</th>
        </tr></thead>
        <tbody>${{rows}}</tbody>
      </table></div>
      <div style="margin-top:10px;padding-top:8px;border-top:1px solid #e8d88a;display:flex;gap:20px;flex-wrap:wrap;font-size:12px;">
        <span>Proceeds: <b>$${{(shares*price).toLocaleString("en-US",{{minimumFractionDigits:2,maximumFractionDigits:2}})}}</b></span>
        <span>ST Gain: <b style="color:${{stGain>=0?"#27ae60":"#e74c3c"}}">${{stGain>=0?"+":""}}$${{Math.abs(stGain).toFixed(2)}}</b></span>
        <span>LT Gain: <b style="color:${{ltGain>=0?"#27ae60":"#e74c3c"}}">${{ltGain>=0?"+":""}}$${{Math.abs(ltGain).toFixed(2)}}</b></span>
        <span>Total G/L: <b style="color:${{gainColor}}">${{totalGain>=0?"+":""}}$${{Math.abs(totalGain).toFixed(2)}}</b></span>
      </div>
      <button onclick="confirmSell()" style="margin-top:12px;padding:7px 20px;background:#c0392b;color:#fff;border:none;border-radius:6px;font-size:13px;font-weight:600;cursor:pointer;">Confirm Sale</button>
      <span style="margin-left:8px;font-size:11px;color:#aaa;">This will reduce/remove the oldest lots and record the sale.</span>
    </div>`;
}}

async function confirmSell() {{
  const ticker = _lotsModalTicker;
  const status = document.getElementById("sell-status");
  const body   = {{
    ticker,
    shares_sold: parseFloat(document.getElementById("sell-shares").value),
    sell_price:  parseFloat(document.getElementById("sell-price").value),
    sell_date:   document.getElementById("sell-date").value,
    notes:       document.getElementById("sell-notes").value,
  }};
  status.textContent = "Recording…";
  try {{
    const res  = await fetch("/api/sells", {{
      method: "POST", headers: {{"Content-Type":"application/json"}},
      body: JSON.stringify(body),
    }});
    const data = await res.json();
    if (!data.ok) {{ status.textContent = "Error: " + data.error; return; }}
    status.textContent = "✓ Sale recorded";
    document.getElementById("sell-shares").value = "";
    document.getElementById("sell-price").value  = "";
    document.getElementById("sell-date").value   = "";
    document.getElementById("sell-notes").value  = "";
    document.getElementById("fifo-preview-wrap").innerHTML = "";
    setTimeout(() => {{ status.textContent = ""; }}, 2000);
    // Refresh lot cache from server (lots may have been mutated)
    await loadAllLots();
    await loadAllSells();
    renderLotsModal();
    renderSellHistory(ticker);
    renderAllStltBadges();
    renderRealizedGains();
  }} catch(e) {{ status.textContent = "Error: " + e.message; }}
}}

function renderSellHistory(ticker) {{
  const wrap  = document.getElementById("sell-history-wrap");
  const sells = (_allSells[ticker] || []).slice().sort((a,b) => b.sell_date.localeCompare(a.sell_date));
  if (!sells.length) {{
    wrap.innerHTML = `<span style="font-size:13px;color:#aaa;">No sales recorded.</span>`;
    return;
  }}
  const rows = sells.map(s => {{
    const gc = s.realized_gain >= 0 ? "#27ae60" : "#e74c3c";
    const detail = (s.fifo_detail || []).map(a => {{
      const badge = a.term === "LT"
        ? `<span style="background:#f0fff4;color:#27ae60;border:1px solid #ade;border-radius:3px;padding:0 4px;font-size:9px;font-weight:700;">LT</span>`
        : `<span style="background:#fff0f0;color:#e74c3c;border:1px solid #fcc;border-radius:3px;padding:0 4px;font-size:9px;font-weight:700;">ST</span>`;
      const gc2 = a.gain >= 0 ? "#27ae60" : "#e74c3c";
      return `${{a.shares}} sh @ $${{a.cost_per_share?.toFixed(2)}} (${{a.purchase_date}}) ${{badge}} <span style="color:${{gc2}}">${{a.gain>=0?"+":""}}$${{Math.abs(a.gain||0).toFixed(2)}}</span>`;
    }}).join("<br>");
    return `<tr style="border-bottom:1px solid #f5f5f5;vertical-align:top;">
      <td style="padding:6px 8px;white-space:nowrap;">${{s.sell_date}}</td>
      <td style="padding:6px 8px;">${{s.shares_sold}}</td>
      <td style="padding:6px 8px;">$${{s.sell_price?.toFixed(2)}}</td>
      <td style="padding:6px 8px;font-weight:600;color:${{gc}};">${{s.realized_gain>=0?"+":""}}$${{Math.abs(s.realized_gain||0).toFixed(2)}}</td>
      <td style="padding:6px 8px;color:#e74c3c;">${{s.st_gain!==0?(s.st_gain>=0?"+":"")+"$"+Math.abs(s.st_gain||0).toFixed(2):"—"}}</td>
      <td style="padding:6px 8px;color:#27ae60;">${{s.lt_gain!==0?(s.lt_gain>=0?"+":"")+"$"+Math.abs(s.lt_gain||0).toFixed(2):"—"}}</td>
      <td style="padding:6px 8px;font-size:11px;color:#888;line-height:1.6;">${{detail}}</td>
      <td style="padding:6px 8px;"><button onclick="undoSell(${{s.id}})" style="font-size:10px;padding:2px 8px;background:#fff0f0;border:1px solid #fcc;border-radius:4px;cursor:pointer;color:#e74c3c;">Undo</button></td>
    </tr>`;
  }}).join("");
  wrap.innerHTML = `<div style="overflow-x:auto;"><table style="width:100%;border-collapse:collapse;font-size:12px;">
    <thead><tr style="background:#f4f6f9;">
      <th style="padding:5px 8px;text-align:left;font-size:10px;color:#888;text-transform:uppercase;">Date</th>
      <th style="padding:5px 8px;text-align:left;font-size:10px;color:#888;text-transform:uppercase;">Shares</th>
      <th style="padding:5px 8px;text-align:left;font-size:10px;color:#888;text-transform:uppercase;">Price</th>
      <th style="padding:5px 8px;text-align:left;font-size:10px;color:#888;text-transform:uppercase;">Total G/L</th>
      <th style="padding:5px 8px;text-align:left;font-size:10px;color:#888;text-transform:uppercase;">ST</th>
      <th style="padding:5px 8px;text-align:left;font-size:10px;color:#888;text-transform:uppercase;">LT</th>
      <th style="padding:5px 8px;text-align:left;font-size:10px;color:#888;text-transform:uppercase;">Lot Detail</th>
      <th></th>
    </tr></thead>
    <tbody>${{rows}}</tbody>
  </table></div>`;
}}

async function undoSell(id) {{
  if (!confirm("Undo this sale? Lots will be restored.")) return;
  try {{
    const res  = await fetch(`/api/sells/${{id}}`, {{ method: "DELETE" }});
    const data = await res.json();
    if (!data.ok) {{ alert("Error: " + data.error); return; }}
    const ticker = _lotsModalTicker;
    if (ticker && _allSells[ticker]) {{
      _allSells[ticker] = _allSells[ticker].filter(s => s.id !== id);
    }}
    await loadAllLots();
    await loadAllSells();
    renderLotsModal();
    renderSellHistory(ticker);
    renderAllStltBadges();
    renderRealizedGains();
  }} catch(e) {{ alert("Error: " + e.message); }}
}}

window.addEventListener("load", loadAllSells);

// ── Realized Gains & Tax Estimate ────────────────────────────────────────
function _fmtGain(v) {{
  const abs = Math.abs(v).toLocaleString("en-US", {{minimumFractionDigits:2, maximumFractionDigits:2}});
  return (v >= 0 ? "+" : "−") + "$" + abs;
}}
function _gainColor(v) {{ return v >= 0 ? "#27ae60" : "#e74c3c"; }}

function renderRealizedGains() {{
  const yearFilter = document.getElementById("gains-year-filter")?.value || "cur";
  const curYear    = new Date().getFullYear().toString();
  const stRate      = parseFloat(document.getElementById("tax-st-rate")?.value  || 35) / 100;
  const ltRate      = parseFloat(document.getElementById("tax-lt-rate")?.value  || 20) / 100;
  const niitChecked = document.getElementById("tax-niit")?.checked;
  const niit        = niitChecked ? 0.038 : 0;  // flat rate for per-row estimates

  // Save rates to localStorage
  try {{
    localStorage.setItem("tax_st_rate", document.getElementById("tax-st-rate").value);
    localStorage.setItem("tax_lt_rate", document.getElementById("tax-lt-rate").value);
    localStorage.setItem("tax_niit",    document.getElementById("tax-niit").checked ? "1" : "0");
  }} catch(e) {{}}

  // Flatten all sells and filter by year
  let sells = Object.values(_allSells).flat();
  if (yearFilter === "cur") {{
    sells = sells.filter(s => s.sell_date?.startsWith(curYear));
  }}
  sells = sells.slice().sort((a,b) => b.sell_date.localeCompare(a.sell_date));

  const stockSTGain = sells.reduce((s, x) => s + (x.st_gain || 0), 0);
  let ltGain      = sells.reduce((s, x) => s + (x.lt_gain || 0), 0);
  const stockTotal  = sells.reduce((s, x) => s + (x.realized_gain || 0), 0);

  // Matched assignment proceeds follow delivered FIFO shares.
  const yearCCClosed = _allCCPositions.filter(p =>
    p.status !== "open" && p.net_premium != null &&
    (yearFilter === "all" || p.closed_date?.startsWith(curYear))
  );
  const ccNetTotal = yearCCClosed.reduce((s, p) => s + (p.tax_st ?? p.net_premium ?? 0), 0);
  const ccLong = yearCCClosed.reduce((s,p) => s + (p.tax_lt || 0), 0);
  ltGain += ccLong;

  // Prior YTD gains not yet entered as individual transactions (all ST until validated)
  const PRIOR_ST_2026 = 5288.53;
  const priorST = (yearFilter === "cur" && String(curYear) === "2026") ? PRIOR_ST_2026 : 0;

  // Combined totals
  const stGain    = stockSTGain + ccNetTotal + priorST;
  const totalGain = stockTotal  + ccNetTotal + ccLong + priorST;
  const hasData   = sells.length > 0 || yearCCClosed.length > 0 || priorST > 0;

  // Aggregate NIIT uses IRS lesser-of formula: 3.8% × min(NII, max(0, MAGI − $250k threshold))
  const NIIT_THRESHOLD = 250000;
  const nii          = Math.max(0, stGain) + Math.max(0, ltGain);
  const niitBase     = niitChecked ? Math.min(nii, Math.max(0, (CURRENT_BRACKET.magi || 0) - NIIT_THRESHOLD)) : 0;
  const niitEffRate  = nii > 0 && niitBase > 0 ? (niitBase / nii) * 0.038 : 0;
  const stTax  = Math.max(0, stGain) * (stRate + niitEffRate);
  const ltTax  = Math.max(0, ltGain) * (ltRate + niitEffRate);
  const totTax = stTax + ltTax;

  // Update top KPI immediately — must happen before any early returns below
  _updateTaxBillKPI();

  const fmt2 = v => "$" + v.toLocaleString("en-US",{{minimumFractionDigits:2,maximumFractionDigits:2}});

  // KPI updates
  const totalEl = document.getElementById("gains-total");
  if (totalEl) {{
    totalEl.textContent = hasData ? _fmtGain(totalGain) : "—";
    totalEl.style.color = hasData ? _gainColor(totalGain) : "#1a2340";
  }}
  const stEl = document.getElementById("gains-st");
  if (stEl) {{
    stEl.textContent = hasData ? _fmtGain(stGain) : "—";
    stEl.style.color = hasData ? (stGain >= 0 ? "#c0392b" : "#27ae60") : "#e74c3c";
  }}
  const ltEl = document.getElementById("gains-lt");
  if (ltEl) {{
    ltEl.textContent = hasData ? _fmtGain(ltGain) : "—";
    ltEl.style.color = hasData ? (ltGain >= 0 ? "#27ae60" : "#e74c3c") : "#27ae60";
  }}

  // Sub-lines showing breakdown when CC income is present
  const countEl = document.getElementById("gains-txn-count");
  if (countEl) {{
    const parts = [];
    if (sells.length)        parts.push(`${{sells.length}} stock sale${{sells.length!==1?"s":""}}`);
    if (yearCCClosed.length) parts.push(`${{yearCCClosed.length}} CC close${{yearCCClosed.length!==1?"s":""}}`);
    if (priorST > 0)         parts.push(`+${{fmt2(priorST)}} prior ST (unvalidated)`);
    const pending = yearCCClosed.filter(p => p.tax_review);
    if (pending.length) parts.push(pending.length + " pending tax review (losses provisional, unmatched assignments excluded)");
    countEl.textContent = parts.join(" · ");
  }}
  const stSubEl = document.getElementById("gains-st-sub");
  if (stSubEl) {{
    const stParts = [];
    if (sells.length)        stParts.push(`Stock ST: <b>${{_fmtGain(stockSTGain)}}</b>`);
    if (ccNetTotal)          stParts.push(`CC: <b>${{_fmtGain(ccNetTotal)}}</b>`);
    if (priorST > 0)         stParts.push(`Prior ST: <b style="color:#e67e22;">${{fmt2(priorST)}} ⚠</b>`);
    stSubEl.innerHTML = stParts.length > 1 ? stParts.join(" · ") : "Taxed as ordinary income";
  }}

  const estStEl = document.getElementById("tax-est-st");
  if (estStEl) {{ estStEl.textContent = hasData ? fmt2(stTax) : "—"; estStEl.style.color = stTax > 0 ? "#c0392b" : "#888"; }}
  const estLtEl = document.getElementById("tax-est-lt");
  if (estLtEl) {{ estLtEl.textContent = hasData ? fmt2(ltTax) : "—"; estLtEl.style.color = ltTax > 0 ? "#c0392b" : "#888"; }}
  const estTotEl = document.getElementById("tax-est-total");
  if (estTotEl) {{ estTotEl.textContent = hasData ? fmt2(totTax) : "—"; estTotEl.style.color = totTax > 0 ? "#c0392b" : "#888"; }}


}}

function _updateTaxBillKPI() {{
  const now       = new Date();
  const curYear   = now.getFullYear();
  // Show current year while we're in it; once it flips to 2027+ show prior year as final
  const dispYear  = curYear <= 2026 ? curYear : curYear - 1;
  const isPrior   = curYear > dispYear;

  // Use the same rate inputs as renderRealizedGains() so both always agree
  const stRate = parseFloat(document.getElementById("tax-st-rate")?.value  || 35) / 100;
  const ltRate = parseFloat(document.getElementById("tax-lt-rate")?.value  || 20) / 100;
  const niit   = document.getElementById("tax-niit")?.checked ? 0.038 : 0;

  // Sells for display year
  const allSells  = Object.values(_allSells).flat();
  const ySells    = allSells.filter(s => s.sell_date && s.sell_date.startsWith(String(dispYear)));
  const stockST   = ySells.reduce((s, x) => s + (x.st_gain || 0), 0);
  const stockLT   = ySells.reduce((s, x) => s + (x.lt_gain || 0), 0);

  // CC closed positions for display year
  const yCCClosed = _allCCPositions.filter(p =>
    p.status !== "open" && p.net_premium != null &&
    p.closed_date && p.closed_date.startsWith(String(dispYear))
  );
  const ccNet = yCCClosed.reduce((s, p) => s + (p.tax_st ?? p.net_premium ?? 0), 0);

  // Prior unvalidated ST (only applies for 2026 display year)
  const PRIOR_ST_2026 = 5288.53;
  const priorST = dispYear === 2026 ? PRIOR_ST_2026 : 0;

  const stGain  = stockST + ccNet + priorST;
  const ltGain  = stockLT + yCCClosed.reduce((s,p) => s + (p.tax_lt || 0), 0);
  const NIIT_THRESHOLD_KPI = 250000;
  const niiKPI         = Math.max(0, stGain) + Math.max(0, ltGain);
  const niitCheckedKPI = document.getElementById("tax-niit")?.checked;
  const niitBaseKPI    = niitCheckedKPI ? Math.min(niiKPI, Math.max(0, (CURRENT_BRACKET.magi || 0) - NIIT_THRESHOLD_KPI)) : 0;
  const niitEffRateKPI = niiKPI > 0 && niitBaseKPI > 0 ? (niitBaseKPI / niiKPI) * 0.038 : 0;
  const stTax   = Math.max(0, stGain) * (stRate + niitEffRateKPI);
  const ltTax   = Math.max(0, ltGain) * (ltRate + niitEffRateKPI);
  const totTax  = stTax + ltTax;

  _currentYearTax = {{ stGain, ltGain, stTax, ltTax, totTax,
                       stRate: stRate + niitEffRateKPI, ltRate: ltRate + niitEffRateKPI }};

  const fmt = v => "$" + Math.round(v).toLocaleString("en-US");

  const labelEl = document.getElementById("kpi-tax-label");
  const valEl   = document.getElementById("kpi-tax-value");
  const subEl   = document.getElementById("kpi-tax-sub");
  if (!labelEl || !valEl || !subEl) return;

  const reviewCount = yCCClosed.filter(p => p.tax_review).length;
  labelEl.textContent = `Est. ${{dispYear}} Tax Bill`;
  const reviewButton = document.getElementById("review-count");
  if (reviewButton) {{
    reviewButton.hidden = !reviewCount;
    reviewButton.textContent = reviewCount + " to review →";
  }}
  valEl.textContent   = totTax > 0 ? fmt(totTax) : "$0";
  valEl.style.color   = totTax > 0 ? "#c0392b" : "#27ae60";
  subEl.textContent   = totTax > 0 ? `ST ${{fmt(stTax)}} · LT ${{fmt(ltTax)}}` : "No realized gains yet";
}}

function _initTaxRates() {{
  try {{
    const st = localStorage.getItem("tax_st_rate");
    const lt = localStorage.getItem("tax_lt_rate");
    const ni = localStorage.getItem("tax_niit");
    if (st) document.getElementById("tax-st-rate").value = st;
    if (lt) document.getElementById("tax-lt-rate").value = lt;
    if (ni) document.getElementById("tax-niit").checked  = ni === "1";
  }} catch(e) {{}}
}}

window.addEventListener("load", () => {{ _initTaxRates(); renderRealizedGains(); }});

// ── Buffett Screener ──────────────────────────────────────────────────────
let _buffettPollTimer  = null;
let _startupPollCount  = 0;
let _buffettAllWinners = [];
let _bViewMode = "table";
let _bSort    = {{ col: "quality_score", dir: -1 }};
let _bFilters = {{ q: "", exchange: "", layer: 0, risk: "low", valuation: "" }};

// ── Shared helpers (used by table + recommendations) ──────────────────────
const _bFmtVal = v => (v != null && isFinite(v)) ? v.toFixed(1) + "x" : "—";
const _bLnk    = `font-size:10px;padding:1px 5px;border-radius:3px;border:1px solid #dde;color:#555;text-decoration:none;white-space:nowrap;`;
const _bLayerMeta = {{
  1: {{ label:"L1", bg:"#1a2340", color:"#fff", title:"Structural Ballast" }},
  2: {{ label:"L2", bg:"#1a7a4a", color:"#fff", title:"Cash-Flow Engine" }},
  3: {{ label:"L3", bg:"#d4800a", color:"#fff", title:"Compounder" }},
  4: {{ label:"L4", bg:"#6c3fc5", color:"#fff", title:"Convexity / Optionality" }},
  5: {{ label:"L5", bg:"#b22222", color:"#fff", title:"Shock Absorber" }},
}};
const _bTrapMeta = {{
  low:    {{ label:"✓ Low",    bg:"#eafaf1", color:"#1e8449", border:"#a9dfbf" }},
  medium: {{ label:"⚠ Medium", bg:"#fef9e7", color:"#b7770d", border:"#f9e79f" }},
  high:   {{ label:"⛔ High",  bg:"#fdf2f2", color:"#c0392b", border:"#f5c6cb" }},
}};
function _bTrapBadge(risk, flagsJson) {{
  if (!risk) return `<span style="color:#bbb;font-size:11px;">—</span>`;
  const m = _bTrapMeta[risk] || _bTrapMeta.low;
  let flags = [];
  try {{ flags = JSON.parse(flagsJson || "[]"); }} catch(e) {{}}
  const flagLines = flags.length
    ? flags.map(f => `<div style="font-size:10px;color:#888;margin-top:2px;line-height:1.3;">• ${{f}}</div>`).join("")
    : `<div style="font-size:10px;color:#aaa;margin-top:2px;">No signals detected</div>`;
  return `<span title="${{flags.join("\\n") || "No signals"}}"
    style="display:inline-block;padding:2px 7px;border-radius:10px;font-size:10px;font-weight:700;
           background:${{m.bg}};color:${{m.color}};border:1px solid ${{m.border}};cursor:default;white-space:nowrap;">${{m.label}}</span>${{flagLines}}`;
}}
function _bLayerBadge(rec, reason) {{
  if (!rec) return "—";
  const m = _bLayerMeta[rec] || {{}};
  return `<span title="${{reason || m.title || ""}}"
    style="display:inline-block;padding:2px 7px;border-radius:10px;font-size:10px;font-weight:700;
           background:${{m.bg}};color:${{m.color}};cursor:default;white-space:nowrap;">${{m.label}}</span>
    <div style="font-size:10px;color:#888;margin-top:2px;max-width:120px;line-height:1.3;">${{reason || ""}}</div>`;
}}
function _bSortBy(col) {{
  if (_bSort.col === col) {{ _bSort.dir *= -1; }}
  else {{ _bSort.col = col; _bSort.dir = -1; }}
  _renderBuffettTable();
}}
function _bSetFilter(key, val) {{
  _bFilters[key] = val;
  _renderBuffettTable();
}}

function _fmtDuration(sec) {{
  if (!sec || sec <= 0) return "";
  const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = sec % 60;
  if (h > 0) return `${{h}}h ${{m}}m`;
  if (m > 0) return `${{m}}m ${{s}}s`;
  return `${{s}}s`;
}}

async function triggerBuffettScan() {{
  const btn      = document.getElementById("buffett-run-btn");
  const statusEl = document.getElementById("buffett-status-bar");
  const progWrap = document.getElementById("buffett-progress-wrap");
  const progBar  = document.getElementById("buffett-progress-bar");

  btn.disabled       = true;
  btn.textContent    = "Starting…";
  _startupPollCount  = 0;

  // Paint immediate feedback so the user knows something is happening
  statusEl.innerHTML = `
    <div style="display:flex;align-items:center;gap:10px;font-size:12px;">
      <span style="display:inline-flex;align-items:center;gap:5px;background:#fff8e1;color:#e67e22;
                   border:1px solid #ffe082;border-radius:12px;padding:3px 10px;font-size:11px;font-weight:600;">
        <span style="animation:spin 1s linear infinite;display:inline-block;">⏳</span> Starting…
      </span>
      <span style="color:#7f8c8d;">Launching screener — fetching tickers…</span>
    </div>`;
  if (progWrap) {{
    progWrap.style.display = "block";
    if (progBar) {{ progBar.style.width = "0%"; }}
    const lbl = document.getElementById("buffett-progress-label");
    const pct = document.getElementById("buffett-progress-pct");
    const eta = document.getElementById("buffett-eta");
    if (lbl) lbl.textContent = "Initialising…";
    if (pct) pct.textContent = "0%";
    if (eta) eta.textContent = "ETA calculating…";
  }}

  try {{
    const res  = await fetch("/api/buffett-scan", {{method:"POST"}});
    const data = await res.json();
    if (data.ok) {{
      btn.textContent = "▶ Running…";
      // Poll every 5 s until scan_running is confirmed, then switch to 20 s cadence
      clearTimeout(_buffettPollTimer);
      _buffettPollTimer = setTimeout(_buffettStartupPoll, 5000);
    }} else {{
      btn.textContent = "▶ Run Scan";
      btn.disabled = false;
      statusEl.innerHTML = `
        <div style="background:#fff5f0;border-left:3px solid #e74c3c;padding:8px 12px;border-radius:4px;font-size:12px;">
          ${{data.reason === "already_running" ? "⚠ A scan is already in progress." : "⚠ Could not start scan: " + (data.reason || "unknown error")}}
        </div>`;
    }}
  }} catch(e) {{
    btn.textContent = "▶ Run Scan";
    btn.disabled = false;
    statusEl.innerHTML = `<div style="background:#fff5f0;border-left:3px solid #e74c3c;padding:8px 12px;border-radius:4px;font-size:12px;">
      ⚠ Network error: ${{e.message}}</div>`;
  }}
}}

// Fast-poll during startup (every 5 s), falls back to normal 20 s once confirmed running
async function _buffettStartupPoll() {{
  _startupPollCount++;
  await loadBuffett();
  // Keep fast-polling for up to 2 min (24 × 5 s) in case startup is slow
  if (_startupPollCount < 24) {{
    clearTimeout(_buffettPollTimer);
    _buffettPollTimer = setTimeout(_buffettStartupPoll, 5000);
  }}
  // loadBuffett() will set up its own 20 s timer once it sees scan_running = true
}}

async function loadBuffett() {{
  const statusEl  = document.getElementById("buffett-status-bar");
  const resultsEl = document.getElementById("buffett-results");
  const progWrap  = document.getElementById("buffett-progress-wrap");
  const progBar   = document.getElementById("buffett-progress-bar");
  const progLabel = document.getElementById("buffett-progress-label");
  const progPct   = document.getElementById("buffett-progress-pct");
  const etaEl     = document.getElementById("buffett-eta");
  const logWrap   = document.getElementById("buffett-log-wrap");
  const logPre    = document.getElementById("buffett-log-pre");
  const runBtn    = document.getElementById("buffett-run-btn");

  try {{
    const res  = await fetch("/api/buffett-winners");
    const data = await res.json();
    if (!data.ok) {{
      statusEl.innerHTML = `<div style="background:#fff5f0;border-left:3px solid #e74c3c;padding:8px 12px;border-radius:4px;font-size:12px;">
        ⚠️ Error loading screener data.</div>`;
      return;
    }}

    const m            = data.meta || {{}};
    const running      = !!data.scan_running;
    const cached       = data.cache_count || 0;
    const scanned      = parseInt(m.tickers_scanned || "0");
    const total        = parseInt(m.total_tickers || "2348");
    const winnersFound = parseInt(m.winners_found || data.winners.length || "0");
    const eta          = data.eta_seconds;
    const dur          = data.scan_duration;
    const lastScan     = m.last_scan || null;
    const scanStarted  = m.scan_started || null;
    const pct          = total > 0 ? Math.min(100, Math.round(scanned / total * 100)) : 0;
    const hasResults   = data.winners.length > 0;

    // ── Run button state ──
    runBtn.disabled    = running;
    runBtn.textContent = running ? "▶ Running…" : "▶ Run Scan";

    // ── Auto-poll while running (every 20s) ──
    clearTimeout(_buffettPollTimer);
    if (running) {{
      _buffettPollTimer = setTimeout(loadBuffett, 20000);
    }}

    // ── Status badge + stats row ──
    let badge = "", statsLine = "";

    if (running) {{
      badge = `<span style="display:inline-flex;align-items:center;gap:5px;background:#fff8e1;color:#e67e22;border:1px solid #ffe082;border-radius:12px;padding:3px 10px;font-size:11px;font-weight:600;">
        <span style="animation:spin 1s linear infinite;display:inline-block;">⏳</span> Scanning
      </span>`;
      statsLine = `<span style="color:#7f8c8d;">${{scanned.toLocaleString()}} / ${{total.toLocaleString()}} tickers</span>
        &nbsp;·&nbsp; <span style="color:#27ae60;font-weight:600;">${{winnersFound}} winner${{winnersFound!==1?"s":""}} so far</span>
        ${{scanStarted ? `&nbsp;·&nbsp; started ${{scanStarted.slice(11,16)}}` : ""}}`;
    }} else if (lastScan) {{
      const isComplete = scanned >= total * 0.95;
      if (isComplete) {{
        badge = `<span style="background:#e8f8f0;color:#27ae60;border:1px solid #b2dfcc;border-radius:12px;padding:3px 10px;font-size:11px;font-weight:600;">✓ Complete</span>`;
      }} else {{
        badge = `<span style="background:#fff5f0;color:#e74c3c;border:1px solid #f5c6cb;border-radius:12px;padding:3px 10px;font-size:11px;font-weight:600;">⚠ Incomplete</span>`;
      }}
      statsLine = `<span style="color:#7f8c8d;">Last scan: <b>${{lastScan}}</b></span>
        &nbsp;·&nbsp; ${{scanned.toLocaleString()}} tickers
        &nbsp;·&nbsp; <span style="color:#27ae60;font-weight:600;">${{winnersFound}} winner${{winnersFound!==1?"s":""}}</span>
        ${{dur ? `&nbsp;·&nbsp; <span style="color:#aaa;">ran in ${{_fmtDuration(dur)}}</span>` : ""}}`;
    }} else if (cached === 0) {{
      badge = `<span style="background:#f4f6f9;color:#aaa;border:1px solid #dde;border-radius:12px;padding:3px 10px;font-size:11px;">Never run</span>`;
      statsLine = `<span style="color:#aaa;">Auto-scan runs at 2 AM ET — or click Run Scan to start now.</span>`;
    }} else {{
      badge = `<span style="background:#fff5f0;color:#e74c3c;border:1px solid #f5c6cb;border-radius:12px;padding:3px 10px;font-size:11px;font-weight:600;">⚠ Stopped</span>`;
      statsLine = `<span style="color:#7f8c8d;">Stopped at ${{cached.toLocaleString()}} tickers — no completed scan yet.</span>`;
    }}

    statusEl.innerHTML = `
      <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;font-size:12px;">
        ${{badge}}
        <span>${{statsLine}}</span>
      </div>`;

    // ── Progress bar ──
    if (running || (lastScan && scanned < total)) {{
      progWrap.style.display = "block";
      progBar.style.width    = pct + "%";
      progLabel.textContent  = running
        ? `${{scanned.toLocaleString()}} of ${{total.toLocaleString()}} tickers scanned`
        : `${{pct}}% of tickers covered in last scan`;
      progPct.textContent  = pct + "%";
      etaEl.innerHTML = running && eta != null && eta > 0
        ? `ETA ~${{_fmtDuration(eta)}} remaining`
        : running ? "Calculating ETA…" : "";
    }} else {{
      progWrap.style.display = "none";
    }}

    // ── Error / incomplete banner ──
    if (!running && lastScan && scanned < total * 0.95) {{
      resultsEl.innerHTML = `
        <div style="background:#fff5f0;border-left:3px solid #e74c3c;padding:8px 12px;border-radius:4px;margin-bottom:10px;font-size:12px;">
          ⚠️ <b>Scan stopped at ${{pct}}%</b> (${{scanned.toLocaleString()}} / ${{total.toLocaleString()}} tickers).
          The ${{winnersFound}} result${{winnersFound!==1?"s":""}} below cover only what was scanned.
          Click <b>▶ Run Scan</b> to restart, or wait for the 2 AM auto-run.
        </div>`;
    }} else {{
      resultsEl.innerHTML = "";
    }}

    // ── Log tail ──
    const logLines = data.log_tail || [];
    if (logLines.length) {{
      logWrap.style.display = "block";
      const colored = logLines.map(l => {{
        const isErr  = /error|traceback|exception|typeerror|valueerror|operationalerror/i.test(l);
        const isWarn = /warning|warn|already running/i.test(l);
        const isSep  = l.startsWith("===");
        const color  = isErr ? "#e74c3c" : isWarn ? "#e67e22" : isSep ? "#2980b9" : "#a0a8c0";
        return `<span style="color:${{color}}">${{l.replace(/&/g,"&amp;").replace(/</g,"&lt;")}}</span>`;
      }}).join("\\n");
      logPre.innerHTML = colored;
    }} else {{
      logWrap.style.display = "none";
    }}

    // ── Winners table ──
    if (!hasResults) {{
      if (!running) {{
        resultsEl.innerHTML += `<p style="color:#888;font-size:13px;margin-top:8px;">No winners found yet.</p>`;
      }}
      return;
    }}

    // Store for filter/sort re-renders; reset sort to default on fresh load
    _buffettAllWinners = data.winners;
    _bViewMode = "layer";
    _bSort    = {{ col: "quality_score", dir: -1 }};
    _bFilters = {{ q: "", exchange: "", layer: 0, risk: "low", valuation: "" }};

    const partialNote = (running || (lastScan && scanned < total * 0.95))
      ? `<span style="color:#e67e22;"> · partial results (${{pct}}% scanned)</span>` : "";

    resultsEl.innerHTML += `
      <div style="display:flex;gap:6px;align-items:center;margin-bottom:10px;">
        <span style="font-size:11px;color:#888;font-weight:600;">View:</span>
        <button id="bview-table" onclick="_bSetView('table')"
          style="padding:3px 10px;border-radius:12px;font-size:11px;font-weight:600;cursor:pointer;
                 border:1px solid #dde;background:#f4f6f9;color:#555;">Table</button>
        <button id="bview-layer" onclick="_bSetView('layer')"
          style="padding:3px 10px;border-radius:12px;font-size:11px;font-weight:600;cursor:pointer;
                 border:1px solid #6c63ff;background:#6c63ff;color:#fff;">By Layer</button>
      </div>
      <div id="buffett-table-wrap" style="display:none;"></div>
      <div id="buffett-layer-view-wrap"></div>
      <p style="font-size:11px;color:#aaa;margin-top:6px;">
        Green = quality · Blue = valuation · Purple = layer · Red = trap risk${{partialNote}}
      </p>`;
    _renderLayerView();

  }} catch(e) {{
    document.getElementById("buffett-status-bar").innerHTML =
      `<div style="background:#fff5f0;border-left:3px solid #e74c3c;padding:8px 12px;border-radius:4px;font-size:12px;">
        ⚠️ Failed to load screener data: ${{e.message}}</div>`;
  }}
}}

window.addEventListener("load", loadBuffett);

// ── Buffett table: filter + sort renderer ─────────────────────────────────
function _renderBuffettTable() {{
  const wrap = document.getElementById("buffett-table-wrap");
  if (!wrap || !_buffettAllWinners.length) return;

  const q    = (_bFilters.q || "").toLowerCase();
  const exch = _bFilters.exchange;
  const lyr  = _bFilters.layer;
  const risk = _bFilters.risk;
  const val  = _bFilters.valuation;

  // Filter
  let rows = _buffettAllWinners.filter(w => {{
    if (exch && w.exchange !== exch) return false;
    if (lyr  && w.layer_rec !== lyr) return false;
    if (risk && w.value_trap_risk !== risk) return false;
    if (val) {{
      const wVal = (w.ai_analysis && !w.ai_analysis.error) ? w.ai_analysis.valuation : null;
      if (wVal !== val) return false;
    }}
    if (q) {{
      const hay = ((w.ticker||"") + " " + (w.company||"") + " " + (w.sector||"") + " " + (w.country||"")).toLowerCase();
      if (!hay.includes(q)) return false;
    }}
    return true;
  }});

  // Sort
  const riskOrder  = {{ low:1, medium:2, high:3, null:9, undefined:9 }};
  const valOrder   = {{ cheap:1, fair:2, stretched:3 }};
  const col = _bSort.col;
  const dir = _bSort.dir;
  rows = rows.slice().sort((a, b) => {{
    let av, bv;
    if (col === "ticker")           {{ av = a.ticker || ""; bv = b.ticker || ""; }}
    else if (col === "company")     {{ av = a.company || ""; bv = b.company || ""; }}
    else if (col === "layer_rec")   {{ av = a.layer_rec || 99; bv = b.layer_rec || 99; }}
    else if (col === "value_trap_risk") {{ av = riskOrder[a.value_trap_risk]||9; bv = riskOrder[b.value_trap_risk]||9; }}
    else if (col === "ai_valuation") {{
      const aV = (a.ai_analysis && !a.ai_analysis.error) ? a.ai_analysis.valuation : null;
      const bV = (b.ai_analysis && !b.ai_analysis.error) ? b.ai_analysis.valuation : null;
      av = valOrder[aV] ?? 9; bv = valOrder[bV] ?? 9;
    }}
    else {{ av = a[col] ?? (dir > 0 ? Infinity : -Infinity); bv = b[col] ?? (dir > 0 ? Infinity : -Infinity); }}
    if (typeof av === "string") return dir * av.localeCompare(bv);
    return dir * (av - bv);
  }});

  // Column header builder
  const thStyle = (c, label, color="#7f8c8d", align="left") => {{
    const active = _bSort.col === c;
    const arrow  = active ? (_bSort.dir < 0 ? " ▼" : " ▲") : ` <span style="color:#ddd;font-size:9px;">⇅</span>`;
    const hl     = active ? "background:#ecf0ff;" : "";
    return `<th onclick="_bSortBy('${{c}}')" style="padding:7px 10px;text-align:${{align}};font-size:11px;color:${{color}};
      text-transform:uppercase;letter-spacing:.04em;cursor:pointer;user-select:none;white-space:nowrap;${{hl}}
      border-bottom:2px solid ${{active?"#6c63ff":"transparent"}};">
      ${{label}}${{arrow}}</th>`;
  }};

  // Filter chip builder
  const chip = (key, val, label, activeVal) => {{
    const on = activeVal === val;
    return `<span onclick="_bSetFilter('${{key}}','${{on ? "" : val}}')"
      style="cursor:pointer;padding:2px 8px;border-radius:10px;font-size:10px;font-weight:600;user-select:none;
             border:1px solid ${{on?"#6c63ff":"#dde"}};background:${{on?"#6c63ff":"#f4f6f9"}};
             color:${{on?"#fff":"#555"}};">
      ${{label}}</span>`;
  }};

  const hiddenCount = risk === "low"
    ? _buffettAllWinners.filter(w => w.value_trap_risk !== "low").length : 0;
  const hiddenNote = hiddenCount > 0
    ? `<span style="font-size:10px;color:#aaa;font-style:italic;">${{hiddenCount}} medium/high-risk hidden</span>` : "";
  const matchTxt = rows.length === _buffettAllWinners.length
    ? `${{_buffettAllWinners.length}} stocks`
    : `${{rows.length}} of ${{_buffettAllWinners.length}} stocks`;

  const filterBar = `
    <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-bottom:10px;
                padding:8px 12px;background:#f8fafc;border:1px solid #e8edf4;border-radius:8px;">
      <input id="b-filter-q" value="${{_bFilters.q}}" placeholder="Search ticker / company…"
        oninput="_bFilters.q=this.value;_renderBuffettTable()"
        style="padding:4px 8px;border:1px solid #dde;border-radius:6px;font-size:11px;
               width:170px;outline:none;color:#333;">
      <span style="font-size:10px;color:#aaa;font-weight:600;text-transform:uppercase;letter-spacing:.04em;">Exchange</span>
      ${{chip("exchange","NYSE","NYSE",exch)}}
      ${{chip("exchange","NASDAQ","NASDAQ",exch)}}
      <span style="font-size:10px;color:#aaa;font-weight:600;text-transform:uppercase;letter-spacing:.04em;margin-left:4px;">Layer</span>
      ${{[1,2,3,4,5].map(n => chip("layer",n,"L"+n,lyr)).join("")}}
      <span style="font-size:10px;color:#aaa;font-weight:600;text-transform:uppercase;letter-spacing:.04em;margin-left:4px;">Risk</span>
      ${{chip("risk","low","✓ Safe",risk)}}
      ${{chip("risk","","All",risk)}}
      ${{chip("risk","high","Traps",risk)}}
      <span style="font-size:10px;color:#aaa;font-weight:600;text-transform:uppercase;letter-spacing:.04em;margin-left:4px;">AI Valuation</span>
      ${{chip("valuation","cheap","Cheap",val)}}
      ${{chip("valuation","fair","Fair",val)}}
      ${{chip("valuation","stretched","Stretched",val)}}
      ${{hiddenNote}}
      <span style="margin-left:auto;font-size:11px;color:#aaa;">${{matchTxt}}</span>
      ${{lyr ? `<button onclick="_bLayerCompare(${{lyr}})"
        style="padding:3px 10px;border-radius:8px;font-size:11px;font-weight:600;cursor:pointer;
               border:1px solid #6c63ff;background:#f0eeff;color:#6c63ff;">
        Compare L${{lyr}} ▸</button>` : ""}}
    </div>
    <div id="btable-compare-result"></div>`;

  const tableRows = rows.map((w, i) => {{
    const yf   = `https://finance.yahoo.com/quote/${{w.ticker}}`;
    const cnbc = `https://www.cnbc.com/quotes/${{w.ticker.replace("-",".")}}`;
    const mw   = `https://www.marketwatch.com/investing/stock/${{w.ticker.replace("-",".").toLowerCase()}}`;
    const since = w.first_seen ? `<div style="font-size:10px;color:#aaa;margin-top:1px;">since ${{w.first_seen}}</div>` : "";
    const exBadge = w.exchange
      ? `<span style="font-size:9px;font-weight:600;padding:1px 5px;border-radius:3px;
           background:${{w.exchange==="NYSE"?"#e8f4fd":"#edf7ed"}};
           color:${{w.exchange==="NYSE"?"#1a5276":"#1e8449"}};">${{w.exchange}}</span>` : "";
    const rowBg = i % 2 === 0 ? "#fff" : "#fafbfc";
    const score = w.quality_score;
    const scoreColor = score >= 70 ? "#27ae60" : score >= 50 ? "#f39c12" : score != null ? "#c0392b" : "#aaa";
    const scoreHtml = score != null
      ? `<span style="font-weight:700;color:${{scoreColor}};font-size:13px;">${{score}}</span><span style="color:#ccc;font-size:10px;">/100</span>`
      : `<span style="color:#ccc;">—</span>`;
    const sectorShort = (w.sector || "").slice(0, 14);
    const divPct = w.dividend_yield ? w.dividend_yield.toFixed(1) + "%" : "—";
    const hasAI = w.ai_analysis && !w.ai_analysis.error;
    const convHtml = hasAI && w.ai_analysis.conviction
      ? "⭐".repeat(Math.min(5, Math.max(1, w.ai_analysis.conviction)))
      : `<span style="color:#ccc;font-size:10px;font-style:italic;">AI▾</span>`;
    const aiBtnLabel = hasAI ? "✓ AI" : "AI ▾";
    const aiBtnStyle = hasAI
      ? `background:#eafaf1;border-color:#a9dfbf;color:#1e8449;`
      : `background:#f4f6f9;border-color:#dde;color:#555;`;
    const aiVal = hasAI ? w.ai_analysis.valuation : null;
    const aiValColor = aiVal === "cheap" ? "#27ae60" : aiVal === "fair" ? "#7f8c8d" : aiVal === "stretched" ? "#c0392b" : null;
    const aiValHtml = aiValColor
      ? `<span style="display:inline-block;padding:1px 6px;border-radius:6px;font-size:9px;font-weight:700;
           background:${{aiValColor}}22;color:${{aiValColor}};border:1px solid ${{aiValColor}}44;">${{aiVal}}</span>`
      : `<span style="color:#ccc;font-size:10px;">—</span>`;
    const countryHtml = w.country
      ? `<span style="font-size:11px;color:#555;">${{w.country}}</span>`
      : `<span style="color:#ccc;">—</span>`;
    return `
      <tr id="brow-${{w.ticker}}" style="background:${{rowBg}};border-bottom:1px solid #f0f2f5;">
        <td style="padding:8px 10px;font-size:11px;color:#bbb;text-align:center;">${{i+1}}</td>
        <td style="padding:8px 10px;">
          <div style="display:flex;align-items:center;gap:5px;">
            <span style="font-weight:700;color:#1a2340;">${{w.ticker}}</span>${{exBadge}}
          </div>
          ${{since}}
          <div style="display:flex;gap:3px;margin-top:3px;">
            <a href="${{yf}}"   target="_blank" rel="noopener" style="${{_bLnk}}background:#f0f7ff;">YF</a>
            <a href="${{cnbc}}" target="_blank" rel="noopener" style="${{_bLnk}}background:#fff8f0;">CNBC</a>
            <a href="${{mw}}"   target="_blank" rel="noopener" style="${{_bLnk}}background:#f0fff4;">MW</a>
          </div>
        </td>
        <td style="padding:8px 10px;color:#555;font-size:12px;">${{w.company || "—"}}</td>
        <td style="padding:8px 6px;text-align:center;">${{scoreHtml}}</td>
        <td style="padding:8px 6px;vertical-align:middle;">${{_bLayerBadge(w.layer_rec, w.layer_reason)}}</td>
        <td style="padding:8px 6px;vertical-align:top;">${{_bTrapBadge(w.value_trap_risk, w.value_trap_flags)}}</td>
        <td style="padding:8px 10px;color:#555;font-size:11px;max-width:90px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;" title="${{w.sector || ""}}">${{sectorShort || "—"}}</td>
        <td style="padding:8px 10px;white-space:nowrap;">${{countryHtml}}</td>
        <td style="padding:8px 10px;text-align:center;">${{aiValHtml}}</td>
        <td style="padding:8px 10px;color:#8e44ad;">${{divPct}}</td>
        <td style="padding:8px 10px;">${{w.price ? "$" + w.price.toFixed(2) : "—"}}</td>
        <td style="padding:8px 10px;font-weight:700;color:#27ae60;">${{w.gross_margin?.toFixed(1)}}%</td>
        <td style="padding:8px 10px;color:#555;">${{w.sga_margin?.toFixed(1)}}%</td>
        <td style="padding:8px 10px;font-weight:600;color:#27ae60;">${{w.net_income_margin?.toFixed(1)}}%</td>
        <td style="padding:8px 10px;color:#555;">${{w.interest_margin?.toFixed(1)}}%</td>
        <td style="padding:8px 10px;color:#555;">${{w.capex_margin?.toFixed(1)}}%</td>
        <td style="padding:8px 10px;font-weight:600;color:#27ae60;">${{w.cash_gt_debt}}</td>
        <td style="padding:8px 10px;color:#2980b9;">${{w.pe_ratio != null ? w.pe_ratio.toFixed(1) + "x" : "—"}}</td>
        <td style="padding:8px 10px;color:#2980b9;">${{_bFmtVal(w.p_fcf)}}</td>
        <td style="padding:8px 10px;color:#2980b9;">${{_bFmtVal(w.ev_ebitda)}}</td>
        <td id="bconv-${{w.ticker}}" style="padding:6px 8px;text-align:center;white-space:nowrap;">${{convHtml}}</td>
        <td style="padding:10px 12px;text-align:center;cursor:pointer;touch-action:manipulation;" onclick="_bAI('${{w.ticker}}')">
          <button id="bai-btn-${{w.ticker}}"
            style="padding:4px 10px;border-radius:8px;font-size:10px;font-weight:600;pointer-events:none;
                   border:1px solid;${{aiBtnStyle}}">${{aiBtnLabel}}</button>
        </td>
      </tr>
      <tr id="bai-row-${{w.ticker}}" style="display:none;background:#f8fafc;border-bottom:1px solid #e8edf4;">
        <td colspan="22" style="padding:0;">
          <div id="bai-content-${{w.ticker}}" style="padding:10px 16px;font-size:12px;"></div>
        </td>
      </tr>`;
  }}).join("\\n");

  const noResults = rows.length === 0
    ? `<tr><td colspan="22" style="padding:20px;text-align:center;color:#aaa;font-size:12px;">
         No stocks match the current filters.</td></tr>` : "";

  wrap.innerHTML = filterBar + `
    <div style="overflow-x:auto;">
    <table style="width:100%;border-collapse:collapse;font-size:13px;">
      <thead id="screener-thead"><tr style="background:#f4f6f9;border-bottom:2px solid #e8eaf0;">
        <th style="padding:7px 6px;text-align:center;font-size:10px;color:#bbb;width:28px;">#</th>
        ${{thStyle("ticker","Ticker")}}
        ${{thStyle("company","Company")}}
        ${{thStyle("quality_score","Score","#16a085","center")}}
        ${{thStyle("layer_rec","Layer","#9b59b6")}}
        ${{thStyle("value_trap_risk","Trap Risk","#c0392b")}}
        ${{thStyle("sector","Sector")}}
        ${{thStyle("country","Country")}}
        ${{thStyle("ai_valuation","AI Val","#8e44ad","center")}}
        ${{thStyle("dividend_yield","Div %","#8e44ad")}}
        ${{thStyle("price","Price")}}
        ${{thStyle("gross_margin","Gross %","#27ae60")}}
        ${{thStyle("sga_margin","SG&amp;A %")}}
        ${{thStyle("net_income_margin","Net Inc %","#27ae60")}}
        ${{thStyle("interest_margin","Interest %")}}
        ${{thStyle("capex_margin","CapEx %")}}
        ${{thStyle("cash_gt_debt","Cash&gt;Debt","#27ae60")}}
        ${{thStyle("pe_ratio","P/E","#2980b9")}}
        ${{thStyle("p_fcf","P/FCF","#2980b9")}}
        ${{thStyle("ev_ebitda","EV/EBITDA","#2980b9")}}
        <th style="padding:7px 8px;font-size:10px;color:#e67e22;font-weight:600;text-transform:uppercase;text-align:center;">Conv</th>
        <th style="padding:7px 8px;font-size:10px;color:#aaa;font-weight:600;text-transform:uppercase;">AI</th>
      </tr></thead>
      <tbody>${{tableRows}}${{noResults}}</tbody>
    </table>
    </div>`;
}}

// ── Buffett: view toggle ──────────────────────────────────────────────────
function _bSetView(mode) {{
  _bViewMode = mode;
  const tWrap = document.getElementById("buffett-table-wrap");
  const lWrap = document.getElementById("buffett-layer-view-wrap");
  const tBtn  = document.getElementById("bview-table");
  const lBtn  = document.getElementById("bview-layer");
  if (!tWrap || !lWrap) return;
  const btnBase = "padding:3px 10px;border-radius:12px;font-size:11px;font-weight:600;cursor:pointer;border:1px solid;";
  if (mode === "table") {{
    tWrap.style.display = "";
    lWrap.style.display = "none";
    if (tBtn) tBtn.style.cssText = btnBase + "border-color:#6c63ff;background:#6c63ff;color:#fff;";
    if (lBtn) lBtn.style.cssText = btnBase + "border-color:#dde;background:#f4f6f9;color:#555;";
    _renderBuffettTable();
  }} else {{
    tWrap.style.display = "none";
    lWrap.style.display = "";
    if (lBtn) lBtn.style.cssText = btnBase + "border-color:#6c63ff;background:#6c63ff;color:#fff;";
    if (tBtn) tBtn.style.cssText = btnBase + "border-color:#dde;background:#f4f6f9;color:#555;";
    _renderLayerView();
  }}
}}

// ── Buffett: per-row AI analysis ──────────────────────────────────────────
async function _bAI(ticker) {{
  const btn     = document.getElementById(`bai-btn-${{ticker}}`);
  const aiRow   = document.getElementById(`bai-row-${{ticker}}`);
  const content = document.getElementById(`bai-content-${{ticker}}`);
  if (!btn || !aiRow || !content) return;

  // Toggle if already loaded
  if (aiRow.style.display !== "none") {{ aiRow.style.display = "none"; return; }}

  // Find winner in memory
  const w = _buffettAllWinners.find(x => x.ticker === ticker);
  if (!w) return;

  // Render if AI analysis already cached in memory
  if (w.ai_analysis && !w.ai_analysis.error) {{
    content.innerHTML = _bAIPanel(ticker, w.ai_analysis);
    aiRow.style.display = "";
    btn.textContent = "✓ AI";
    btn.style.background = "#eafaf1"; btn.style.borderColor = "#a9dfbf"; btn.style.color = "#1e8449";
    return;
  }}

  // Generate via API
  btn.textContent = "⏳ …";
  btn.disabled = true;
  // Show the row immediately with a streaming pre so user sees progress
  content.innerHTML =
    `<pre id="bai-stream-${{ticker}}" style="margin:0;font-size:11px;color:#555;white-space:pre-wrap;` +
    `word-break:break-word;max-height:220px;overflow-y:auto;background:#f4f4f4;` +
    `padding:0.6rem;border-radius:5px;line-height:1.5">Starting AI analysis…</pre>`;
  aiRow.style.display = "";
  const streamEl = document.getElementById(`bai-stream-${{ticker}}`);
  try {{
    // Retry the initial POST up to 3 times on transient network errors
    let r1, d1;
    for (let attempt = 0; attempt < 3; attempt++) {{
      try {{
        if (attempt > 0) {{
          streamEl.textContent = `Network error — retrying (${{attempt}}/2)…`;
          await new Promise(res => setTimeout(res, 1500 * attempt));
        }}
        r1 = await fetch("/api/buffett-ai-analyze", {{
          method: "POST", headers: {{"Content-Type": "application/json"}},
          body: JSON.stringify({{ticker}})
        }});
        d1 = await r1.json();
        break;
      }} catch(_) {{
        if (attempt === 2) throw new Error("Network error — server unreachable after 3 attempts");
      }}
    }}
    if (!d1.ok) throw new Error(d1.error || "API error");

    let analysis;
    if (d1.cached) {{
      analysis = d1.analysis;
    }} else {{
      // Poll job and stream progress into the pre element
      const jobId = d1.job_id;
      let lastProgress = "";
      while (true) {{
        await new Promise(res => setTimeout(res, 1000));
        let dp;
        try {{
          const rp = await fetch(`/api/analysis-job/${{jobId}}`);
          dp = await rp.json();
        }} catch (_) {{
          streamEl.textContent = (lastProgress || "AI is thinking…") + "\\n[reconnecting…]";
          continue;
        }}
        if (dp.status === "error") throw new Error(dp.error || "AI error");
        if (dp.progress && dp.progress !== lastProgress) {{
          lastProgress = dp.progress;
          streamEl.textContent = dp.progress;
          streamEl.scrollTop = streamEl.scrollHeight;
        }}
        if (dp.status === "done") {{ analysis = dp.result?.analysis; break; }}
      }}
    }}
    if (!analysis) throw new Error("No analysis returned");
    w.ai_analysis = analysis;
    content.innerHTML = _bAIPanel(ticker, analysis);
    btn.textContent = "✓ AI";
    btn.style.background = "#eafaf1"; btn.style.borderColor = "#a9dfbf"; btn.style.color = "#1e8449";
    const convCell = document.getElementById(`bconv-${{ticker}}`);
    if (convCell && analysis.conviction) {{
      convCell.textContent = "⭐".repeat(Math.min(5, Math.max(1, analysis.conviction)));
    }}
  }} catch(e) {{
    content.innerHTML = `<span style="color:#c0392b;font-size:11px;">⚠ ${{e.message}}</span>`;
    btn.textContent = "AI ▾";
  }} finally {{
    btn.disabled = false;
  }}
}}

function _bAIPanel(ticker, ai) {{
  const moatColor = ai.moat_strength === "strong" ? "#27ae60" : ai.moat_strength === "moderate" ? "#f39c12" : "#c0392b";
  const valColor  = ai.valuation === "cheap" ? "#27ae60" : ai.valuation === "fair" ? "#7f8c8d" : "#c0392b";
  const stars = "⭐".repeat(Math.min(5, Math.max(1, ai.conviction || 3)));
  const badge = (label, color) =>
    `<span style="display:inline-block;padding:1px 7px;border-radius:8px;font-size:10px;font-weight:700;
                  background:${{color}}22;color:${{color}};border:1px solid ${{color}}44;">${{label}}</span>`;

  const redundantEntries = (ai.redundancy || []);
  let redundancyHtml = "";
  if (redundantEntries.length > 0) {{
    const rows = redundantEntries.map(r => {{
      const supColor = r.winner_superior ? "#27ae60" : "#c0392b";
      const supLabel = r.winner_superior ? "Winner better" : "Keep holding";
      return `<tr style="border-bottom:1px solid #e8edf4;">
        <td style="padding:5px 8px;font-weight:600;color:#1a2340;white-space:nowrap;">${{r.ticker}}</td>
        <td style="padding:5px 8px;color:#555;font-size:11px;">${{r.redundancy_reason || "—"}}</td>
        <td style="padding:5px 8px;text-align:center;">${{badge(supLabel, supColor)}}</td>
        <td style="padding:5px 8px;color:#555;font-size:11px;">${{r.superiority_reason || "—"}}</td>
      </tr>`;
    }}).join("");
    redundancyHtml = `
      <div style="margin-top:12px;border-top:2px solid #e8edf4;padding-top:10px;">
        <div style="font-weight:600;color:#1a2340;font-size:11px;margin-bottom:6px;">⚖️ Holdings Overlap (${{redundantEntries.length}} redundant)</div>
        <table style="width:100%;border-collapse:collapse;font-size:12px;">
          <thead>
            <tr style="background:#f5f7fa;">
              <th style="padding:4px 8px;text-align:left;color:#7f8c8d;font-size:10px;font-weight:600;">Holding</th>
              <th style="padding:4px 8px;text-align:left;color:#7f8c8d;font-size:10px;font-weight:600;">Why Redundant</th>
              <th style="padding:4px 8px;text-align:center;color:#7f8c8d;font-size:10px;font-weight:600;">Verdict</th>
              <th style="padding:4px 8px;text-align:left;color:#7f8c8d;font-size:10px;font-weight:600;">Detail</th>
            </tr>
          </thead>
          <tbody>${{rows}}</tbody>
        </table>
      </div>`;
  }} else if (Array.isArray(ai.redundancy)) {{
    redundancyHtml = `
      <div style="margin-top:12px;border-top:2px solid #e8edf4;padding-top:8px;">
        <div style="font-size:11px;color:#27ae60;font-weight:600;">✓ No overlap with existing holdings</div>
      </div>`;
  }}

  return `
    <div style="max-width:860px;">
      <div style="display:flex;justify-content:flex-end;gap:6px;margin-bottom:6px;">
        <button class="btn-invest-chat"
          onclick="openInvestChat('winner','${{ticker}}','${{ticker}} — Buffett Analysis',['Why this conviction level?','What is the biggest risk?','How does this compare to what I own?','When would you sell?'])">💬 Chat</button>
        <button onclick="_bAIRerun('${{ticker}}')"
          style="font-size:10px;padding:3px 10px;border-radius:6px;border:1px solid #dde;
                 background:#f4f6f9;color:#555;cursor:pointer;touch-action:manipulation;">↻ Re-run</button>
      </div>
      <div style="display:grid;grid-template-columns:1fr 1fr;gap:10px;">
        <div>
          <div style="font-weight:600;color:#1a2340;font-size:11px;margin-bottom:3px;">📊 Thesis</div>
          <div style="color:#333;line-height:1.5;">${{ai.thesis || "—"}}</div>
        </div>
        <div>
          <div style="font-weight:600;color:#1a2340;font-size:11px;margin-bottom:3px;">🏰 Moat</div>
          <div>${{badge(ai.moat_strength || "?", moatColor)}} <span style="color:#555;">${{ai.moat_note || ""}}</span></div>
          <div style="margin-top:6px;font-weight:600;color:#1a2340;font-size:11px;">💰 Valuation</div>
          <div>${{badge(ai.valuation || "?", valColor)}} <span style="color:#555;">${{ai.valuation_note || ""}}</span></div>
        </div>
        <div>
          <div style="font-weight:600;color:#c0392b;font-size:11px;margin-bottom:3px;">⚑ Top Risk</div>
          <div style="color:#555;">${{ai.top_risk || "—"}}</div>
        </div>
        <div>
          <div style="font-weight:600;color:#1a2340;font-size:11px;margin-bottom:3px;">Conviction ${{stars}}</div>
          <div style="color:#888;font-size:11px;">${{ai.layer_fit || ""}}</div>
        </div>
      </div>
      ${{redundancyHtml}}
    </div>`;
}}

function _bAIRerun(ticker) {{
  const w = _buffettAllWinners.find(x => x.ticker === ticker);
  if (w) delete w.ai_analysis;
  const aiRow = document.getElementById(`bai-row-${{ticker}}`);
  if (aiRow) aiRow.style.display = "none";
  const btn = document.getElementById(`bai-btn-${{ticker}}`);
  if (btn) {{ btn.textContent = "AI ▾"; btn.style.background = "#f4f6f9"; btn.style.borderColor = "#dde"; btn.style.color = "#555"; }}
  _bAI(ticker);
}}

// ── Buffett: layer view ───────────────────────────────────────────────────
const _bLayerDesc = {{
  1: "Mega-cap, ultra-stable — your portfolio's shock absorber during crashes",
  2: "Dividend payers with pricing power — cash flow while you wait",
  3: "Quality compounders — long-duration growth at a reasonable price",
  4: "Small-cap & high-growth — nonlinear upside, higher volatility",
  5: "Energy, defense, utilities — regime hedges against inflation/geopolitical risk",
}};

function _renderLayerView() {{
  const wrap = document.getElementById("buffett-layer-view-wrap");
  if (!wrap) return;
  const lw      = D.layerWeightsByNum || {{}};
  const targets  = D.layerTargets     || {{}};
  let html = "";

  for (let n = 1; n <= 5; n++) {{
    const meta    = _bLayerMeta[n] || {{}};
    const winners = _buffettAllWinners.filter(w =>
      w.layer_rec === n && (!_bFilters.risk || w.value_trap_risk === _bFilters.risk)
    ).sort((a, b) => {{
      const aR = a.ai_layer_rank, bR = b.ai_layer_rank;
      if (aR != null && bR != null) return aR - bR;
      if (aR != null) return -1;
      if (bR != null) return  1;
      return (b.quality_score || 0) - (a.quality_score || 0);
    }});

    const curPct  = (lw[n]?.weight || 0).toFixed(1);
    const tgtPct  = targets[n] || 0;
    const gap     = (parseFloat(curPct) - tgtPct).toFixed(1);
    const gapHtml = Math.abs(gap) < 1
      ? `<span style="color:#27ae60;font-weight:700;">✓ On target</span>`
      : gap < 0
        ? `<span style="color:#c0392b;font-weight:700;">▼ ${{Math.abs(gap)}}% under</span>`
        : `<span style="color:#f39c12;font-weight:700;">▲ ${{gap}}% over</span>`;

    const allocationBar = `
      <div style="display:inline-flex;gap:16px;align-items:center;font-size:11px;
                  background:#fff;padding:4px 10px;border-radius:6px;border:1px solid #e8edf4;">
        <span>Current: <b>${{curPct}}%</b></span>
        <span>Target: <b>${{tgtPct}}%</b></span>
        ${{gapHtml}}
        <span style="color:#aaa;">${{winners.length}} winner${{winners.length!==1?"s":""}}</span>
      </div>`;

    // Mini-table of top 5 winners
    let miniRows = "";
    if (winners.length === 0) {{
      miniRows = `<tr><td colspan="8" style="padding:12px;text-align:center;color:#aaa;font-size:11px;font-style:italic;">
        No ${{_bFilters.risk ? _bFilters.risk + "-risk " : ""}}screener winners in this layer.</td></tr>`;
    }} else {{
      winners.slice(0, 5).forEach((w, idx) => {{
        const sc = w.quality_score;
        const scClr = sc >= 70 ? "#27ae60" : sc >= 50 ? "#f39c12" : sc != null ? "#c0392b" : "#aaa";
        const div = w.dividend_yield ? w.dividend_yield.toFixed(1) + "%" : "—";
        const hasAI = w.ai_analysis && !w.ai_analysis.error;
        const stars = hasAI ? "⭐".repeat(Math.min(5, Math.max(1, w.ai_analysis.conviction || 3))) : "";
        const aiBtnStyle = hasAI
          ? "background:#eafaf1;border-color:#a9dfbf;color:#1e8449;"
          : "background:#f8f9ff;border-color:#c5b8f0;color:#6c3fc5;";
        const aiBtnLabel = hasAI ? "✓ AI" : "AI▾";
        const hasLayerRank = w.ai_layer_rank != null;
        const rankBadge = hasLayerRank
          ? `<span style="font-size:9px;color:#6c3fc5;font-weight:700;background:#f0eeff;` +
            `border-radius:3px;padding:0 3px;margin-right:3px;">🤖${{w.ai_layer_rank}}</span>`
          : "";
        const trBg = idx % 2 === 0 ? "#fff" : "#f9fafb";
        miniRows += `<tr style="background:${{trBg}};border-bottom:1px solid #f0f2f5;">
          <td style="padding:6px 8px;font-size:11px;color:#aaa;text-align:center;">${{idx+1}}</td>
          <td style="padding:6px 8px;font-weight:700;color:#1a2340;">${{w.ticker}}</td>
          <td style="padding:6px 8px;color:#555;font-size:11px;max-width:100px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">${{w.company || "—"}}</td>
          <td style="padding:6px 8px;text-align:center;font-weight:700;color:${{scClr}};font-size:12px;">${{sc != null ? sc : "—"}}</td>
          <td style="padding:6px 8px;color:#27ae60;font-weight:600;">${{w.gross_margin?.toFixed(1)}}%</td>
          <td style="padding:6px 8px;color:#2980b9;">${{w.pe_ratio != null ? w.pe_ratio.toFixed(1)+"x" : "—"}}</td>
          <td style="padding:6px 8px;color:#8e44ad;">${{div}}</td>
          <td style="padding:10px 10px;cursor:pointer;touch-action:manipulation;" onclick="_bAI('${{w.ticker}}')">
            ${{rankBadge}}<span style="font-size:12px;">${{stars}}</span>
            <button id="bai-btn-${{w.ticker}}"
              style="font-size:10px;padding:4px 8px;border-radius:3px;border:1px solid;pointer-events:none;margin-left:2px;${{aiBtnStyle}}">${{aiBtnLabel}}</button>
          </td>
        </tr>
        <tr id="bai-row-${{w.ticker}}" style="display:none;background:#f8fafc;">
          <td colspan="8"><div id="bai-content-${{w.ticker}}" style="padding:10px 14px;font-size:12px;"></div></td>
        </tr>`;
      }});
      if (winners.length > 5) {{
        miniRows += `<tr><td colspan="8" style="padding:4px 8px;text-align:center;font-size:10px;color:#aaa;">
          + ${{winners.length - 5}} more — switch to Table view to see all</td></tr>`;
      }}
    }}

    const compareResultId = `blayer-cmp-${{n}}`;
    html += `
      <div style="border:1px solid #e8edf4;border-radius:10px;margin-bottom:16px;overflow:hidden;">
        <div style="display:flex;align-items:center;gap:12px;flex-wrap:wrap;
                    padding:10px 14px;background:${{meta.bg}};color:${{meta.color}};">
          <span style="font-weight:700;font-size:13px;">${{meta.label}}: ${{_bLayerDesc[n]?.split("—")[0].trim() || "Layer "+n}}</span>
          ${{allocationBar}}
        </div>
        <div style="padding:6px 0;font-size:11px;color:#777;padding-left:14px;padding-top:6px;padding-bottom:4px;
                    border-bottom:1px solid #f0f2f5;font-style:italic;">${{_bLayerDesc[n] || ""}}</div>
        <div style="overflow-x:auto;">
        <table style="width:100%;border-collapse:collapse;font-size:12px;">
          <thead><tr style="background:#f8fafc;border-bottom:1px solid #e8edf4;">
            <th style="padding:5px 8px;font-size:10px;color:#bbb;text-align:center;width:24px;">#</th>
            <th style="padding:5px 8px;font-size:10px;color:#555;text-align:left;">Ticker</th>
            <th style="padding:5px 8px;font-size:10px;color:#555;text-align:left;">Company</th>
            <th style="padding:5px 8px;font-size:10px;color:#16a085;text-align:center;">Score</th>
            <th style="padding:5px 8px;font-size:10px;color:#27ae60;text-align:left;">Gross%</th>
            <th style="padding:5px 8px;font-size:10px;color:#2980b9;text-align:left;">P/E</th>
            <th style="padding:5px 8px;font-size:10px;color:#8e44ad;text-align:left;">Div%</th>
            <th style="padding:5px 8px;font-size:10px;color:#e67e22;text-align:left;">Conviction</th>
          </tr></thead>
          <tbody>${{miniRows}}</tbody>
        </table>
        </div>
        ${{winners.length > 0 ? `
        <div style="padding:8px 14px;border-top:1px solid #f0f2f5;">
          <button onclick="_bLayerCompare(${{n}})"
            style="padding:4px 12px;border-radius:8px;font-size:11px;font-weight:600;cursor:pointer;
                   border:1px solid #6c63ff;background:#f0eeff;color:#6c63ff;">
            Compare Layer ${{n}} ▸</button>
          <div id="${{compareResultId}}" style="margin-top:8px;"></div>
        </div>` : ""}}
      </div>`;
  }}
  wrap.innerHTML = html;
}}

async function _bLayerCompare(layerNum) {{
  const resultEl = document.getElementById(`blayer-cmp-${{layerNum}}`)
    || document.getElementById("btable-compare-result");
  if (!resultEl) return;
  resultEl.innerHTML =
    `<pre id="blayer-stream-${{layerNum}}" style="margin:0;font-size:11px;color:#555;white-space:pre-wrap;` +
    `word-break:break-word;max-height:220px;overflow-y:auto;background:#f4f4f4;` +
    `padding:0.6rem;border-radius:5px;line-height:1.5">🤖 Asking AI to rank…</pre>`;
  const streamEl = document.getElementById(`blayer-stream-${{layerNum}}`);
  try {{
    // Retry initial POST up to 3 times on transient network errors
    let r1, d1;
    for (let attempt = 0; attempt < 3; attempt++) {{
      try {{
        if (attempt > 0) {{
          streamEl.textContent = `Network error — retrying (${{attempt}}/2)…`;
          await new Promise(res => setTimeout(res, 1500 * attempt));
        }}
        r1 = await fetch("/api/buffett-layer-compare", {{
          method: "POST", headers: {{"Content-Type": "application/json"}},
          body: JSON.stringify({{layer: layerNum}})
        }});
        d1 = await r1.json();
        break;
      }} catch(_) {{
        if (attempt === 2) throw new Error("Network error — server unreachable after 3 attempts");
      }}
    }}
    if (!d1.ok) throw new Error(d1.error || "API error");
    const jobId = d1.job_id;
    let lastProgress = "";
    let result;
    while (true) {{
      await new Promise(res => setTimeout(res, 1000));
      let dp;
      try {{
        const rp = await fetch(`/api/analysis-job/${{jobId}}`);
        dp = await rp.json();
      }} catch (_) {{
        streamEl.textContent = (lastProgress || "🤖 Asking AI to rank…") + "\\n[reconnecting…]";
        continue;
      }}
      if (dp.status === "done") {{ result = dp.result; break; }}
      if (dp.status === "error") throw new Error(dp.error || "AI error");
      if (dp.progress && dp.progress !== lastProgress) {{
        lastProgress = dp.progress;
        streamEl.textContent = dp.progress;
        streamEl.scrollTop = streamEl.scrollHeight;
      }}
    }}
    if (!result) throw new Error("No result");
    const ranked = (result.ranked || []).sort((a, b) => (a.rank || 0) - (b.rank || 0));
    const rows = ranked.map((r, i) =>
      `<div style="padding:4px 0;border-bottom:1px solid #f0f2f5;display:flex;gap:8px;align-items:baseline;">
        <span style="font-size:11px;color:#aaa;min-width:18px;text-align:right;">${{i+1}}.</span>
        <span style="font-weight:700;color:#1a2340;min-width:50px;">${{r.ticker}}</span>
        <span style="color:#555;font-size:11px;">${{r.note || ""}}</span>
      </div>`
    ).join("");
    resultEl.innerHTML = `
      <div style="background:#f8fafc;border:1px solid #e8edf4;border-radius:8px;padding:10px 14px;margin-top:4px;">
        <div style="font-weight:600;color:#1a2340;font-size:11px;margin-bottom:6px;">🤖 AI Layer ${{layerNum}} Ranking</div>
        ${{result.summary ? `<div style="color:#555;font-size:11px;margin-bottom:8px;font-style:italic;">${{result.summary}}</div>` : ""}}
        ${{rows || '<div style="color:#aaa;font-size:11px;">No rankings returned.</div>'}}
      </div>`;
  }} catch(e) {{
    resultEl.innerHTML = `<span style="color:#c0392b;font-size:11px;">⚠ ${{e.message}}</span>`;
  }}
}}

// ── Buffett Deep-Dive Analyzer ────────────────────────────────────────────
let _deepMode = "annual";

function setDeepMode(mode) {{
  _deepMode = mode;
  const btnAnnual = document.getElementById("deep-mode-btn-annual");
  const btnTTM    = document.getElementById("deep-mode-btn-ttm");
  const active    = "padding:4px 12px;border:none;border-radius:4px;font-size:12px;font-weight:600;cursor:pointer;background:#1a2340;color:#fff;";
  const inactive  = "padding:4px 12px;border:none;border-radius:4px;font-size:12px;font-weight:600;cursor:pointer;background:transparent;color:#888;";
  btnAnnual.style.cssText = mode === "annual" ? active : inactive;
  btnTTM.style.cssText    = mode === "ttm"    ? active : inactive;
}}

async function runDeepAnalysis() {{
  const input  = document.getElementById("deep-ticker-input");
  const ticker = (input?.value || "").trim().toUpperCase();
  if (!ticker) {{ input?.focus(); return; }}

  const status  = document.getElementById("deep-status");
  const summary = document.getElementById("deep-summary");
  const wrap    = document.getElementById("deep-results-wrap");
  const modeLabel = _deepMode === "ttm" ? "TTM (trailing 12 months)" : "annual";
  status.textContent  = `Fetching ${{modeLabel}} financials for ${{ticker}}…`;
  summary.style.display = "none";
  wrap.innerHTML = "";

  try {{
    // Start background job — connection drops (phone lock, app switch) won't abort the run
    const startRes = await fetch("/api/analysis-job", {{
      method: "POST",
      headers: {{"Content-Type": "application/json"}},
      body: JSON.stringify({{type: "buffett", ticker, mode: _deepMode}}),
    }});
    const startData = await startRes.json();
    if (!startData.ok) {{ status.textContent = "Error: " + startData.error; return; }}
    const jobId = startData.job_id;

    // Poll until done
    let data = null;
    while (true) {{
      await new Promise(r => setTimeout(r, 1500));
      let poll;
      try {{
        const pollRes = await fetch(`/api/analysis-job/${{jobId}}`);
        poll = await pollRes.json();
      }} catch (_) {{
        // network blip — keep trying; the job continues server-side
        status.textContent = `Reconnecting… (${{ticker}})`;
        continue;
      }}
      if (poll.status === "error") {{ status.textContent = "Error: " + poll.error; return; }}
      if (poll.progress) status.textContent = poll.progress;
      if (poll.status === "done") {{ data = poll.result; break; }}
    }}

    if (!data.ok) {{ status.textContent = "Error: " + data.error; return; }}

    status.textContent = "";
    const score = data.score;
    const max   = data.max_score;
    const pct   = score / max;
    const scoreColor = pct >= 0.77 ? "#27ae60" : pct >= 0.54 ? "#e67e22" : "#e74c3c";
    const verdict    = pct >= 0.77 ? "Strong Buffett candidate" : pct >= 0.54 ? "Mixed signals" : "Does not pass Buffett screen";

    document.getElementById("deep-ticker-label").textContent = data.ticker;
    document.getElementById("deep-price-label").textContent  = data.price > 0 ? `$${{data.price.toFixed(2)}}` : "—";
    const scoreEl = document.getElementById("deep-score-label");
    scoreEl.textContent = `${{score}}/${{max}}`;
    scoreEl.style.color = scoreColor;
    document.getElementById("deep-score-bar").style.width      = `${{(pct*100).toFixed(0)}}%`;
    document.getElementById("deep-score-bar").style.background = scoreColor;
    document.getElementById("deep-score-label2").textContent   = verdict;
    document.getElementById("deep-source-label").textContent   = data.period_label ? `📄 ${{data.period_label}}` : "";
    summary.style.display = "flex";

    const rows = data.results.map(r => {{
      const isPass = r.Result === "PASS";
      const isNA   = r.Result === "N/A";
      const badgeBg    = isPass ? "#f0fff4" : isNA ? "#f4f4f4" : "#fff0f0";
      const badgeBdr   = isPass ? "#ade"    : isNA ? "#ddd"    : "#fcc";
      const badgeColor = isPass ? "#27ae60" : isNA ? "#888"    : "#e74c3c";
      return `<tr style="border-bottom:1px solid #f5f5f5;">
        <td style="padding:7px 10px;font-weight:600;color:#1a2340;">${{r.Metric}}</td>
        <td style="padding:7px 10px;font-family:monospace;font-size:12px;color:#555;">${{r.Value}}</td>
        <td style="padding:7px 10px;font-size:12px;color:#888;">${{r.Criteria}}</td>
        <td style="padding:7px 10px;">
          <span style="background:${{badgeBg}};color:${{badgeColor}};border:1px solid ${{badgeBdr}};
            border-radius:4px;padding:2px 8px;font-size:11px;font-weight:700;">${{r.Result}}</span>
        </td>
        <td style="padding:7px 10px;font-size:11px;color:#aaa;">${{r.Note||""}}</td>
      </tr>`;
    }}).join("");

    const edgarType = _deepMode === "ttm" ? "10-Q" : "10-K";
    const srcNote = data.period_label
      ? `Source: ${{data.period_label}} · via Yahoo Finance (yfinance) · verify at <a href="https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&type=${{edgarType}}&dateb=&owner=include&count=10&search_text=" target="_blank" style="color:#aaa;">SEC EDGAR</a>`
      : `Source: Most recent ${{_deepMode === "ttm" ? "quarterly" : "annual"}} filing · via Yahoo Finance`;
    wrap.innerHTML = `<div style="overflow-x:auto;">
      <table style="width:100%;border-collapse:collapse;font-size:13px;">
        <thead><tr style="background:#f4f6f9;text-align:left;">
          <th style="padding:7px 10px;font-size:10px;color:#888;text-transform:uppercase;">Metric</th>
          <th style="padding:7px 10px;font-size:10px;color:#888;text-transform:uppercase;">Value</th>
          <th style="padding:7px 10px;font-size:10px;color:#888;text-transform:uppercase;">Criteria</th>
          <th style="padding:7px 10px;font-size:10px;color:#888;text-transform:uppercase;">Result</th>
          <th style="padding:7px 10px;font-size:10px;color:#888;text-transform:uppercase;">Note</th>
        </tr></thead>
        <tbody>${{rows}}</tbody>
      </table></div>
    <div style="font-size:10px;color:#bbb;margin-top:8px;">${{srcNote}}</div>`;
  }} catch(e) {{ status.textContent = "Error: " + e.message; }}
}}

// ── CC Position Tracker ───────────────────────────────────────────────────
// ── CC Position Tracker ───────────────────────────────────────────────────
let _allCCPositions  = [];
let _ccCloseTargetId = null;
let _ccCloseType     = null;
let _ccEditTargetId  = null;

async function loadCCPositions() {{
  const status  = document.getElementById("cc-tracker-status");
  const results = document.getElementById("cc-tracker-results");
  status.textContent = "Loading…";
  results.innerHTML  = "";

  try {{
    const res  = await fetch("/api/cc-positions");
    const data = await res.json();
    if (!data.ok) {{ renderCCDailyPnl([], null); status.textContent = "Error: " + data.error; return; }}
    _allCCPositions = data.positions || [];
    status.textContent = "";
    renderCCPositions(data.daily_pnl);
    renderRealizedGains();
    const autoExpired = data.auto_expired || [];
    if (autoExpired.length) {{
      const n = autoExpired.length;
      status.innerHTML = `<span style="color:#8a6d00;background:#fff8e1;border:1px solid #ffe082;border-radius:4px;padding:3px 10px;font-size:12px;">
        ✓ ${{n}} position${{n>1?"s":""}} past expiry auto-recorded as expired (full premium kept). Verify if any were assigned instead.
      </span>`;
      setTimeout(() => {{ if (status.innerHTML.includes("auto-recorded")) status.textContent = ""; }}, 8000);
    }}
  }} catch(e) {{
    renderCCDailyPnl([], null);
    status.textContent = "Error: " + e.message;
  }}
}}

function renderCCPositions(dailyPnl = null) {{
  const results = document.getElementById("cc-tracker-results");
  const positions = _allCCPositions;
  renderCCDailyPnl(positions, dailyPnl);

  if (!positions.length) {{
    results.innerHTML = `<p style="color:#888;font-size:13px;margin-top:8px;">No positions logged yet. Use the form above to add your first covered call.</p>`;
    return;
  }}

  const open   = positions.filter(p => p.status === "open");
  const closed = positions.filter(p => p.status !== "open");

  function statusBadge(p) {{
    const map = {{
      open:     "background:#e8f8ee;color:#1a6e38;border-color:#a8e0b8",
      expired:  "background:#fff8e1;color:#8a6d00;border-color:#ffe082",
      assigned: "background:#fff0f0;color:#c8102e;border-color:#fcc",
      closed:   "background:#f4f6f9;color:#888;border-color:#dde",
    }};
    const c = map[p.status] || map.closed;
    const label = p.close_type ? p.close_type.toUpperCase() : p.status.toUpperCase();
    return `<span style="border:1px solid;border-radius:4px;padding:1px 7px;font-size:10px;font-weight:700;${{c}}">${{label}}</span>`;
  }}

  function dteTag(expiry) {{
    const d = Math.round((new Date(expiry + "T00:00:00") - new Date()) / 86400000);
    if (d < 0) return `<span style="color:#aaa;font-size:11px;">(expired)</span>`;
    const c = d <= 7 ? "#c8102e" : d <= 21 ? "#e67e22" : "#27ae60";
    return `<span style="color:${{c}};font-weight:600;font-size:11px;">${{d}}d</span>`;
  }}

  const fmtPnl = v => (v == null || isNaN(v))
    ? `<span style="color:#ccc;">—</span>`
    : (v >= 0
      ? `<span style="color:#27ae60;">+$${{v.toFixed(2)}}</span>`
      : `<span style="color:#e74c3c;">-$${{Math.abs(v).toFixed(2)}}</span>`);

  const makeRow = (p, ccMonthId, ccHidden) => {{
    const gross    = p.premium_per_contract * p.contracts * 100;
    const isOpen   = p.status === "open";
    const net      = p.net_premium;
    const buyback  = p.closed_price != null ? p.closed_price * p.contracts * 100 : null;

    const netVal   = net ?? 0;
    const netColor = netVal >= 0 ? "#27ae60" : "#e74c3c";
    const netSign  = netVal >= 0 ? "+" : "−";
    const netCell  = isOpen
      ? `<td style="padding:7px 10px;color:#aaa;font-size:11px;">open</td>`
      : `<td style="padding:7px 10px;font-weight:700;color:${{netColor}};">
           ${{netSign}}$${{Math.abs(netVal).toFixed(2)}}
           ${{buyback ? `<div style="font-size:10px;color:#e74c3c;font-weight:400;">−$${{buyback.toFixed(2)}} buyback</div>` : ""}}
         </td>`;

    const markCell = isOpen
      ? (p.current_mark != null
          ? `<td style="padding:7px 10px;">$${{p.current_mark.toFixed(2)}}</td>`
          : `<td style="padding:7px 10px;color:#ccc;font-size:11px;">—</td>`)
      : `<td style="padding:7px 10px;"></td>`;

    const pnlTotalCell = isOpen
      ? `<td style="padding:7px 10px;">${{fmtPnl(p.pnl_total)}}</td>`
      : `<td style="padding:7px 10px;"></td>`;

    const pnlDayCell = isOpen
      ? `<td style="padding:7px 10px;">${{fmtPnl(p.pnl_day)}}</td>`
      : `<td style="padding:7px 10px;"></td>`;

    const actionCell = isOpen
      ? `<td style="padding:7px 10px;">
           <button onclick="openCCCloseModal(${{p.id}})"
             style="font-size:10px;padding:3px 10px;background:#1a2340;color:#fff;border:none;border-radius:4px;cursor:pointer;font-weight:600;">
             Close ▾
           </button>
         </td>`
      : `<td style="padding:7px 10px;font-size:11px;color:#aaa;">${{p.closed_date || ""}}</td>`;

    const _trExtra = ccMonthId ? ` data-ccmonth="${{ccMonthId}}"` : "";
    const _hiddenStyle = ccHidden ? "display:none;" : "";
    return `<tr${{_trExtra}} style="${{_hiddenStyle}}border-bottom:1px solid #f2f4f7;">
      <td style="padding:7px 10px;font-weight:700;white-space:nowrap;">
        ${{p.ticker}}<button onclick="openCCEditModal(${{p.id}})"
          style="font-size:9px;padding:2px 5px;background:none;color:#bbb;border:1px solid #e0e0e0;border-radius:3px;cursor:pointer;margin-left:5px;vertical-align:middle;"
          title="Edit position">✎</button>
      </td>
      <td style="padding:7px 10px;">${{p.contracts}}×</td>
      <td style="padding:7px 10px;">$${{p.strike.toFixed(2)}}</td>
      <td style="padding:7px 10px;">${{p.expiry}} ${{isOpen ? dteTag(p.expiry) : ""}}</td>
      <td style="padding:7px 10px;">$${{p.premium_per_contract.toFixed(2)}}</td>
      <td style="padding:7px 10px;color:#555;">$${{gross.toFixed(2)}}</td>
      ${{markCell}}
      ${{pnlTotalCell}}
      ${{pnlDayCell}}
      ${{netCell}}
      <td style="padding:7px 10px;">${{statusBadge(p)}}</td>
      <td style="padding:7px 10px;font-size:11px;color:#aaa;">${{p.opened_date}}</td>
      <td style="padding:7px 10px;font-size:11px;color:#aaa;">${{p.notes || ""}}</td>
      ${{actionCell}}
    </tr>`;
  }};

  const th  = s => `<th style="padding:7px 10px;text-align:left;font-size:11px;color:#7f8c8d;text-transform:uppercase;">${{s}}</th>`;
  const thG = s => `<th style="padding:7px 10px;text-align:left;font-size:11px;color:#27ae60;text-transform:uppercase;">${{s}}</th>`;
  const COLS = 14;
  const thead = `<thead id="cc-tracker-thead"><tr style="background:#f4f6f9;">
    ${{th("Ticker")}}${{th("Contracts")}}${{th("Strike")}}${{th("Expiry/DTE")}}
    ${{th("Prem/Contract")}}${{th("Gross")}}
    ${{th("Mark")}}${{thG("Unrealized P&L")}}${{thG("Today's P&L")}}
    ${{thG("Net Realized")}}
    ${{th("Status")}}${{th("Opened")}}${{th("Notes")}}${{th("")}}
  </tr></thead>`;

  let html = `<div style="overflow-x:auto;"><table style="width:100%;border-collapse:collapse;font-size:13px;">${{thead}}<tbody>`;
  if (open.length) {{
    html += `<tr><td colspan="${{COLS}}" style="padding:5px 10px;font-size:11px;font-weight:700;color:#1a2340;background:#f0f7ff;">Open Positions</td></tr>`;
    html += open.map(p => makeRow(p)).join("");
  }}
  function renderClosedAccordion(positions, sectionLabel, ridPrefix, hdrBg, hdrColor, hdrBorder, dateKey) {{
    if (!positions.length) return;
    const byMonth = {{}};
    positions.forEach(p => {{
      const raw = dateKey(p);
      const d   = raw ? new Date(raw + "T00:00:00") : null;
      const key = d ? d.getFullYear() + "-" + String(d.getMonth()+1).padStart(2,"0") : "unknown";
      if (!byMonth[key]) byMonth[key] = [];
      byMonth[key].push(p);
    }});
    const months = Object.keys(byMonth).sort().reverse();
    html += `<tr><td colspan="${{COLS}}" style="padding:5px 10px;font-size:11px;font-weight:700;color:#888;background:#f9f9f9;">${{sectionLabel}}</td></tr>`;
    months.forEach((key, idx) => {{
      const [yr, mo] = key.split("-");
      const label = yr === "unknown" ? "Unknown Date"
        : new Date(parseInt(yr), parseInt(mo)-1, 1).toLocaleDateString("en-US", {{month:"long",year:"numeric"}});
      const mp     = byMonth[key];
      const mGross = mp.reduce((s,p) => s + p.premium_per_contract * p.contracts * 100, 0);
      const mNet   = mp.reduce((s,p) => s + (p.net_premium ?? 0), 0);
      const rid  = ridPrefix + key;
      const netDiff = mNet !== mGross ? ` · <span style="opacity:0.6;">$${{mNet.toFixed(2)}} net</span>` : "";
      const isLatest = idx === 0;
      const arrowStyle = isLatest ? "display:inline-block;margin-right:6px;transition:transform 0.15s;transform:rotate(90deg);" : "display:inline-block;margin-right:6px;transition:transform 0.15s;";
      html += `<tr style="cursor:pointer;background:${{hdrBg}};border-bottom:1px solid ${{hdrBorder}};" onclick="toggleCCMonth('${{rid}}')">
        <td colspan="${{COLS}}" style="padding:7px 12px;font-size:12px;font-weight:700;color:${{hdrColor}};">
          <span id="${{rid}}-arrow" style="${{arrowStyle}}">▶</span>
          ${{label}}
          <span style="font-weight:400;opacity:0.7;margin-left:10px;font-size:11px;">${{mp.length}} position${{mp.length>1?"s":""}} · +$${{mGross.toFixed(2)}} collected${{netDiff}}</span>
        </td>
      </tr>`;
      html += mp.map(p => makeRow(p, rid, !isLatest)).join("");
    }});
  }}

  const expiredPos  = closed.filter(p => p.status === "expired");
  const otherClosed = closed.filter(p => p.status !== "expired");

  renderClosedAccordion(otherClosed, "Closed / Assigned", "cc-cls-",
    "#f4f6fb", "#555", "#dde", p => p.closed_date || p.expiry);
  renderClosedAccordion(expiredPos, "Expired Worthless", "cc-exp-",
    "#fffdf5", "#8a6d00", "#ffe082", p => p.expiry);
  html += `</tbody></table></div>`;
  html = `<section id="cc-income-overview" aria-label="Covered call income summary">${{renderCCIncome(positions)}}</section><h3 class="cc-position-detail-heading">Positions &amp; management</h3>` + html;
  results.innerHTML = html;
}}

function toggleCCMonth(id) {{
  const rows  = document.querySelectorAll(`[data-ccmonth="${{id}}"]`);
  const arrow = document.getElementById(id + "-arrow");
  const isHidden = rows.length && rows[0].style.display === "none";
  rows.forEach(r => r.style.display = isHidden ? "" : "none");
  if (arrow) arrow.style.transform = isHidden ? "rotate(90deg)" : "";
}}

async function importCCFromCSV() {{
  const status = document.getElementById("cc-tracker-status");
  status.textContent = "Importing from covered_calls.csv…";
  try {{
    const res  = await fetch("/api/cc-import", {{method:"POST"}});
    const data = await res.json();
    if (!data.ok) {{ status.textContent = "Import error: " + data.error; return; }}
    status.textContent = `✓ Imported ${{data.added}} position(s), ${{data.skipped}} already existed.`;
    setTimeout(() => {{ status.textContent = ""; }}, 4000);
    loadCCPositions();
  }} catch(e) {{ status.textContent = "Error: " + e.message; }}
}}

async function logCCPosition() {{
  const status = document.getElementById("cc-log-status");
  const body   = {{
    ticker:               (document.getElementById("cc-log-ticker").value || "").trim().toUpperCase(),
    contracts:            parseInt(document.getElementById("cc-log-contracts").value),
    strike:               parseFloat(document.getElementById("cc-log-strike").value),
    expiry:               document.getElementById("cc-log-expiry").value,
    premium_per_contract: parseFloat(document.getElementById("cc-log-premium").value),
    opened_date:          document.getElementById("cc-log-date").value,
    notes:                document.getElementById("cc-log-notes").value,
  }};
  if (!body.ticker || !body.contracts || !body.strike || !body.expiry ||
      !body.premium_per_contract || !body.opened_date) {{
    status.textContent = "⚠ Fill in all required fields.";
    return;
  }}
  status.textContent = "Saving…";
  try {{
    const res  = await fetch("/api/cc-positions", {{
      method: "POST", headers: {{"Content-Type":"application/json"}},
      body: JSON.stringify(body),
    }});
    const data = await res.json();
    if (!data.ok) {{ status.textContent = "Error: " + data.error; return; }}
    status.textContent = "✓ Logged!";
    document.getElementById("cc-log-ticker").value    = "";
    document.getElementById("cc-log-contracts").value = "";
    document.getElementById("cc-log-strike").value    = "";
    document.getElementById("cc-log-expiry").value    = "";
    document.getElementById("cc-log-premium").value   = "";
    document.getElementById("cc-log-notes").value     = "";
    document.getElementById("cc-log-date").value      = new Date().toISOString().slice(0,10);
    setTimeout(() => {{ status.textContent = ""; }}, 2000);
    loadCCPositions();
  }} catch(e) {{ status.textContent = "Error: " + e.message; }}
}}

// ── CC Close Modal ────────────────────────────────────────────────────────
function openCCCloseModal(id) {{
  const p = _allCCPositions.find(x => x.id === id);
  if (!p || !["open", "expired"].includes(p.status) ||
      document.getElementById("cc-close-confirm").disabled) return;
  const correction = p.status === "expired";
  _ccCloseTargetId = id;
  _ccCloseType = null;
  document.getElementById("cc-close-title").textContent = correction ? "Record Assignment" : "Close Position";
  document.getElementById("cc-close-confirm").textContent = correction ? "Confirm Assignment" : "Confirm Close";
  document.getElementById("cc-assign-fifo-check").checked = !correction;

  const gross = (p.premium_per_contract * p.contracts * 100).toFixed(2);
  document.getElementById("cc-close-summary").innerHTML =
    `<b style="font-size:15px;">${{p.ticker}}</b>
     <span style="color:#888;margin:0 8px;">·</span>
     ${{p.contracts}}× ${{p.strike.toFixed(2)}} call
     <span style="color:#888;margin:0 8px;">·</span>
     exp ${{p.expiry}}
     <span style="color:#888;margin:0 8px;">·</span>
     sold @ <b>$${{p.premium_per_contract.toFixed(2)}}</b>/contract
     <span style="color:#888;margin:0 8px;">·</span>
     gross <b style="color:#1a6e38;">$${{gross}}</b>`;

  const today = new Date();
  const localToday = new Date(today.getTime() - today.getTimezoneOffset() * 60000);
  document.getElementById("cc-close-date").value = localToday.toISOString().slice(0,10);
  document.getElementById("cc-close-price").value = "";
  document.getElementById("cc-close-status").textContent = "";
  document.getElementById("cc-close-preview").style.display   = "none";
  document.getElementById("cc-buyback-row").style.display     = "none";
  document.getElementById("cc-assign-sell-row").style.display = "none";

  // Reset type button styles
  ["expired","buyback","assigned"].forEach(t => {{
    const el = document.getElementById("cc-type-" + t);
    el.hidden = correction && t !== "assigned";
    el.style.borderColor = "#dde";
    el.style.background  = "#fff";
    el.style.color       = "#333";
  }});

  if (correction) setCCCloseType("assigned");
  document.getElementById("cc-close-overlay").style.display = "flex";
}}

function closeCCModal(e) {{
  if (!e || e.target === document.getElementById("cc-close-overlay"))
    document.getElementById("cc-close-overlay").style.display = "none";
}}

// ── CC Edit Modal ─────────────────────────────────────────────────────────
function openCCEditModal(id) {{
  _ccEditTargetId = id;
  const p = _allCCPositions.find(x => x.id === id);
  if (!p) return;
  document.getElementById("cc-edit-ticker").value      = p.ticker;
  document.getElementById("cc-edit-contracts").value   = p.contracts;
  document.getElementById("cc-edit-strike").value      = p.strike;
  document.getElementById("cc-edit-expiry").value      = p.expiry;
  document.getElementById("cc-edit-premium").value     = p.premium_per_contract;
  document.getElementById("cc-edit-opened-date").value = p.opened_date;
  document.getElementById("cc-edit-notes").value       = p.notes || "";
  document.getElementById("cc-edit-status").textContent = "";
  document.getElementById("cc-edit-assign").hidden = p.status !== "expired";
  document.getElementById("cc-edit-overlay").style.display = "flex";
}}

function closeCCEditModal(e) {{
  if (!e || e.target === document.getElementById("cc-edit-overlay"))
    document.getElementById("cc-edit-overlay").style.display = "none";
}}

function correctCCAssignment() {{
  closeCCEditModal();
  openCCCloseModal(_ccEditTargetId);
}}

async function saveCCEdit() {{
  const status = document.getElementById("cc-edit-status");
  const body = {{
    ticker:               (document.getElementById("cc-edit-ticker").value || "").trim().toUpperCase(),
    contracts:            parseInt(document.getElementById("cc-edit-contracts").value),
    strike:               parseFloat(document.getElementById("cc-edit-strike").value),
    expiry:               document.getElementById("cc-edit-expiry").value,
    premium_per_contract: parseFloat(document.getElementById("cc-edit-premium").value),
    opened_date:          document.getElementById("cc-edit-opened-date").value,
    notes:                document.getElementById("cc-edit-notes").value,
  }};
  if (!body.ticker || !body.contracts || !body.strike || !body.expiry ||
      !body.premium_per_contract || !body.opened_date) {{
    status.textContent = "⚠ Fill in all required fields.";
    return;
  }}
  status.textContent = "Saving…";
  try {{
    const res  = await fetch(`/api/cc-positions/${{_ccEditTargetId}}`, {{
      method: "PATCH", headers: {{"Content-Type":"application/json"}},
      body: JSON.stringify(body),
    }});
    const data = await res.json();
    if (!data.ok) {{ status.textContent = "Error: " + data.error; return; }}
    document.getElementById("cc-edit-overlay").style.display = "none";
    loadCCPositions();
  }} catch(e) {{ status.textContent = "Error: " + e.message; }}
}}

async function deleteCCPosition() {{
  const status = document.getElementById("cc-edit-status");
  const p = _allCCPositions.find(x => x.id === _ccEditTargetId);
  const label = p ? `${{p.ticker}} $${{p.strike}} ${{p.expiry}}` : "this position";
  if (!confirm(`Delete ${{label}}? This cannot be undone.`)) return;
  status.textContent = "Deleting…";
  try {{
    const res  = await fetch(`/api/cc-positions/${{_ccEditTargetId}}`, {{ method: "DELETE" }});
    const data = await res.json();
    if (!data.ok) {{ status.textContent = "Error: " + data.error; return; }}
    document.getElementById("cc-edit-overlay").style.display = "none";
    loadCCPositions();
  }} catch(e) {{ status.textContent = "Error: " + e.message; }}
}}

function setCCCloseType(type) {{
  _ccCloseType = type;
  ["expired","buyback","assigned"].forEach(t => {{
    const el = document.getElementById("cc-type-" + t);
    const active = t === type;
    el.style.borderColor = active ? "#1a2340" : "#dde";
    el.style.background  = active ? "#1a2340" : "#fff";
    el.style.color       = active ? "#fff"    : "#333";
  }});
  document.getElementById("cc-buyback-row").style.display    = type === "buyback"  ? "block" : "none";
  const assignRow = document.getElementById("cc-assign-sell-row");
  if (assignRow) {{
    assignRow.style.display = type === "assigned" ? "block" : "none";
    if (type === "assigned") {{
      const p = _allCCPositions.find(x => x.id === _ccCloseTargetId);
      if (p) {{
        const shares = p.contracts * 100;
        const desc   = document.getElementById("cc-assign-sell-desc");
        if (desc) desc.textContent =
          `${{shares}} shares of ${{p.ticker}} will be sold at the ${{p.strike.toFixed(2)}} strike. ` +
          `The capital gain or loss on those shares (vs. your cost basis) goes in the ST/LT section above. ` +
          `The option premium (${{_fmtGain(p.net_premium ?? p.premium_per_contract * p.contracts * 100)}}) increases tax proceeds on the matched stock sale.`;
      }}
    }}
  }}
  _updateCCClosePreview();
}}

function _updateCCClosePreview() {{
  const p = _allCCPositions.find(x => x.id === _ccCloseTargetId);
  if (!p || !_ccCloseType) return;
  const buyback = _ccCloseType === "buyback"
    ? (parseFloat(document.getElementById("cc-close-price").value) || 0) : 0;
  const net   = (p.premium_per_contract - buyback) * p.contracts * 100;
  const gross = p.premium_per_contract * p.contracts * 100;
  const preview = document.getElementById("cc-close-preview");
  preview.style.display = "block";
  preview.style.background = net >= 0 ? "#f0fff4" : "#fff0f0";
  preview.style.borderColor = net >= 0 ? "#ade" : "#fcc";
  const netLabel = net >= 0 ? "Net realized income" : "Net realized loss";
  const taxNote  = net >= 0
    ? "Short-term ordinary income · taxed at your ST rate"
    : "Buyback at a loss — deductible against other ST gains";
  preview.innerHTML = `
    ${{netLabel}}: <b style="color:${{net>=0?"#27ae60":"#e74c3c"}};">${{net>=0?"+":"−"}}$${{Math.abs(net).toFixed(2)}}</b>
    ${{buyback > 0 ? `<span style="color:#888;font-size:11px;">($${{gross.toFixed(2)}} gross − $${{(buyback*p.contracts*100).toFixed(2)}} buyback)</span>` : ""}}
    <br><span style="font-size:11px;color:#888;">${{taxNote}}</span>`;
}}

document.getElementById("cc-close-price")?.addEventListener("input", _updateCCClosePreview);

async function confirmCCClose() {{
  const confirmButton = document.getElementById("cc-close-confirm");
  const p = _allCCPositions.find(x => x.id === _ccCloseTargetId);
  if (confirmButton.disabled || !p || !["open", "expired"].includes(p.status)) return;
  if (!_ccCloseType) {{
    document.getElementById("cc-close-status").textContent = "⚠ Select how the position closed.";
    return;
  }}
  const closeDate  = document.getElementById("cc-close-date").value;
  if (!closeDate) {{
    document.getElementById("cc-close-status").textContent = "Select a close date.";
    return;
  }}
  const recordSale = _ccCloseType === "assigned" && document.getElementById("cc-assign-fifo-check").checked;
  const closePrice = _ccCloseType === "buyback"
    ? parseFloat(document.getElementById("cc-close-price").value) || 0 : 0;

  const statusMap = {{ expired: "expired", buyback: "closed", assigned: "assigned" }};
  const body = {{
    expected_status: p.status,
    status:      statusMap[_ccCloseType],
    close_type:  _ccCloseType,
    closed_date: closeDate,
    closed_price: closePrice > 0 ? closePrice : null,
  }};

  confirmButton.disabled = true;
  document.getElementById("cc-close-status").textContent = "Saving…";
  try {{
    const res  = await fetch(`/api/cc-positions/${{_ccCloseTargetId}}`, {{
      method: "PATCH", headers: {{"Content-Type":"application/json"}},
      body: JSON.stringify(body),
    }});
    const data = await res.json();
    if (!data.ok) {{
      document.getElementById("cc-close-status").textContent = "Error: " + data.error;
      return;
    }}

    p.status = body.status;
    if (recordSale) {{
      document.getElementById("cc-close-status").textContent = "Recording stock sale…";
      try {{
        const sellRes = await fetch("/api/sells", {{
          method: "POST", headers: {{"Content-Type":"application/json"}},
          body: JSON.stringify({{
            ticker:     p.ticker,
            shares_sold: p.contracts * 100,
            sell_price: p.strike,
            sell_date:  closeDate,
          }}),
        }});
        const sellData = await sellRes.json();
        if (!sellData.ok) {{
          document.getElementById("cc-close-status").textContent =
            "CC closed. Stock sell error: " + sellData.error;
          await loadCCPositions();
          await loadAllSells();
          return;
        }}
      }} catch(e2) {{
        document.getElementById("cc-close-status").textContent = "CC closed. Sell error: " + e2.message;
        await loadCCPositions();
        await loadAllSells();
        return;
      }}
    }}

    document.getElementById("cc-close-overlay").style.display = "none";
    await loadCCPositions();
    await loadAllSells();
  }} catch(e) {{
    document.getElementById("cc-close-status").textContent = "Error: " + e.message;
  }} finally {{
    confirmButton.disabled = false;
  }}
}}

window.addEventListener("load", function() {{
  loadCCPositions();
  document.getElementById("cc-log-date").value = new Date().toISOString().slice(0,10);
}});

// ── Layer Reassignment ────────────────────────────────────────────────────
const _LAYER_COLORS = D.layerColorsByNum;
const _LAYER_LABELS = {{
  1: "L1 Structural Ballast",
  2: "L2 Cash-Flow Engines",
  3: "L3 Compounders",
  4: "L4 Convexity / Optionality",
  5: "L5 Shock Absorbers / Regime Hedges",
}};

let _layerChangeTicker  = null;
let _layerChangeFrom    = null;
let _layerChangeTo      = null;

function openLayerModal(ticker, currentLayerNum) {{
  _layerChangeTicker = ticker;
  _layerChangeFrom   = currentLayerNum;
  _layerChangeTo     = currentLayerNum;
  document.getElementById("layer-change-summary").innerHTML =
    `<b style="font-size:15px;">${{ticker}}</b>
     <span style="color:#888;margin:0 8px;">·</span>
     currently in <b style="color:${{_LAYER_COLORS[currentLayerNum]}};">${{_LAYER_LABELS[currentLayerNum]}}</b>`;
  document.getElementById("layer-change-status").textContent = "";
  pickLayer(currentLayerNum);
  document.getElementById("layer-change-overlay").style.display = "flex";
}}

function closeLayerModal(e) {{
  if (!e || e.target === document.getElementById("layer-change-overlay"))
    document.getElementById("layer-change-overlay").style.display = "none";
}}

function pickLayer(num) {{
  _layerChangeTo = num;
  for (let i = 1; i <= 5; i++) {{
    const btn = document.getElementById("lbtn-" + i);
    if (!btn) continue;
    const active = i === num;
    btn.style.borderColor = active ? _LAYER_COLORS[i] : "#dde";
    btn.style.background  = active ? _LAYER_COLORS[i] + "18" : "#fff";
    btn.style.fontWeight  = active ? "700" : "400";
  }}
}}

async function confirmLayerChange() {{
  if (_layerChangeTo === _layerChangeFrom) {{
    document.getElementById("layer-change-overlay").style.display = "none";
    return;
  }}
  const statusEl = document.getElementById("layer-change-status");
  statusEl.textContent = "Saving and rewriting history…";
  try {{
    const res  = await fetch(`/api/holdings/${{_layerChangeTicker}}`, {{
      method: "PATCH",
      headers: {{"Content-Type":"application/json"}},
      body: JSON.stringify({{ layer_num: _layerChangeTo }}),
    }});
    const data = await res.json();
    if (!data.ok) {{
      statusEl.textContent = "Error: " + data.error;
      return;
    }}
    statusEl.textContent = "Done — reloading…";
    window.location.reload();
  }} catch(e) {{
    statusEl.textContent = "Error: " + e.message;
  }}
}}

// ── Covered Call AI Analysis ──────────────────────────────────────────────
function onCCTickerChange(val) {{
  const btn = document.getElementById("cc-ai-btn");
  if (val) {{
    btn.disabled = false;
    btn.style.background = "#6c5ce7";
    btn.style.cursor = "pointer";
    btn.style.opacity = "1";
  }} else {{
    btn.disabled = true;
    btn.style.background = "#b0a8e0";
    btn.style.cursor = "not-allowed";
    btn.style.opacity = "0.6";
  }}
  document.getElementById("cc-ai-panel").style.display = "none";
}}

async function getAIAnalysis() {{
  const ticker = document.getElementById("cc-ticker").value;
  if (!ticker) {{ alert("Select a ticker first, then click Get Recommendations to load options data."); return; }}
  const btn     = document.getElementById("cc-ai-btn");
  const panel   = document.getElementById("cc-ai-panel");
  const content = document.getElementById("cc-ai-content");
  btn.disabled = true;
  btn.textContent = "⏳ Analyzing…";
  panel.style.display = "block";
  content.innerHTML =
    `<pre id="cc-ai-stream" style="margin:0;font-size:11px;color:#555;white-space:pre-wrap;` +
    `word-break:break-word;max-height:220px;overflow-y:auto;background:#f4f4f4;` +
    `padding:0.6rem;border-radius:5px;line-height:1.5"></pre>`;
  const streamEl = document.getElementById("cc-ai-stream");
  try {{
    // Start background job — connection drops won't abort the Ollama run
    const startRes = await fetch("/api/analysis-job", {{
      method: "POST",
      headers: {{"Content-Type": "application/json"}},
      body: JSON.stringify({{type: "cc-ai", ticker}}),
    }});
    if (!startRes.ok) {{
      const err = await startRes.json().catch(() => ({{error: startRes.statusText}}));
      throw new Error(err.error || "Failed to start analysis");
    }}
    const startData = await startRes.json();
    if (!startData.ok) throw new Error(startData.error);
    const jobId = startData.job_id;

    // Poll — each response includes accumulated Ollama output in `progress`
    let lastProgress = "";
    while (true) {{
      await new Promise(r => setTimeout(r, 1000));
      let poll;
      try {{
        const pollRes = await fetch(`/api/analysis-job/${{jobId}}`);
        poll = await pollRes.json();
      }} catch (_) {{
        streamEl.textContent = (lastProgress || "AI is thinking…") + "\\n[reconnecting…]";
        continue;
      }}
      if (poll.status === "error") throw new Error(poll.error);
      if (poll.progress && poll.progress !== lastProgress) {{
        lastProgress = poll.progress;
        if (poll.progress === "Sending to AI…") {{
          streamEl.textContent = poll.progress;
        }} else {{
          // Show raw token stream until done event renders the formatted panel
          streamEl.textContent = poll.progress;
          streamEl.scrollTop = streamEl.scrollHeight;
        }}
      }}
      if (poll.status === "done") {{
        renderAIInsights(poll.result);
        break;
      }}
    }}
  }} catch(e) {{
    content.innerHTML = `<p style="color:#e74c3c;margin:0">Analysis failed: ${{e.message}}</p>`;
  }} finally {{
    btn.disabled = false;
    btn.textContent = "🤖 AI Analysis";
  }}
}}

function renderAIInsights(data) {{
  const ins = data.insight;
  const rec = ins.recommendation;
  // Highlight the recommended row in the existing recs table
  document.querySelectorAll("#cc-results table tbody tr").forEach(tr => {{
    const txt = tr.textContent;
    if (txt.includes(rec.expiration) && txt.includes(String(rec.strike))) {{
      tr.style.outline = "2.5px solid #6c5ce7";
      tr.style.outlineOffset = "-2px";
    }}
  }});
  document.getElementById("cc-ai-model").textContent = data.model;
  const sec = (icon, title, body) =>
    `<div style="margin-bottom:0.9rem">
       <div style="font-weight:600;color:#2c3e50;font-size:13px;margin-bottom:0.3rem">${{icon}} ${{title}}</div>
       <div style="color:#444;font-size:13px;line-height:1.6">${{body}}</div>
     </div>`;
  const risks = Array.isArray(ins.risks)
    ? `<ul style="margin:0.2rem 0 0 1.1rem;padding:0">${{ins.risks.map(r => `<li style="margin-bottom:0.25rem">${{r}}</li>`).join("")}}</ul>`
    : ins.risks || "";
  document.getElementById("cc-ai-content").innerHTML =
    sec("🎯", "My Pick",
      `<strong>#${{rec.rank}} — ${{rec.expiration}} $${{rec.strike}} call</strong><br>${{rec.summary}}`) +
    sec("💵", "What You're Agreeing To", ins.the_trade || ins.iv_context || "") +
    sec("📈", "Market Conditions Right Now", ins.market_conditions || ins.iv_context || "") +
    sec("⚠️", "What Could Go Wrong", ins.what_could_go_wrong || ins.no_call_case || "") +
    sec("🔍", "Things to Watch",
      (risks ? risks + "<br>" : "") + (ins.what_to_watch || ins.roll_strategy || "")) +
    (ins.timing_advice ? sec("⏰", "Timing", ins.timing_advice) : "");
  document.getElementById("cc-ai-panel").style.display = "block";
}}

// ── Covered Call Analyzer ─────────────────────────────────────────────────
function setCCSpreadFilter(mode) {{
  const res = document.getElementById('cc-results');
  if (!res) return;
  const allRows   = res.querySelectorAll('.cc-row-all');
  const failRows  = res.querySelectorAll('.cc-row-fail');
  const tightRows = res.querySelectorAll('.cc-row-tight');
  const bestRows  = res.querySelectorAll('.cc-row-best');
  const secHdrs   = res.querySelectorAll('.cc-sec-hdr');

  allRows.forEach(tr   => {{ tr.style.display = mode === 'all'   ? '' : 'none'; }});
  failRows.forEach(tr  => {{ tr.style.display = 'none'; }});
  secHdrs.forEach(el   => {{ el.style.display = mode === 'all'   ? '' : 'none'; }});
  tightRows.forEach(tr => {{ tr.style.display = mode === 'tight' ? '' : 'none'; }});
  bestRows.forEach(tr  => {{ tr.style.display = mode === 'best'  ? '' : 'none'; }});

  const failHdr = document.getElementById('cc-sec-hdr-fail');
  if (failHdr) {{ const ch = failHdr.querySelector('.cc-chevron'); if (ch) ch.textContent = '▶'; }}

  [['cc-filter-all','#6c5ce7'],['cc-filter-tight','#27ae60'],['cc-filter-best','#1a7ab5']].forEach(([id,color]) => {{
    const btn = document.getElementById(id);
    if (!btn) return;
    const active = id === 'cc-filter-' + mode;
    btn.style.background = active ? color  : '#fff';
    btn.style.color      = active ? '#fff' : color;
    btn.style.fontWeight = active ? '700'  : '600';
  }});

  ['all','tight','best'].forEach(m => {{
    const f = document.getElementById('cc-footer-' + m);
    if (f) f.style.display = m === mode ? '' : 'none';
  }});

  const nm = document.getElementById('cc-tight-none');
  if (nm) nm.style.display = (mode === 'tight' && tightRows.length === 0) ? '' : 'none';
}}

function toggleCCFloorFail() {{
  const rows = document.querySelectorAll('#cc-results .cc-row-fail');
  const hdr  = document.getElementById('cc-sec-hdr-fail');
  const ch   = hdr ? hdr.querySelector('.cc-chevron') : null;
  const hidden = !rows.length || rows[0].style.display === 'none';
  rows.forEach(tr => {{ tr.style.display = hidden ? '' : 'none'; }});
  if (ch) ch.textContent = hidden ? '▼' : '▶';
}}

async function analyzeCoveredCall(force = false) {{
  const ticker = document.getElementById("cc-ticker").value;
  if (!ticker) return;
  const status     = document.getElementById("cc-status");
  const results    = document.getElementById("cc-results");
  const btn        = document.getElementById("cc-btn");
  const refreshBtn = document.getElementById("cc-refresh-btn");

  btn.disabled = true;
  btn.textContent = "Fetching…";
  if (refreshBtn) {{ refreshBtn.disabled = true; refreshBtn.textContent = "Refreshing…"; }}
  status.textContent = "";
  results.innerHTML  = "";

  try {{
    const url  = `/api/covered-calls?ticker=${{ticker}}${{force ? '&force=1' : ''}}`;
    const res  = await fetch(url);
    const data = await res.json();

    if (!data.ok) {{
      status.textContent = "⚠ " + (data.error || "No results.");
    }} else {{
      results.innerHTML = renderCC(data);
      if (refreshBtn) refreshBtn.style.display = "";
    }}
  }} catch(e) {{
    status.textContent = "Error: " + e.message;
  }} finally {{
    btn.disabled = false;
    btn.textContent = "Get Recommendations";
    if (refreshBtn) {{ refreshBtn.disabled = false; refreshBtn.textContent = "↺ Force Refresh"; }}
  }}
}}

function prefillCCLog(ticker, contracts, strike, expiry, premium) {{
  document.getElementById("cc-log-ticker").value    = ticker;
  document.getElementById("cc-log-contracts").value = contracts;
  document.getElementById("cc-log-strike").value    = strike;
  document.getElementById("cc-log-expiry").value    = expiry;
  document.getElementById("cc-log-premium").value   = premium.toFixed(2);
  document.getElementById("cc-log-date").value      = new Date().toISOString().slice(0,10);
  const details = document.querySelector("#cc-tracker-card details");
  if (details) details.open = true;
  document.getElementById("cc-tracker-card").scrollIntoView({{behavior:"smooth"}});
}}

async function evaluateCCPositions() {{
  const btn   = document.getElementById("cc-eval-btn");
  const panel = document.getElementById("cc-eval-panel");
  const cont  = document.getElementById("cc-eval-content");
  btn.disabled = true;
  btn.textContent = "⏳ Evaluating…";
  panel.style.display = "block";
  cont.innerHTML = '<div style="font-size:12px;color:#555;">Fetching live data for open positions…</div>';
  try {{
    const res  = await fetch("/api/cc-evaluate");
    const data = await res.json();
    if (!data.ok) {{
      cont.innerHTML = `<div style="color:#c0392b;font-size:13px;">Error: ${{data.error || "Unknown error"}}</div>`;
      return;
    }}
    if (!data.evaluations || data.evaluations.length === 0) {{
      cont.innerHTML = '<div style="font-size:13px;color:#555;">No open positions found.</div>';
      return;
    }}
    const badgeStyle = {{
      // 0152 canonical actions
      HOLD_CALL:        "background:#e8f5e9;color:#2e7d32;border:1px solid #a5d6a7",
      BUY_TO_CLOSE:     "background:#fdecea;color:#c62828;border:1px solid #ef9a9a",
      ROLL_OUT:         "background:#fff3e0;color:#e65100;border:1px solid #ffcc80",
      ROLL_UP:          "background:#fff8e1;color:#f57f17;border:1px solid #ffe082",
      ROLL_UP_AND_OUT:  "background:#fbe9e7;color:#bf360c;border:1px solid #ffab91",
      ALLOW_ASSIGNMENT: "background:#e3f2fd;color:#1565c0;border:1px solid #90caf9",
      unknown:          "background:#f4f6f9;color:#555;border:1px solid #dde",
    }};
    const badgeLabel = {{
      HOLD_CALL:"HOLD", BUY_TO_CLOSE:"BUY BACK",
      ROLL_OUT:"ROLL OUT", ROLL_UP:"ROLL UP", ROLL_UP_AND_OUT:"ROLL UP+OUT",
      ALLOW_ASSIGNMENT:"ASSIGN",
      unknown:"?",
    }};
    const rows = data.evaluations.map(ev => {{
      const rec    = ev.recommendation || "unknown";
      const bStyle = badgeStyle[rec] || badgeStyle.unknown;
      const bLabel = badgeLabel[rec] || rec.toUpperCase();
      const badge  = `<span style="font-size:11px;font-weight:700;padding:3px 10px;border-radius:12px;${{bStyle}}">${{bLabel}}</span>`;
      const price  = ev.current_price != null ? `${{ev.current_price.toFixed(2)}}` : "—";
      const mark   = ev.current_mark  != null ? `${{ev.current_mark.toFixed(2)}}` : "—";
      const delta  = ev.delta         != null ? `Δ${{(ev.delta*100).toFixed(0)}}%` : "";
      const dte    = ev.dte           != null ? `${{ev.dte}}d` : "";
      const pct    = ev.pct_captured  != null ? `${{ev.pct_captured.toFixed(0)}}% cap` : "";
      const extStr = ev.remaining_extrinsic != null && ev.remaining_extrinsic_ann_yield != null
        ? `ext ${{ev.remaining_extrinsic.toFixed(2)}} (${{ev.remaining_extrinsic_ann_yield.toFixed(1)}}%/yr)`
        : "";
      const meta   = [price, delta, dte, pct, extStr].filter(Boolean).join(" · ");
      const avoid  = ev.has_avoid ? ' <span style="font-size:10px;color:#c62828;">⚠ event risk</span>' : "";
      const errMsg = ev.error ? `<div style="font-size:11px;color:#c0392b;margin-top:3px;">${{ev.error}}</div>` : "";
      let nextHtml = "";
      if (ev.next_contract) {{
        const nc  = ev.next_contract;
        const ncLabel = rec.startsWith("ROLL") ? "Roll into" : "Then write";
        const ncDelta = nc.delta != null ? ` · Δ${{(nc.delta*100).toFixed(0)}}%` : "";
        nextHtml = `<div style="margin-top:5px;padding:5px 8px;background:#fffbea;border:1px solid #ffe082;border-radius:5px;font-size:11px;color:#5d4037;">` +
          `<span style="font-weight:700;">${{ncLabel}}:</span> ` +
          `$${{nc.strike}} call · ${{nc.expiry}} (${{nc.dte}}d) · mid $${{nc.mid.toFixed(2)}} (${{nc.premium_pct.toFixed(2)}}%${{ncDelta}})` +
          `</div>`;
      }}
      return `<div style="display:flex;align-items:flex-start;gap:10px;padding:10px 0;border-bottom:1px solid #d4edda;">
        <div style="min-width:90px">
          <span style="font-weight:700;font-size:14px;">${{ev.ticker}}</span>
          <span style="font-size:11px;color:#777;margin-left:4px;">${{ev.contracts}}× $${{ev.strike}} ${{ev.expiry}}</span>
          ${{avoid}}
        </div>
        <div style="flex:1">
          <div style="margin-bottom:4px;">${{badge}} <span style="font-size:12px;color:#444;margin-left:6px;">${{ev.reason || ""}}</span></div>
          <div style="font-size:11px;color:#888;">${{meta}} · mark ${{mark}}</div>
          ${{nextHtml}}
          ${{errMsg}}
        </div>
      </div>`;
    }}).join("");
    cont.innerHTML = rows;
  }} catch(e) {{
    cont.innerHTML = `<div style="color:#c0392b;font-size:13px;">Error: ${{e.message}}</div>`;
  }} finally {{
    btn.disabled = false;
    btn.textContent = "🔄 Evaluate Positions";
  }}
}}

function renderCC(d) {{
  const fmt  = v => "$" + v.toFixed(2);
  const pct  = v => v.toFixed(1) + "%";
  const contracts = Math.floor((d.shares || 0) / 100) || 1;

  const gainColor = d.gain_pct >= 0 ? "#27ae60" : "#e74c3c";
  const floorNote = `K + exec_prem ≥ cost × 1.10 (premium counts toward floor)`;
  const w52Color = d.current_price >= d.week52_high * 0.95 ? "#c8102e"
                 : d.current_price >= d.week52_high * 0.80 ? "#e67e22"
                 : "#555";

  let hvHtml = "";
  if (d.hv_rank != null) {{
    const hvColor = d.hv_rank >= 70 ? "#27ae60" : d.hv_rank >= 40 ? "#e67e22" : "#e74c3c";
    const hvLabel = d.hv_rank >= 70 ? "elevated ✓" : d.hv_rank >= 40 ? "moderate" : "compressed";
    let ivRichHtml = "";
    if (d.atm_iv != null && d.hv_forecast) {{
      const rich = (d.atm_iv / 100 / d.hv_forecast - 1) * 100;
      const rColor = rich > 10 ? "#27ae60" : rich < -5 ? "#e74c3c" : "#888";
      const rLabel = rich > 10 ? "rich" : rich < -5 ? "cheap" : "fair";
      ivRichHtml = ` · ATM IV ${{d.atm_iv.toFixed(1)}}% · HVfc ${{(d.hv_forecast*100).toFixed(1)}}% · <b style="color:${{rColor}}">${{rich >= 0 ? "+" : ""}}${{rich.toFixed(1)}}% (${{rLabel}})</b>`;
    }} else if (d.atm_iv != null) {{
      ivRichHtml = ` · ATM IV ${{d.atm_iv.toFixed(1)}}%`;
    }}
    const muHtml = d.mu != null ? ` · μ ${{d.mu >= 0 ? "+" : ""}}${{(d.mu*100).toFixed(1)}}%/yr` : "";
    hvHtml = `<span>HV Pct <b style="color:${{hvColor}}">${{d.hv_rank.toFixed(0)}}%</b> <span style="color:#aaa;font-size:11px;">${{hvLabel}}${{ivRichHtml}}${{muHtml}}</span></span>`;
  }}

  let ivContextHtml = "";
  if (d.hv_rank != null || (d.atm_iv != null && d.hv_forecast)) {{
    const ivRich = (d.atm_iv != null && d.hv_forecast)
      ? (d.atm_iv / 100 / d.hv_forecast - 1) * 100 : null;
    const sellSignal = (d.hv_rank != null && d.hv_rank >= 60) || (ivRich != null && ivRich > 10);
    const thinSignal = (d.hv_rank == null || d.hv_rank < 35) && (ivRich == null || ivRich < -5);
    let sigLabel, sigDetail, sigColor, sigBg;
    if (sellSignal) {{
      sigLabel = "Sell environment"; sigBg = "#d4edda"; sigColor = "#155724";
      sigDetail = "IV elevated vs historical vol — premiums above average";
    }} else if (thinSignal) {{
      sigLabel = "Thin premiums"; sigBg = "#f8d7da"; sigColor = "#721c24";
      sigDetail = "IV compressed below historical vol — consider waiting";
    }} else {{
      sigLabel = "Fair environment"; sigBg = "#fff3cd"; sigColor = "#856404";
      sigDetail = "IV near historical vol — reasonable premiums";
    }}
    ivContextHtml = `<div style="font-size:12px;background:${{sigBg}};color:${{sigColor}};border-radius:5px;padding:5px 10px;margin-bottom:8px;"><b>${{sigLabel}}</b> <span style="font-weight:400;">${{sigDetail}}</span></div>`;
  }}

  let histHtml = "";
  if (d.cc_history && d.cc_history.count > 0) {{
    const h = d.cc_history;
    const netColor = h.total_net >= 0 ? "#155724" : "#721c24";
    const assignedStr = h.assigned_count > 0 ? ` · ${{h.assigned_count}} assigned` : "";
    histHtml = `<div style="font-size:12px;color:#555;background:#f4f6f9;border-radius:5px;padding:5px 10px;margin-bottom:8px;">📋 Past ${{h.count}} CC${{h.count > 1 ? "s" : ""}} on ${{d.ticker}}: <b style="color:${{netColor}}">${{h.total_net >= 0 ? "+" : "-"}}$${{Math.abs(h.total_net).toFixed(2)}} net</b>${{assignedStr}}</div>`;
  }}

  const openStrikesSet = new Set((d.open_calls || []).map(oc => oc.strike + "|" + oc.expiry));

  const meta = `
    <div style="display:flex;gap:24px;flex-wrap:wrap;margin-bottom:14px;font-size:13px;">
      <span>Current <b>${{fmt(d.current_price)}}</b></span>
      <span>Avg Cost/Share <b>${{fmt(d.avg_cost)}}</b></span>
      <span>Gain <b style="color:${{gainColor}}">${{d.gain_pct >= 0 ? "+" : ""}}${{pct(d.gain_pct)}}</b></span>
      <span>52w High <b style="color:${{w52Color}}">${{fmt(d.week52_high)}}</b> <span style="color:#aaa;font-size:11px;">${{d.week52_high_dt}}</span></span>
      <span>Min Strike <b>${{fmt(d.strike_floor)}}</b> <span style="color:#888;font-size:11px;">(${{floorNote}})</span></span>
      ${{hvHtml}}
    </div>`;

  const noteHtml = d.note
    ? `<div style="background:#fff8f0;border:1px solid #f5cba7;border-radius:6px;
                   padding:9px 12px;margin-bottom:12px;font-size:12px;color:#7d5a00;">
        ${{d.note}}
       </div>`
    : "";

  const tightRecs      = d.tight_recs || [];
  const tightCount     = tightRecs.length;
  const floorFailRecs  = d.floor_fail_recs || [];
  const floorFailCount = floorFailRecs.length;
  const hasRecs        = d.recs && d.recs.length > 0;
  const bestRecs       = tightRecs.filter(r => r.passes_floor !== false);
  const bestCount      = bestRecs.length;
  const autoMode       = bestCount > 0 ? 'best' : (!hasRecs && tightCount > 0) ? 'tight' : 'all';
  const autoOpenFail   = false;

  if (!hasRecs && tightCount === 0 && floorFailCount === 0) {{
    return meta + noteHtml + `<p style="color:#888;font-size:13px;">No qualifying contracts found.</p>`;
  }}

  function _ccRow(r, i, rowClass, initDisplay) {{
    const spread      = r.spread_width != null ? r.spread_width : (r.ask - r.bid);
    const isLive      = openStrikesSet.has(r.strike + "|" + r.expiration);
    const floorFail   = r.passes_floor === false;
    const rowBg       = floorFail      ? "background:#fafafa;"
                      : isLive         ? "background:#f0fff4;"
                      : r.has_avoid    ? "background:#fff5f5;"
                      : r.has_caution  ? "background:#fffbf0;"
                      : i === 0        ? "background:#f0f7ff;"
                      : "";
    const spreadColor = spread <= 0.10 ? "#27ae60" : spread <= 0.25 ? "#e67e22" : "#e74c3c";
    const plColor     = r.profit_if_called >= 10 ? "#27ae60" : "#e67e22";
    const alphaColor  = r.cc_alpha > 0 ? "#27ae60" : r.cc_alpha < -0.5 ? "#e74c3c" : "#e67e22";
    const regretColor = r.regret_prob < 0.10 ? "#27ae60" : r.regret_prob < 0.20 ? "#e67e22" : "#e74c3c";
    const scoreColor  = r.score >= 70 ? "#27ae60" : r.score >= 45 ? "#e67e22" : "#aaa";

    let blackout = "";
    if (r.has_avoid)   {{ blackout = `<div style="margin-top:4px;font-size:10px;font-weight:700;color:#c8102e;">📵 AVOID</div>`; }}
    else if (r.has_caution) {{ blackout = `<div style="margin-top:4px;font-size:10px;font-weight:700;color:#e67e22;">⚠️ CAUTION</div>`; }}

    const floorBadge = floorFail
      ? `<div style="margin-top:3px;font-size:10px;color:#aaa;">⚠ below profit floor</div>` : "";

    const riskLines = (r.risk_events || []).map(e => {{
      const color = e.severity === "avoid" ? "#c8102e" : "#e67e22";
      const icon  = e.severity === "avoid" ? "📵" : "⚠️";
      return `<div style="font-size:10px;color:${{color}};margin-top:2px;">${{icon}} ${{e.label.replace(/^[📵⚠️\\s]+/, "")}}</div>`;
    }}).join("");

    const liveBadge = isLive
      ? `<span style="font-size:10px;font-weight:700;color:#27ae60;margin-left:5px;background:#d5f5e3;padding:1px 5px;border-radius:3px;">LIVE</span>` : "";
    const logBtn = isLive ? "" :
      `<button onclick="prefillCCLog('${{d.ticker}}', ${{contracts}}, ${{r.strike}}, '${{r.expiration}}', ${{r.mid}})"
         style="font-size:10px;padding:2px 7px;background:#f0f7ff;border:1px solid #6c5ce7;border-radius:4px;cursor:pointer;color:#6c5ce7;font-weight:600;margin-top:4px;display:block;">
         Log →
       </button>`;

    const displayStyle = initDisplay === 'none' ? 'display:none;' : '';
    return `<tr class="${{rowClass}}" style="${{displayStyle}}${{rowBg}}border-bottom:1px solid #f2f4f7;">
      <td style="padding:8px 10px;">
        <span style="font-weight:${{i===0?"700":"400"}}">${{r.expiration}}</span>${{liveBadge}}
        ${{blackout}}${{floorBadge}}
        ${{riskLines}}
        ${{logBtn}}
      </td>
      <td style="padding:8px 10px;">${{fmt(r.strike)}}</td>
      <td style="padding:8px 10px;color:#7f8c8d;">${{r.dte}}d</td>
      <td style="padding:8px 10px;">${{fmt(r.bid)}}</td>
      <td style="padding:8px 10px;">${{fmt(r.ask)}}</td>
      <td style="padding:8px 10px;font-weight:600;color:${{spreadColor}};">${{fmt(spread)}}</td>
      <td style="padding:8px 10px;font-weight:600;">${{fmt(r.mid)}}</td>
      <td style="padding:8px 10px;">${{pct(r.premium_pct)}}</td>
      <td style="padding:8px 10px;font-weight:700;color:#1a2340;">${{pct(r.annualized_ret)}}</td>
      <td style="padding:8px 10px;font-weight:700;color:${{plColor}};">+${{pct(r.profit_if_called)}}</td>
      <td style="padding:8px 10px;color:${{!r.delta ? '#aaa' : r.delta < 0.20 ? '#27ae60' : r.delta < 0.35 ? '#e67e22' : '#e74c3c'}};">${{r.delta ? r.delta.toFixed(2) : '—'}}</td>
      <td style="padding:8px 10px;color:${{r.itm_prob_real == null ? '#aaa' : r.itm_prob_real < 0.20 ? '#27ae60' : r.itm_prob_real < 0.35 ? '#e67e22' : '#e74c3c'}};">${{r.itm_prob_real != null ? (r.itm_prob_real * 100).toFixed(1) + "%" : "—"}}</td>
      <td style="padding:8px 10px;color:#aaa;font-size:11px;">${{r.open_interest ?? "—"}}</td>
      <td style="padding:8px 10px;font-weight:700;color:${{alphaColor}};">${{r.cc_alpha != null ? (r.cc_alpha >= 0 ? "+" : "") + r.cc_alpha.toFixed(2) : "—"}}</td>
      <td style="padding:8px 10px;font-weight:600;color:${{regretColor}};">${{r.regret_prob != null ? (r.regret_prob * 100).toFixed(1) + "%" : "—"}}</td>
      <td style="padding:8px 10px;font-weight:700;color:${{scoreColor}};">${{r.score != null ? r.score.toFixed(0) : "—"}}</td>
      <td style="padding:8px 10px;font-weight:700;color:${{r.opp_score == null ? '#aaa' : r.opp_score >= 65 ? '#27ae60' : r.opp_score >= 40 ? '#e67e22' : '#aaa'}};">${{r.opp_score != null ? r.opp_score.toFixed(0) : "—"}}</td>
    </tr>`;
  }}

  const allRows   = (d.recs || []).map((r, i) => _ccRow(r, i, 'cc-row-all',   autoMode === 'all'   ? '' : 'none')).join('');
  const tightRows = tightRecs.map((r, i)       => _ccRow(r, i, 'cc-row-tight', autoMode === 'tight' ? '' : 'none')).join('');
  const bestRows  = bestRecs.map((r, i)         => _ccRow(r, i, 'cc-row-best',  autoMode === 'best'  ? '' : 'none')).join('');
  const failRows  = floorFailRecs.map((r, i)   => _ccRow(r, i, 'cc-row-fail',  autoOpenFail         ? '' : 'none')).join('');

  const _btnStyle = (color, active) =>
    `font-size:12px;padding:4px 12px;border-radius:14px;border:1.5px solid ${{color}};cursor:pointer;` +
    `font-weight:${{active?'700':'600'}};background:${{active?color:'#fff'}};color:${{active?'#fff':color}};`;
  const allBtnStyle   = _btnStyle('#6c5ce7', autoMode === 'all');
  const tightBtnStyle = _btnStyle('#27ae60', autoMode === 'tight');
  const bestBtnStyle  = _btnStyle('#1a7ab5', autoMode === 'best');

  const filterBar = `
    <div style="display:flex;align-items:center;gap:6px;margin-bottom:10px;flex-wrap:wrap;">
      <span style="font-size:12px;color:#888;font-weight:600;">Show:</span>
      <button id="cc-filter-all" onclick="setCCSpreadFilter('all')" style="${{allBtnStyle}}">
        Qualifying (${{(d.recs || []).length}})
      </button>
      <button id="cc-filter-tight" onclick="setCCSpreadFilter('tight')" style="${{tightBtnStyle}}">
        Liquid (${{tightCount}})
      </button>
      ${{bestCount > 0 ? `<button id="cc-filter-best" onclick="setCCSpreadFilter('best')" style="${{bestBtnStyle}}">Best (${{bestCount}})</button>` : ''}}
      <span id="cc-tight-none" style="display:${{(autoMode==='tight' && tightCount===0)?'':'none'}};font-size:11px;color:#e74c3c;">
        No liquid contracts for this ticker.
      </span>
    </div>`;

  const footerAllStyle   = `display:${{autoMode === 'all'   ? '' : 'none'}};`;
  const footerTightStyle = `display:${{autoMode === 'tight' ? '' : 'none'}};`;
  const footerBestStyle  = `display:${{autoMode === 'best'  ? '' : 'none'}};`;

  const failChevron = autoOpenFail ? '▼' : '▶';
  const failHdrHtml = floorFailCount > 0 ? `
    <tr id="cc-sec-hdr-fail" class="cc-sec-hdr" style="${{autoMode !== 'all' ? 'display:none;' : ''}}background:#f8f8f8;cursor:pointer;" onclick="toggleCCFloorFail()">
      <td colspan="17" style="padding:6px 10px;font-size:11px;color:#aaa;font-weight:600;">
        <span class="cc-chevron">${{failChevron}}</span> Below profit floor (${{floorFailCount}})
      </td>
    </tr>` : '';

  return meta + ivContextHtml + histHtml + filterBar + `
    <div style="overflow-x:auto;">
    <table style="width:100%;border-collapse:collapse;font-size:13px;">
      <thead><tr style="background:#f4f6f9;">
        <th style="padding:7px 10px;text-align:left;color:#7f8c8d;font-size:11px;text-transform:uppercase;">Expiry</th>
        <th style="padding:7px 10px;text-align:left;color:#7f8c8d;font-size:11px;text-transform:uppercase;">Strike</th>
        <th style="padding:7px 10px;text-align:left;color:#7f8c8d;font-size:11px;text-transform:uppercase;">DTE</th>
        <th style="padding:7px 10px;text-align:left;color:#7f8c8d;font-size:11px;text-transform:uppercase;">Bid</th>
        <th style="padding:7px 10px;text-align:left;color:#7f8c8d;font-size:11px;text-transform:uppercase;">Ask</th>
        <th style="padding:7px 10px;text-align:left;color:#7f8c8d;font-size:11px;text-transform:uppercase;" title="Bid-ask spread. Green ≤$0.10, yellow ≤$0.25, red &gt;$0.25.">Spread</th>
        <th style="padding:7px 10px;text-align:left;color:#7f8c8d;font-size:11px;text-transform:uppercase;">Mid</th>
        <th style="padding:7px 10px;text-align:left;color:#7f8c8d;font-size:11px;text-transform:uppercase;">Prem%</th>
        <th style="padding:7px 10px;text-align:left;color:#7f8c8d;font-size:11px;text-transform:uppercase;">Ann%</th>
        <th style="padding:7px 10px;text-align:left;color:#7f8c8d;font-size:11px;text-transform:uppercase;">P/L if Called</th>
        <th style="padding:7px 10px;text-align:left;color:#7f8c8d;font-size:11px;text-transform:uppercase;" title="Option delta (rate of price change per $1 stock move). Not an exact assignment probability.">Delta</th>
        <th style="padding:7px 10px;text-align:left;color:#7f8c8d;font-size:11px;text-transform:uppercase;" title="Estimated probability stock closes above strike at expiry under real-world drift model. Lower = safer for sellers.">eITM%</th>
        <th style="padding:7px 10px;text-align:left;color:#7f8c8d;font-size:11px;text-transform:uppercase;">OI</th>
        <th style="padding:7px 10px;text-align:left;color:#6c5ce7;font-size:11px;text-transform:uppercase;" title="Expected premium minus expected upside surrendered (real-world drift). Positive = CC beats holding.">CC Alpha $</th>
        <th style="padding:7px 10px;text-align:left;color:#6c5ce7;font-size:11px;text-transform:uppercase;" title="P(S_T > K + premium): probability the CC underperforms simply holding the stock.">Regret %</th>
        <th style="padding:7px 10px;text-align:left;color:#6c5ce7;font-size:11px;text-transform:uppercase;" title="Multi-factor score within this ticker (25% CC Alpha + 15% each: yield, IV richness, liquidity, upside room, inverse regret). Not comparable across tickers.">Score</th>
        <th style="padding:7px 10px;text-align:left;color:#e67e22;font-size:11px;text-transform:uppercase;" title="Opportunity Score — cross-ticker comparable. Uses fixed absolute scales (not percentile ranks within this ticker). Compare across your holdings.">OppScore</th>
      </tr></thead>
      <tbody>${{allRows}}${{failHdrHtml}}${{failRows}}${{tightRows}}${{bestRows}}</tbody>
    </table>
    </div>
    <p id="cc-footer-all" style="font-size:11px;color:#aaa;margin-top:8px;${{footerAllStyle}}"><b>Qualifying</b> — passes profit floor (K + prem ≥ max(cost×1.10, price)), any spread width. Top ${{(d.recs||[]).length}} ranked by <b style="color:#6c5ce7">Score</b> (within-ticker percentile — not comparable across stocks). Spread color: <b style="color:#27ae60">green</b> ≤$0.10 · <b style="color:#e67e22">yellow</b> ≤$0.25 · <b style="color:#e74c3c">red</b> &gt;$0.25.</p>
    <p id="cc-footer-tight" style="font-size:11px;color:#aaa;margin-top:8px;${{footerTightStyle}}"><b>Liquid</b> — tight bid-ask spread (≤$0.25), easier to fill at a good price. Ranked by <b style="color:#e67e22">OppScore</b>. May include contracts below the profit floor (marked ⚠).</p>
    <p id="cc-footer-best" style="font-size:11px;color:#aaa;margin-top:8px;${{footerBestStyle}}"><b>Best</b> — passes profit floor <i>and</i> has a tight spread (≤$0.25). The intersection of Qualifying and Liquid, ranked by <b style="color:#e67e22">OppScore</b>.</p>
    ${{noteHtml}}`;
}}

// ── Sticky table headers ────────────────────────────────────────────────────
// Creates a fixed-position ghost thead that mirrors the real thead when the
// user scrolls past it.  The ghost is a clip-div (overflow:hidden) containing
// an inner table so that horizontal scrolling inside the scroll-wrapper is
// reflected via translateX — columns track the live table exactly.
window.addEventListener("load", function() {{
  // [theadId, scrollWrapperId or null (use thead's closest table parent)]
  const TABLES = [
    ["holdings-thead",     "holdings-scroll-wrap"],
    ["div-thead",          null],
    ["screener-thead",     null],
    ["cc-tracker-thead",   null],
  ];

  const ghosts = {{}};

  function getScrollParent(thead, wrapperId) {{
    return (wrapperId && document.getElementById(wrapperId))
      || thead.closest("div[style*='overflow-x']")
      || thead.closest(".table-scroll")
      || thead.parentElement.parentElement;
  }}

  function makeOrUpdateGhost(id, thead, wrapperId) {{
    const parent     = getScrollParent(thead, wrapperId);
    const wrapRect   = parent.getBoundingClientRect();
    const scrollLeft = parent.scrollLeft || 0;

    if (!ghosts[id]) {{
      // Clip div — overflow:hidden keeps ghost within the visible scroll area
      const clip = document.createElement("div");
      clip.id = id + "-ghost";
      clip.style.cssText =
        "position:fixed;top:0;z-index:200;overflow:hidden;background:#fff;" +
        "box-shadow:0 2px 6px rgba(0,0,0,.12);pointer-events:none;";

      // Inner table — full natural width, shifted by scrollLeft
      const g = document.createElement("table");
      g.style.cssText = "background:#fff;border-collapse:collapse;";
      g.appendChild(thead.cloneNode(true));
      const liveThs  = thead.querySelectorAll("th");
      const ghostThs = g.querySelectorAll("th");
      liveThs.forEach((th, i) => {{
        if (ghostThs[i]) ghostThs[i].style.width = th.offsetWidth + "px";
      }});
      clip.appendChild(g);
      document.body.appendChild(clip);
      ghosts[id] = clip;

      // Keep columns in sync during horizontal scrolling
      parent.addEventListener("scroll", function() {{
        const c = ghosts[id];
        if (!c) return;
        const tbl = c.querySelector("table");
        if (tbl) tbl.style.transform = "translateX(-" + parent.scrollLeft + "px)";
      }}, {{ passive: true }});
    }}

    ghosts[id].style.left  = wrapRect.left + "px";
    ghosts[id].style.width = wrapRect.width + "px";
    const innerTable = ghosts[id].querySelector("table");
    if (innerTable) innerTable.style.transform = "translateX(-" + scrollLeft + "px)";
  }}

  function removeGhost(id) {{
    if (ghosts[id]) {{ ghosts[id].remove(); delete ghosts[id]; }}
  }}

  function onScroll() {{
    TABLES.forEach(([theadId, wrapperId]) => {{
      const thead = document.getElementById(theadId);
      if (!thead) return;
      const theadRect = thead.getBoundingClientRect();
      const table     = thead.closest("table");
      const tableRect = table ? table.getBoundingClientRect() : theadRect;
      if (theadRect.top < 0 && tableRect.bottom > 40) {{
        makeOrUpdateGhost(theadId, thead, wrapperId);
      }} else {{
        removeGhost(theadId);
      }}
    }});
  }}

  window.addEventListener("scroll", onScroll, {{ passive: true }});
  window.addEventListener("resize", onScroll,  {{ passive: true }});
}});

async function refreshDashboard() {{
  const btn = document.getElementById("refreshBtn");
  btn.textContent = "Refreshing…";
  btn.disabled = true;
  try {{
    const res = await fetch("/api/refresh-dashboard", {{method:"POST"}});
    if (!res.ok) throw new Error("start failed");
    const d = await res.json();
    if (!d.ok) throw new Error(d.error || "start failed");
    // Poll the background job so we don't hold the connection open through Tailscale
    const jobId = d.job_id;
    while (true) {{
      await new Promise(r => setTimeout(r, 2000));
      let poll;
      try {{
        const pr = await fetch(`/api/analysis-job/${{jobId}}`);
        poll = await pr.json();
      }} catch (_) {{ continue; }}
      if (poll.progress) btn.textContent = poll.progress.replace("Running ", "").replace("…", "…");
      if (poll.status === "done") {{
        btn.textContent = "Done — reloading…";
        setTimeout(() => window.location.href = window.location.pathname + "?t=" + Date.now(), 800);
        return;
      }}
      if (poll.status === "error") throw new Error(poll.error || "refresh failed");
    }}
  }} catch(e) {{
    btn.textContent = "↻ Refresh Data";
    btn.disabled = false;
    alert("Refresh failed: " + e.message);
  }}
}}

// ── Tax Loss Harvesting ────────────────────────────────────────────────────
let _tlhData = null;
let _currentYearTax = {{ stGain: 0, ltGain: 0, stTax: 0, ltTax: 0, totTax: 0 }};

function openTLH() {{
  const overlay = document.getElementById("tlh-overlay");
  overlay.style.display = "flex";
  // sync bracket label and rates
  document.getElementById("tlh-bracket-label").textContent = CURRENT_BRACKET.label;
  document.getElementById("tlh-st-rate").textContent = ((CURRENT_BRACKET.ordinary + CURRENT_BRACKET.niit) * 100).toFixed(1) + "%";
  document.getElementById("tlh-lt-rate").textContent = ((CURRENT_BRACKET.qualified + CURRENT_BRACKET.niit) * 100).toFixed(1) + "%";
  // sync current tax bill (recompute so bracket matches)
  _updateTaxBillKPI();
  const curTaxEl = document.getElementById("tlh-current-tax");
  if (curTaxEl) {{
    curTaxEl.textContent = _currentYearTax.totTax > 0
      ? "$" + Math.round(_currentYearTax.totTax).toLocaleString("en-US")
      : "$0";
  }}
  if (_tlhData) {{ tlhRender(_tlhData); return; }}
  fetch("/api/tlh-analysis")
    .then(r => r.json())
    .then(d => {{
      _tlhData = d;
      tlhRender(d);
    }})
    .catch(e => {{
      document.getElementById("tlh-loading").style.display = "none";
      document.getElementById("tlh-error").style.display = "block";
      document.getElementById("tlh-error").textContent = "Failed to load: " + e;
    }});
}}

function closeTLH() {{ document.getElementById("tlh-overlay").style.display = "none"; }}
function tlhOverlayClick(e) {{ if (e.target === document.getElementById("tlh-overlay")) closeTLH(); }}

{REVIEW_JS}
// ── All Tax Transactions Modal ────────────────────────────────────────────
function openTxnModal() {{
  const yearFilter = document.getElementById("gains-year-filter")?.value || "cur";
  const curYear    = new Date().getFullYear().toString();
  const stRate     = (parseFloat(document.getElementById("tax-st-rate")?.value) || 35) / 100;
  const ltRate     = (parseFloat(document.getElementById("tax-lt-rate")?.value) || 20) / 100;
  const niit       = document.getElementById("tax-niit")?.checked ? 0.038 : 0;
  const fmt2       = v => "$" + Math.abs(v).toLocaleString("en-US", {{minimumFractionDigits:2, maximumFractionDigits:2}});
  const fmtGain    = v => (v >= 0 ? "+" : "−") + fmt2(v);
  const gainColor  = v => v >= 0 ? "#27ae60" : "#e74c3c";

  const PRIOR_ST_2026 = 5288.53;
  const typeLabels = {{ expired:"EXPIRED", buyback:"BUYBACK", assigned:"ASSIGNED", closed:"CC CLOSE" }};
  const typeBg     = {{ expired:"background:#fff8e1;color:#8a6d00;border:1px solid #ffe082",
                        buyback:"background:#f4f6f9;color:#555;border:1px solid #dde",
                        assigned:"background:#fff0f0;color:#c8102e;border:1px solid #fcc",
                        closed:"background:#f4f6f9;color:#555;border:1px solid #dde" }};

  // Build unified list
  const txns = [];

  // 1. Stock sales
  let sells = Object.values(_allSells).flat();
  if (yearFilter === "cur") sells = sells.filter(s => s.sell_date?.startsWith(curYear));
  for (const s of sells) {{
    const lotStr = (s.fifo_detail || []).map(a =>
      `${{a.shares}}sh@$${{a.cost_per_share?.toFixed(2)}} ${{a.term}}`).join(" · ");
    txns.push({{
      typeBadge: `<span style="background:#eef2ff;color:#3a56d4;border:1px solid #c5d0f5;border-radius:3px;padding:1px 6px;font-size:9px;font-weight:700;">STOCK</span>`,
      ticker:    s.ticker,
      date:      s.sell_date || "—",
      detail:    `${{s.shares_sold?.toLocaleString("en-US",{{maximumFractionDigits:4}})}} sh @ $${{s.sell_price?.toFixed(2)}}`,
      total:     s.realized_gain || 0,
      st:        s.st_gain || 0,
      lt:        s.lt_gain || 0,
      notes:     lotStr || s.notes || "",
    }});
  }}

  // 2. CC tax adjustments (cash premiums remain in the position ledger)
  const ccClosed = _allCCPositions.filter(p =>
    p.status !== "open" && p.net_premium != null &&
    (yearFilter === "all" || p.closed_date?.startsWith(curYear))
  );
  for (const p of ccClosed) {{
    const ct  = p.close_type || "closed";
    const bg  = typeBg[ct] || typeBg.closed;
    const lbl = typeLabels[ct] || "CC";
    txns.push({{
      typeBadge: `<span style="border-radius:3px;padding:1px 6px;font-size:9px;font-weight:700;${{bg}}">${{lbl}}</span>`,
      ticker:    p.ticker,
      date:      p.closed_date || "—",
      detail:    `${{p.contracts}}× $${{p.strike.toFixed(2)}} call · exp ${{p.expiry}}`,
      total:     (p.tax_st ?? p.net_premium) + (p.tax_lt || 0),
      st:        p.tax_st ?? p.net_premium,
      lt:        p.tax_lt || 0,
      reviewId: p.review_key ? Number(p.id) : null, reviewed: !!p.review_source,
      notes:     [p.notes, p.tax_review, p.tax_proceeds && "Stock proceeds $" + p.tax_proceeds.toFixed(2),
                  p.tax_deferred && "Deferred $" + p.tax_deferred.toFixed(2)].filter(Boolean).join(" · "),
    }});
  }}

  // 3. Prior-year ST lump (current year view only)
  if (yearFilter === "cur" && String(curYear) === "2026" && PRIOR_ST_2026 > 0) {{
    txns.push({{
      typeBadge: `<span style="background:#fff8e1;color:#8a6d00;border:1px solid #ffe082;border-radius:3px;padding:1px 6px;font-size:9px;font-weight:700;">PRIOR ST</span>`,
      ticker:    "—",
      date:      "pre-tracker",
      detail:    "Prior 2026 ST gains (pre-tracker lump)",
      total:     PRIOR_ST_2026,
      st:        PRIOR_ST_2026,
      lt:        0,
      notes:     "Unvalidated · review source records",
    }});
  }}

  // Sort by date desc (pre-tracker sorts last)
  txns.sort((a, b) => b.date.localeCompare(a.date));

  // Totals
  const totST   = txns.reduce((s, t) => s + t.st, 0);
  const totLT   = txns.reduce((s, t) => s + t.lt, 0);
  const totAll  = txns.reduce((s, t) => s + t.total, 0);
  const totTax  = totST * (stRate + niit) + totLT * (ltRate + niit);

  document.getElementById("txn-subtitle").textContent =
    `${{txns.length}} transaction${{txns.length !== 1 ? "s" : ""}} · ${{yearFilter === "cur" ? curYear : "All Time"}} · ST ${{(stRate*100).toFixed(1)}}%${{niit ? " +3.8% NIIT" : ""}} / LT ${{(ltRate*100).toFixed(1)}}%`;

  if (!txns.length) {{
    document.getElementById("txn-modal-content").innerHTML =
      `<div style="padding:40px;text-align:center;color:#aaa;">No transactions recorded${{yearFilter === "cur" ? " for " + curYear : " yet"}}.</div>`;
    document.getElementById("txn-overlay").style.display = "flex";
    return;
  }}

  const rows = txns.map(t => {{
    const rowST  = t.st * (stRate + niit);
    const rowLT  = t.lt * (ltRate + niit);
    const rowTax = rowST + rowLT;
    const rowTaxCell = rowTax > 0
      ? `<span style="color:#c0392b;font-weight:600;">~${{fmt2(rowTax)}}</span>`
      : rowTax < 0
        ? `<span style="color:#27ae60;font-weight:600;" title="Tax offset from this loss">saves ~${{fmt2(-rowTax)}}</span>`
        : "—";
    return `<tr style="border-bottom:1px solid #f5f5f5;">
      <td style="padding:7px 8px;">${{t.typeBadge}}</td>
      <td style="padding:7px 8px;font-weight:600;">${{t.ticker}}</td>
      <td style="padding:7px 8px;color:#555;white-space:nowrap;">${{t.date}}</td>
      <td style="padding:7px 8px;font-size:11px;color:#555;">${{t.detail}}</td>
      <td style="padding:7px 8px;font-weight:700;color:${{gainColor(t.total)}};">${{fmtGain(t.total)}}</td>
      <td style="padding:7px 8px;color:${{t.st !== 0 ? gainColor(t.st) : "#ccc"}};">${{t.st !== 0 ? fmtGain(t.st) : "—"}}</td>
      <td style="padding:7px 8px;color:${{t.lt !== 0 ? gainColor(t.lt) : "#ccc"}};">${{t.lt !== 0 ? fmtGain(t.lt) : "—"}}</td>
      <td style="padding:7px 8px;">${{rowTaxCell}}</td>
      <td style="padding:7px 8px;font-size:10px;color:#aaa;max-width:200px;">${{t.notes}}
        ${{t.reviewId ? `<button class="reviewLink" onclick="closeTxnModal();openLossReviews(${{t.reviewId}})">${{t.reviewed?'Reviewed':'Review'}}</button>` : ""}}</td>
    </tr>`;
  }}).join("");

  const totRow = `<tr style="background:#f4f6f9;font-weight:700;border-top:2px solid #dde;">
    <td colspan="4" style="padding:8px;font-size:11px;color:#555;">TOTAL · ${{txns.length}} transaction${{txns.length!==1?"s":""}}</td>
    <td style="padding:8px;color:${{gainColor(totAll)}};">${{fmtGain(totAll)}}</td>
    <td style="padding:8px;color:${{gainColor(totST)}};">${{fmtGain(totST)}}</td>
    <td style="padding:8px;color:${{totLT !== 0 ? gainColor(totLT) : "#ccc"}};">${{totLT !== 0 ? fmtGain(totLT) : "—"}}</td>
    <td style="padding:8px;color:${{totTax > 0 ? "#c0392b" : totTax < 0 ? "#27ae60" : "#aaa"}};">${{totTax > 0 ? "~" + fmt2(totTax) : totTax < 0 ? "saves ~" + fmt2(-totTax) : "—"}}</td>
    <td style="padding:8px;"></td>
  </tr>`;

  document.getElementById("txn-modal-content").innerHTML = `
    <div style="overflow-x:auto;">
      <table style="width:100%;border-collapse:collapse;font-size:13px;">
        <thead><tr style="background:#f4f6f9;text-align:left;">
          <th style="padding:6px 8px;font-size:10px;color:#888;text-transform:uppercase;">Type</th>
          <th style="padding:6px 8px;font-size:10px;color:#888;text-transform:uppercase;">Ticker</th>
          <th style="padding:6px 8px;font-size:10px;color:#888;text-transform:uppercase;">Date</th>
          <th style="padding:6px 8px;font-size:10px;color:#888;text-transform:uppercase;">Detail</th>
          <th style="padding:6px 8px;font-size:10px;color:#888;text-transform:uppercase;">Total G/L</th>
          <th style="padding:6px 8px;font-size:10px;color:#888;text-transform:uppercase;">ST</th>
          <th style="padding:6px 8px;font-size:10px;color:#888;text-transform:uppercase;">LT</th>
          <th style="padding:6px 8px;font-size:10px;color:#888;text-transform:uppercase;">Est. Tax</th>
          <th style="padding:6px 8px;font-size:10px;color:#888;text-transform:uppercase;">Notes / Lots</th>
        </tr></thead>
        <tbody>${{rows}}${{totRow}}</tbody>
      </table>
    </div>
    <div style="font-size:10px;color:#bbb;margin-top:10px;">
      Federal only · ST ${{(stRate*100).toFixed(1)}}%${{niit?" +3.8% NIIT":""}} / LT ${{(ltRate*100).toFixed(1)}}%${{niit?" +3.8% NIIT":""}} · does not include state taxes · consult a tax advisor
    </div>`;

  document.getElementById("txn-overlay").style.display = "flex";
}}

function closeTxnModal() {{ document.getElementById("txn-overlay").style.display = "none"; }}
function txnOverlayClick(e) {{ if (e.target === document.getElementById("txn-overlay")) closeTxnModal(); }}

function tlhFmt(v) {{
  const abs = Math.abs(v);
  const s = "$" + abs.toLocaleString("en-US", {{minimumFractionDigits:0, maximumFractionDigits:0}});
  return v < 0 ? "-" + s : "+" + s;
}}
function tlhMoney(v) {{
  return "$" + Math.abs(v).toLocaleString("en-US", {{minimumFractionDigits:0, maximumFractionDigits:0}});
}}

function tlhRender(data) {{
  document.getElementById("tlh-loading").style.display = "none";
  document.getElementById("tlh-content").style.display = "block";

  const tbody = document.getElementById("tlh-tbody");
  tbody.innerHTML = "";

  (data.positions || []).forEach((pos, i) => {{
    const isLoss = pos.total_pnl < 0;
    const pnlColor = pos.total_pnl < -0.01 ? "#e74c3c" : pos.total_pnl > 0.01 ? "#27ae60" : "#888";

    // Main position row
    const tr = document.createElement("tr");
    tr.style.borderBottom = "1px solid #f0f3f8";
    tr.style.transition = "background .1s";
    tr.onmouseenter = () => tr.style.background = "#f8fafd";
    tr.onmouseleave = () => tr.style.background = "";
    tr.innerHTML = `
      <td style="padding:10px 6px;text-align:left;">
        <label style="display:flex;align-items:center;gap:8px;cursor:pointer;">
          <input type="checkbox" class="tlh-pos-check" data-idx="${{i}}" onchange="tlhCalc()"
            ${{isLoss ? "checked" : ""}}
            style="cursor:pointer;width:14px;height:14px;">
          <span style="font-weight:700;color:#1a2340;">${{pos.ticker}}</span>
        </label>
      </td>
      <td style="padding:10px 6px;text-align:right;color:#444;">${{pos.total_shares.toLocaleString()}}</td>
      <td style="padding:10px 6px;text-align:right;color:#444;">$${{pos.avg_cost.toFixed(2)}}</td>
      <td style="padding:10px 6px;text-align:right;color:#444;">$${{pos.price.toFixed(2)}}</td>
      <td style="padding:10px 6px;text-align:right;color:#444;">$${{pos.total_value.toLocaleString("en-US",{{maximumFractionDigits:0}})}}</td>
      <td style="padding:10px 6px;text-align:right;color:${{pos.st_pnl < 0 ? "#e74c3c" : pos.st_pnl > 0 ? "#27ae60" : "#888"}};">${{pos.st_pnl !== 0 ? tlhFmt(pos.st_pnl) : "—"}}</td>
      <td style="padding:10px 6px;text-align:right;color:${{pos.lt_pnl < 0 ? "#e74c3c" : pos.lt_pnl > 0 ? "#27ae60" : "#888"}};">${{pos.lt_pnl !== 0 ? tlhFmt(pos.lt_pnl) : "—"}}</td>
      <td style="padding:10px 6px;text-align:right;font-weight:600;color:${{pnlColor}};">${{tlhFmt(pos.total_pnl)}}</td>
      <td style="padding:10px 6px;text-align:center;">
        <button onclick="tlhToggleLots(${{i}})" style="font-size:11px;background:#f0f3f8;border:none;border-radius:4px;padding:3px 8px;cursor:pointer;color:#555;" title="Show lots">
          ${{pos.lots.length}} lot${{pos.lots.length !== 1 ? "s" : ""}} ▾
        </button>
      </td>`;
    tbody.appendChild(tr);

    // Expandable lots sub-rows (hidden by default)
    const lotsRow = document.createElement("tr");
    lotsRow.id = `tlh-lots-${{i}}`;
    lotsRow.style.display = "none";
    const lotsCell = document.createElement("td");
    lotsCell.colSpan = 9;
    lotsCell.style.padding = "0 6px 12px 28px";
    lotsCell.innerHTML = `<table style="width:100%;font-size:12px;border-collapse:collapse;color:#555;">
      <tr style="color:#aaa;font-size:10px;text-transform:uppercase;">
        <th style="padding:4px 6px;text-align:left;">Date</th>
        <th style="padding:4px 6px;text-align:right;">Days Held</th>
        <th style="padding:4px 6px;text-align:right;">Type</th>
        <th style="padding:4px 6px;text-align:right;">Shares</th>
        <th style="padding:4px 6px;text-align:right;">Cost/sh</th>
        <th style="padding:4px 6px;text-align:right;">Basis</th>
        <th style="padding:4px 6px;text-align:right;">Mkt Value</th>
        <th style="padding:4px 6px;text-align:right;">P&L</th>
      </tr>
      ${{pos.lots.map(l => `
        <tr style="border-top:1px solid #f5f5f5;">
          <td style="padding:4px 6px;">${{l.purchase_date}}</td>
          <td style="padding:4px 6px;text-align:right;">${{l.days_held}}</td>
          <td style="padding:4px 6px;text-align:right;">
            <span style="background:${{l.is_lt ? "#e8f4e8" : "#fef3e2"}};color:${{l.is_lt ? "#2e7d32" : "#e65100"}};border-radius:3px;padding:1px 6px;font-size:10px;">${{l.is_lt ? "LONG" : "SHORT"}}</span>
          </td>
          <td style="padding:4px 6px;text-align:right;">${{l.shares}}</td>
          <td style="padding:4px 6px;text-align:right;">$${{l.cost_per_share.toFixed(2)}}</td>
          <td style="padding:4px 6px;text-align:right;">$${{l.cost_basis.toLocaleString("en-US",{{maximumFractionDigits:0}})}}</td>
          <td style="padding:4px 6px;text-align:right;">$${{l.mkt_value.toLocaleString("en-US",{{maximumFractionDigits:0}})}}</td>
          <td style="padding:4px 6px;text-align:right;font-weight:600;color:${{l.pnl < 0 ? "#e74c3c" : "#27ae60"}};">${{tlhFmt(l.pnl)}}</td>
        </tr>`).join("")}}
    </table>`;
    lotsRow.appendChild(lotsCell);
    tbody.appendChild(lotsRow);
  }});

  tlhCalc();
}}

function tlhToggleLots(i) {{
  const row = document.getElementById(`tlh-lots-${{i}}`);
  if (!row) return;
  row.style.display = row.style.display === "none" ? "table-row" : "none";
}}

function tlhToggleAll(checked) {{
  document.querySelectorAll(".tlh-pos-check").forEach(cb => cb.checked = checked);
  tlhCalc();
}}

function tlhCalc() {{
  if (!_tlhData) return;
  const positions = _tlhData.positions || [];
  const checks = document.querySelectorAll(".tlh-pos-check");

  let stLoss = 0, stGain = 0, ltLoss = 0, ltGain = 0;
  const selectedLossTickers = [];

  checks.forEach((cb, i) => {{
    if (!cb.checked || i >= positions.length) return;
    const p = positions[i];
    if (p.st_pnl < 0) stLoss += Math.abs(p.st_pnl);
    else stGain += p.st_pnl;
    if (p.lt_pnl < 0) ltLoss += Math.abs(p.lt_pnl);
    else ltGain += p.lt_pnl;
    if (p.total_pnl < 0) selectedLossTickers.push(p.ticker);
  }});

  // display buckets
  document.getElementById("tlh-st-loss").textContent = stLoss > 0 ? "-" + tlhMoney(stLoss) : "$0";
  document.getElementById("tlh-lt-loss").textContent = ltLoss > 0 ? "-" + tlhMoney(ltLoss) : "$0";
  document.getElementById("tlh-st-gain").textContent = stGain > 0 ? "+" + tlhMoney(stGain) : "$0";
  document.getElementById("tlh-lt-gain").textContent = ltGain > 0 ? "+" + tlhMoney(ltGain) : "$0";

  // IRS netting: ST losses offset ST gains first, then LT gains; vice versa
  const stOrdRate  = CURRENT_BRACKET.ordinary + CURRENT_BRACKET.niit;
  const ltQualRate = CURRENT_BRACKET.qualified + CURRENT_BRACKET.niit;

  let netST = stGain - stLoss;
  let netLT = ltGain - ltLoss;

  // cross-netting between ST and LT
  if (netST < 0 && netLT > 0) {{
    const absorb = Math.min(Math.abs(netST), netLT);
    netLT -= absorb;
    netST += absorb;
  }} else if (netLT < 0 && netST > 0) {{
    const absorb = Math.min(Math.abs(netLT), netST);
    netST -= absorb;
    netLT += absorb;
  }}

  // tax impact per bucket (positive = owe more, negative = save)
  const stTaxImpact  = netST * stOrdRate;
  const ltTaxImpact  = netLT * ltQualRate;

  // ordinary income offset: applies only when total net is a loss
  const overallNetLoss = Math.max(0, -(netST + netLT));
  const ordOffset      = Math.min(3000, overallNetLoss);
  const ordBenefit     = ordOffset * stOrdRate;
  const carryForward   = Math.max(0, overallNetLoss - 3000);

  // net tax impact from this harvest: positive = you'll owe MORE, negative = you'll save
  const netTaxImpact = stTaxImpact + ltTaxImpact - ordBenefit;

  // ── display ──────────────────────────────────────────────────────────────

  document.getElementById("tlh-net-st").textContent = netST === 0 ? "—" :
    (netST > 0 ? "+" + tlhMoney(netST) + " owed" : "-" + tlhMoney(Math.abs(netST)) + " saved");
  document.getElementById("tlh-net-st").style.color = netST > 0 ? "#e74c3c" : netST < 0 ? "#27ae60" : "#888";

  document.getElementById("tlh-net-lt").textContent = netLT === 0 ? "—" :
    (netLT > 0 ? "+" + tlhMoney(netLT) + " owed" : "-" + tlhMoney(Math.abs(netLT)) + " saved");
  document.getElementById("tlh-net-lt").style.color = netLT > 0 ? "#e74c3c" : netLT < 0 ? "#27ae60" : "#888";

  const ordRow = document.getElementById("tlh-ordinary-row");
  if (ordBenefit > 0.5) {{
    ordRow.style.display = "flex";
    document.getElementById("tlh-ordinary-save").textContent = "-" + tlhMoney(ordBenefit) + " saved";
  }} else {{ ordRow.style.display = "none"; }}

  const cfRow = document.getElementById("tlh-carryforward-row");
  if (carryForward > 0.5) {{
    cfRow.style.display = "flex";
    document.getElementById("tlh-carryforward").textContent = tlhMoney(carryForward) + " → next year";
  }} else {{ cfRow.style.display = "none"; }}

  // "Harvest tax impact" row — bidirectional
  const impactEl = document.getElementById("tlh-total-savings");
  if (Math.abs(netTaxImpact) < 0.5) {{
    impactEl.textContent = "$0";
    impactEl.style.color = "#888";
  }} else if (netTaxImpact < 0) {{
    // net savings
    impactEl.textContent = "-" + tlhMoney(Math.abs(netTaxImpact));
    impactEl.style.color = "#27ae60";
  }} else {{
    // net additional tax owed
    impactEl.textContent = "+" + tlhMoney(netTaxImpact);
    impactEl.style.color = "#e74c3c";
  }}

  // current tax bill
  const curTaxEl = document.getElementById("tlh-current-tax");
  if (curTaxEl) {{
    curTaxEl.textContent = "$" + Math.round(_currentYearTax.totTax).toLocaleString("en-US");
  }}

  // est. tax after harvest
  const afterTax = Math.max(0, _currentYearTax.totTax + netTaxImpact);
  const afterEl  = document.getElementById("tlh-tax-after");
  if (afterEl) {{
    afterEl.textContent = "$" + Math.round(afterTax).toLocaleString("en-US");
    afterEl.style.color = afterTax > _currentYearTax.totTax ? "#c0392b"   // higher — bad
                        : afterTax < _currentYearTax.totTax ? "#27ae60"   // lower  — good
                        : "#888";
  }}

  // wash sale warning
  const washDiv = document.getElementById("tlh-wash-warning");
  if (selectedLossTickers.length > 0) {{
    washDiv.style.display = "block";
    const today = new Date();
    const washEnd = new Date(today.getTime() + 30 * 24 * 60 * 60 * 1000);
    const washDate = washEnd.toLocaleDateString("en-US", {{month:"short",day:"numeric",year:"numeric"}});
    document.getElementById("tlh-wash-tickers").textContent =
      selectedLossTickers.join(", ") + " — do not repurchase until " + washDate + ". ";
  }} else {{
    washDiv.style.display = "none";
  }}
}}

// ── Invest Chat Panel ─────────────────────────────────────────────────────
(function() {{
  let _icContext = null;  // {{type, id}}
  let _icMessages = [];   // {{role, content}}[]
  let _icStreaming = false;
  let _icReader = null;

  window.openInvestChat = function(contextType, contextId, title, chips) {{
    if (!contextId) return;
    // Close any in-flight stream from previous session
    if (_icReader) {{ try {{ _icReader.cancel(); }} catch(_) {{}} _icReader = null; }}
    _icContext = {{type: contextType, id: contextId}};
    _icMessages = [];
    _icStreaming = false;
    document.getElementById("invest-chat-title").textContent = title || contextId;
    document.getElementById("invest-chat-messages").innerHTML = "";
    document.getElementById("invest-chat-error").style.display = "none";
    document.getElementById("invest-chat-empty").style.display = "";
    document.getElementById("invest-chat-clear").style.display = "none";
    document.getElementById("invest-chat-input").value = "";
    document.getElementById("invest-chat-input").disabled = false;
    document.getElementById("invest-chat-send").disabled = false;

    const chipsEl = document.getElementById("invest-chat-chips");
    chipsEl.innerHTML = "";
    (chips || []).forEach(c => {{
      const btn = document.createElement("button");
      btn.className = "ic-chip";
      btn.textContent = c;
      btn.addEventListener("click", () => window.icSendText(c));
      chipsEl.appendChild(btn);
    }});

    const panel = document.getElementById("invest-chat-panel");
    panel.style.display = "flex";

    const input = document.getElementById("invest-chat-input");
    setTimeout(() => input.focus(), 80);

    document.addEventListener("keydown", _icEscHandler);
  }};

  window.closeInvestChat = function() {{
    if (_icReader) {{ try {{ _icReader.cancel(); }} catch(_) {{}} _icReader = null; }}
    document.getElementById("invest-chat-panel").style.display = "none";
    document.removeEventListener("keydown", _icEscHandler);
  }};

  function _icEscHandler(e) {{
    if (e.key === "Escape") window.closeInvestChat();
  }}

  window.icClear = function() {{
    if (_icReader) {{ try {{ _icReader.cancel(); }} catch(_) {{}} _icReader = null; }}
    _icMessages = [];
    _icStreaming = false;
    document.getElementById("invest-chat-messages").innerHTML = "";
    document.getElementById("invest-chat-error").style.display = "none";
    document.getElementById("invest-chat-empty").style.display = "";
    document.getElementById("invest-chat-clear").style.display = "none";
    document.getElementById("invest-chat-input").disabled = false;
    document.getElementById("invest-chat-send").disabled = false;
    document.getElementById("invest-chat-chips").querySelectorAll(".ic-chip")
      .forEach(b => b.disabled = false);
    document.getElementById("invest-chat-input").focus();
  }};

  window.icSendText = function(text) {{ window.icSend(text); }};

  window.icSend = function(overrideText) {{
    const input = document.getElementById("invest-chat-input");
    const text = (overrideText !== undefined ? overrideText : input.value).trim();
    if (!text || _icStreaming || !_icContext) return;

    document.getElementById("invest-chat-empty").style.display = "none";
    document.getElementById("invest-chat-clear").style.display = "";
    document.getElementById("invest-chat-chips").querySelectorAll(".ic-chip")
      .forEach(b => b.disabled = true);

    _icMessages.push({{role: "user", content: text}});
    input.value = "";
    _icRender();
    _icStream();
  }};

  document.addEventListener("DOMContentLoaded", function() {{
    const input = document.getElementById("invest-chat-input");
    if (input) {{
      input.addEventListener("keydown", function(e) {{
        if (e.key === "Enter" && !e.shiftKey) {{
          e.preventDefault();
          window.icSend();
        }}
      }});
    }}
  }});

  function _icRender() {{
    const wrap = document.getElementById("invest-chat-messages");
    wrap.innerHTML = _icMessages.map((m, i) => {{
      const cls = m.role === "user" ? "ic-msg ic-msg-user" : "ic-msg ic-msg-assistant";
      const cursor = (_icStreaming && i === _icMessages.length - 1 && m.role === "assistant" && !m.content)
        ? '<span class="ic-cursor"></span>' : "";
      return `<div class="${{cls}}">${{_icEsc(m.content)}}${{cursor}}</div>`;
    }}).join("");
    wrap.scrollTop = wrap.scrollHeight;
  }}

  function _icEsc(s) {{
    return (s || "").replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;")
      .replace(/\\n/g,"<br>");
  }}

  async function _icStream() {{
    if (!_icContext) return;
    _icStreaming = true;
    document.getElementById("invest-chat-input").disabled = true;
    document.getElementById("invest-chat-send").disabled = true;
    document.getElementById("invest-chat-error").style.display = "none";

    _icMessages.push({{role: "assistant", content: ""}});
    _icRender();

    let done = false;
    try {{
      const res = await fetch("/api/invest-chat", {{
        method: "POST",
        headers: {{"Content-Type": "application/json"}},
        body: JSON.stringify({{
          context_type: _icContext.type,
          context_id:   _icContext.id,
          messages:     _icMessages.slice(0, -1),  // exclude the empty assistant placeholder
        }}),
      }});

      if (!res.ok) {{
        const err = await res.json().catch(() => ({{error: res.statusText}}));
        throw new Error(err.error || res.statusText);
      }}

      const reader = res.body.getReader();
      _icReader = reader;
      const dec = new TextDecoder();
      let buf = "";

      while (!done) {{
        const {{value, done: streamDone}} = await reader.read();
        if (streamDone) {{ done = true; break; }}
        buf += dec.decode(value, {{stream: true}});
        const lines = buf.split("\\n");
        buf = lines.pop();
        for (const line of lines) {{
          if (!line.startsWith("data: ")) continue;
          const data = JSON.parse(line.slice(6));
          if (data.token) {{
            _icMessages[_icMessages.length - 1].content += data.token;
            _icRender();
          }}
          if (data.done) {{ done = true; break; }}
          if (data.error) {{ throw new Error(data.error); }}
        }}
      }}
    }} catch (err) {{
      // Remove empty assistant placeholder if nothing was received
      if (_icMessages.length && _icMessages[_icMessages.length-1].role === "assistant"
          && !_icMessages[_icMessages.length-1].content) {{
        _icMessages.pop();
      }}
      const errEl = document.getElementById("invest-chat-error");
      errEl.textContent = err.message;
      errEl.style.display = "";
      _icRender();
    }} finally {{
      _icReader = null;
      _icStreaming = false;
      document.getElementById("invest-chat-input").disabled = false;
      document.getElementById("invest-chat-send").disabled = false;
      document.getElementById("invest-chat-chips").querySelectorAll(".ic-chip")
        .forEach(b => b.disabled = false);
      document.getElementById("invest-chat-input").focus();
    }}
  }}
}})();

function toggleMacroDetail(safeId) {{
  var row = document.getElementById('macro-detail-' + safeId);
  if (row) row.style.display = (row.style.display === 'none') ? 'table-row' : 'none';
}}

function toggleThesisHealth(safeId) {{
  var row = document.getElementById('thesis-health-' + safeId);
  if (row) row.style.display = (row.style.display === 'none') ? 'table-row' : 'none';
}}

// ── Candidate Universe ────────────────────────────────────────────────────────
function addCandidate() {{
  var ticker = (document.getElementById('cand-ticker')?.value || '').trim().toUpperCase();
  var notes  = (document.getElementById('cand-notes')?.value  || '').trim() || null;
  var status = document.getElementById('cand-status');
  if (!ticker) {{ document.getElementById('cand-ticker')?.focus(); return; }}
  if (status) status.textContent = 'Tracking…';
  fetch('/api/candidates', {{
    method: 'POST',
    headers: {{'Content-Type': 'application/json'}},
    body: JSON.stringify({{ticker, notes}}),
  }})
    .then(r => r.json())
    .then(d => {{
      if (status) status.textContent = d.ok ? `✓ ${{ticker}} added — fundamentals fetching in background` : `Error: ${{d.error}}`;
      if (d.ok) {{
        document.getElementById('cand-ticker').value = '';
        document.getElementById('cand-notes').value  = '';
        loadCandidates();
      }}
    }})
    .catch(() => {{ if (status) status.textContent = 'Request failed'; }});
}}

const _CAND_STATUS_COLOR = {{
  active:'#27ae60', watch:'#f39c12', owned:'#3498db', rejected:'#e74c3c'
}};
const _CAND_SOURCE_LABEL = {{ BUFFETT:'Buffett', MANUAL:'Manual', THESIS:'Thesis' }};

function _candHistId(ticker) {{ return 'cand-hist-' + ticker.replace(/[^A-Z0-9]/g,'_'); }}

function _toggleCandHistory(ticker) {{
  var rowId = _candHistId(ticker);
  var row = document.getElementById(rowId);
  if (!row) return;
  if (row.style.display !== 'none') {{ row.style.display = 'none'; return; }}
  row.style.display = '';
  var cell = row.querySelector('td');
  if (!cell || cell.dataset.loaded) return;
  cell.dataset.loaded = '1';
  cell.innerHTML = '<span style="font-size:11px;color:#a0aec0;">Loading…</span>';
  fetch('/api/candidates/' + ticker + '/history').then(r => {{
    if (!r.ok) throw new Error('HTTP ' + r.status);
    return r.json();
  }}).then(d => {{
    if (!d.history || d.history.length === 0) {{
      cell.innerHTML = '<span style="font-size:11px;color:#a0aec0;">No status changes recorded yet.</span>';
      return;
    }}
    var items = d.history.map(h => {{
      var dt = new Date(h.decided_at * 1000).toLocaleDateString('en-US', {{month:'short',day:'numeric',year:'numeric'}});
      var arrow = h.old_status ? `<span style="color:#a0aec0;">${{h.old_status}}</span> → ` : '';
      var col = _CAND_STATUS_COLOR[h.new_status] || '#999';
      return `<div style="display:flex;gap:8px;align-items:baseline;padding:3px 0;border-bottom:1px solid #f0f4f8;">
        <span style="font-size:10px;color:#a0aec0;min-width:80px;">${{dt}}</span>
        <span style="font-size:11px;">${{arrow}}<span style="font-weight:700;color:${{col}};">${{h.new_status}}</span></span>
        ${{h.actor !== 'user' ? `<span style="font-size:10px;color:#a0aec0;">(agent)</span>` : ''}}
        ${{h.reason ? `<span style="font-size:10px;color:#718096;">· ${{h.reason}}</span>` : ''}}
        ${{h.notes ? `<span style="font-size:10px;color:#718096;font-style:italic;">"${{h.notes}}"</span>` : ''}}
      </div>`;
    }}).join('');
    cell.innerHTML = `<div style="padding:6px 0;">${{items}}</div>`;
  }}).catch(() => {{ cell.innerHTML = '<span style="font-size:11px;color:#e74c3c;">Failed to load history.</span>'; }});
}}

function _showRejectPrompt(ticker) {{
  var promptId = 'cand-reject-prompt-' + ticker.replace(/[^A-Z0-9]/g,'_');
  var existing = document.getElementById(promptId);
  if (existing) {{ existing.remove(); return; }}
  var row = document.getElementById('cand-row-' + ticker.replace(/[^A-Z0-9]/g,'_'));
  if (!row) {{ candidateAction(ticker, 'reject', null); return; }}
  var td = row.lastElementChild;
  var div = document.createElement('div');
  div.id = promptId;
  div.style.cssText = 'margin-top:4px;display:flex;gap:4px;align-items:center;flex-wrap:wrap;';
  div.innerHTML = `<input id="cand-rej-reason-${{ticker}}" placeholder="Reason (optional)" style="font-size:11px;padding:3px 6px;border:1px solid #dde;border-radius:4px;width:150px;">
    <button onclick="candidateAction('${{ticker}}','reject',document.getElementById('cand-rej-reason-${{ticker}}').value)" style="font-size:10px;padding:2px 8px;background:#e74c3c;color:#fff;border:none;border-radius:3px;cursor:pointer;">Confirm</button>
    <button onclick="document.getElementById('${{promptId}}').remove()" style="font-size:10px;padding:2px 6px;background:#f7f8fa;border:1px solid #dde;border-radius:3px;cursor:pointer;">✕</button>`;
  td.appendChild(div);
}}

function _renderCandidateTable(candidates) {{
  var wrap = document.getElementById('candidate-table-wrap');
  if (!wrap) return;
  if (!candidates || candidates.length === 0) {{
    wrap.innerHTML = '<div style="font-size:12px;color:#a0aec0;text-align:center;padding:20px;">No candidates tracked yet — use the + Track Candidate form above or run the Buffett screener.</div>';
    return;
  }}
  var rows = candidates.map(c => {{
    var sc = c.buffett_score != null ? Math.round(c.buffett_score) : '—';
    var col = _CAND_STATUS_COLOR[c.status] || '#999';
    var srcLbl = _CAND_SOURCE_LABEL[c.source] || c.source;
    var evalLbl = c.last_evaluated ? (function(){{
      var age = (Date.now()/1000 - c.last_evaluated) / 3600;
      return age < 1 ? '< 1h ago' : age < 48 ? Math.round(age) + 'h ago' : Math.round(age/24) + 'd ago';
    }})() : '—';
    var rowId = 'cand-row-' + c.ticker.replace(/[^A-Z0-9]/g,'_');
    var histRowId = _candHistId(c.ticker);
    var watchBtn = c.status !== 'watch' && c.status !== 'owned' && c.status !== 'rejected'
      ? `<button onclick="candidateAction('${{c.ticker}}','watch',null)" style="font-size:10px;padding:1px 7px;border:1px solid #dde;border-radius:3px;cursor:pointer;background:#fff;color:#555;margin-right:4px;">Watch</button>` : '';
    var rejectBtn = c.status !== 'rejected'
      ? `<button onclick="_showRejectPrompt('${{c.ticker}}')" style="font-size:10px;padding:1px 7px;border:1px solid #e74c3c44;border-radius:3px;cursor:pointer;background:#fff;color:#e74c3c;margin-right:4px;">Reject</button>` : '';
    var histBtn = `<button onclick="_toggleCandHistory('${{c.ticker}}')" title="Decision history" style="font-size:10px;padding:1px 7px;border:1px solid #dde;border-radius:3px;cursor:pointer;background:#f7f8fa;color:#555;">📋</button>`;
    var histRow = `<tr id="${{histRowId}}" style="display:none;background:#fafbff;">
      <td colspan="8" style="padding:6px 16px 10px;border-bottom:1px solid #e2e8f0;"></td>
    </tr>`;
    return `<tr id="${{rowId}}" style="border-bottom:1px solid #f0f4f8;">
      <td style="font-weight:600;font-size:13px;padding:6px 8px;">${{c.ticker}}</td>
      <td style="font-size:11px;color:#718096;padding:6px 8px;">${{srcLbl}}</td>
      <td style="font-size:12px;font-weight:700;padding:6px 8px;">${{sc}}</td>
      <td style="padding:6px 8px;">
        <span style="font-size:10px;font-weight:700;color:${{col}};background:${{col}}18;border:1px solid ${{col}}44;border-radius:3px;padding:1px 6px;text-transform:uppercase;">${{c.status}}</span>
      </td>
      <td style="font-size:11px;color:#718096;padding:6px 8px;max-width:180px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${{c.notes || ''}}</td>
      <td style="font-size:11px;color:#a0aec0;padding:6px 8px;">${{evalLbl}}</td>
      <td style="padding:6px 8px;white-space:nowrap;">${{watchBtn}}${{rejectBtn}}${{histBtn}}</td>
    </tr>${{histRow}}`;
  }}).join('');
  wrap.innerHTML = `<div style="overflow-x:auto;"><table style="width:100%;border-collapse:collapse;font-size:12px;">
    <thead><tr style="border-bottom:2px solid #e2e8f0;">
      <th style="text-align:left;padding:5px 8px;color:#718096;font-weight:600;text-transform:uppercase;font-size:10px;">Ticker</th>
      <th style="text-align:left;padding:5px 8px;color:#718096;font-weight:600;text-transform:uppercase;font-size:10px;">Source</th>
      <th style="text-align:left;padding:5px 8px;color:#718096;font-weight:600;text-transform:uppercase;font-size:10px;">Score</th>
      <th style="text-align:left;padding:5px 8px;color:#718096;font-weight:600;text-transform:uppercase;font-size:10px;">Status</th>
      <th style="text-align:left;padding:5px 8px;color:#718096;font-weight:600;text-transform:uppercase;font-size:10px;">Notes</th>
      <th style="text-align:left;padding:5px 8px;color:#718096;font-weight:600;text-transform:uppercase;font-size:10px;">Evaluated</th>
      <th></th>
    </tr></thead>
    <tbody>${{rows}}</tbody>
  </table></div>`;
}}

function loadCandidates() {{
  fetch('/api/candidates').then(r => r.json()).then(d => {{
    if (d.ok) _renderCandidateTable(d.candidates);
  }}).catch(() => {{}});
}}

// ── Candidate Comparison ──────────────────────────────────────────────────────

var _cmpData = [];  // current sorted dataset
var _cmpSortCol = '_composite6';
var _cmpSortDir = -1;  // -1 = desc

var _CMP_COLS = [
  {{key:'rank',        label:'#',          title:'Overall rank', tooltip:''}},
  {{key:'ticker',      label:'Ticker',     title:'Ticker',       tooltip:''}},
  {{key:'_q',         label:'Quality',    title:'Quality (25% of composite)',
    tooltip:'<b>Quality</b> — 25% of composite<br>Raw Buffett screener quality score (0–100).<br>Measures business durability: ROE, ROA,<br>gross margins, earnings consistency,<br>and debt/equity over 5–10 years.<br><span style="color:#a0aec0;font-size:10px;">Higher = better business quality</span>'}},
  {{key:'_v',         label:'Valuation',  title:'Valuation (20% of composite)',
    tooltip:'<b>Valuation</b> — 20% of composite<br>Average of three sub-scores:<br>· P/E: ≤18→100 · ≤25→80 · ≤35→60 · else→30<br>· P/FCF: ≤15→100 · ≤25→80 · ≤35→60 · else→25<br>· EV/EBITDA: ≤12→100 · ≤18→75 · ≤25→55 · else→25<br><span style="color:#a0aec0;font-size:10px;">Higher = cheaper / better value</span>'}},
  {{key:'_pf',        label:'Fit',        title:'Portfolio Fit (20% of composite)',
    tooltip:'<b>Portfolio Fit</b> — 20% of composite<br>Starts at 50. Adjustments:<br>· Layer underweight bonus: up to +30<br>&nbsp;&nbsp;(5pp deficit → +20, 7.5pp → +30)<br>· Sector overlap penalty: −10 per holding<br>&nbsp;&nbsp;in same sector (above 1), max −30<br>· Already held: score = 0<br><span style="color:#a0aec0;font-size:10px;">Higher = better addition to current portfolio</span>'}},
  {{key:'_c',         label:'Catalyst',   title:'Catalyst (15% of composite)',
    tooltip:'<b>Catalyst</b> — 15% of composite<br>Starts at 50. Adjustments:<br>· Value-trap risk: low→+15 · high→−20<br>· AI conviction (1–5): ≥4→+15 · ≥3→+5<br>· Scan recency: ≤7 days→+10 · ≤30 days→+5<br><span style="color:#a0aec0;font-size:10px;">Higher = stronger setup / lower trap risk</span>'}},
  {{key:'_risk',      label:'Safety',     title:'Safety (10% of composite)',
    tooltip:'<b>Safety</b> — 10% of composite<br>Starts at 60. Adjustments:<br>· Value-trap risk: low→+25 · high→−25<br>· Quality score: ≥75→+10 · &lt;50→−10<br>· P/E &gt;40→−10<br><span style="color:#a0aec0;font-size:10px;">Higher = lower risk / more defensive</span>'}},
  {{key:'_ec',        label:'Evidence',   title:'Evidence (10% of composite)',
    tooltip:'<b>Evidence</b> — 10% of composite<br>Data confidence score:<br>· Price data available<br>· Financial quarters on record<br>· AI analysis present<br>· Scan recency (freshness decay)<br><span style="color:#a0aec0;font-size:10px;">Higher = more complete, fresher data</span>'}},
  {{key:'_composite6',label:'Composite',  title:'Weighted composite score',
    tooltip:'<b>Composite</b> — weighted total<br>Q×25% + V×20% + Fit×20%<br>+ Catalyst×15% + Safety×10% + Evidence×10%<br><span style="color:#a0aec0;font-size:10px;">Primary ranking score</span>'}},
  {{key:'sector',     label:'Sector',     title:'Sector from Buffett screener', tooltip:''}},
];

function _cmpSort(col) {{
  if (_cmpSortCol === col) {{ _cmpSortDir *= -1; }}
  else {{ _cmpSortCol = col; _cmpSortDir = col === 'ticker' || col === 'sector' ? 1 : -1; }}
  _cmpData.sort((a, b) => {{
    var av = a[col], bv = b[col];
    if (typeof av === 'string') return _cmpSortDir * av.localeCompare(bv);
    return _cmpSortDir * ((av || 0) - (bv || 0));
  }});
  _renderComparisonTable(_cmpData);
}}

function _scoreBar(val, max) {{
  var pct = Math.round(Math.min(100, Math.max(0, val || 0)));
  var col = pct >= 70 ? '#38a169' : pct >= 50 ? '#d69e2e' : '#e53e3e';
  return `<div style="display:flex;align-items:center;gap:5px;">
    <div style="width:40px;height:6px;background:#e2e8f0;border-radius:3px;overflow:hidden;">
      <div style="width:${{pct}}%;height:100%;background:${{col}};border-radius:3px;"></div>
    </div>
    <span style="font-size:11px;font-weight:600;color:${{col}};">${{pct}}</span>
  </div>`;
}}

function _renderComparisonTable(data) {{
  var wrap = document.getElementById('candidate-comparison-wrap');
  if (!wrap) return;
  var thStyle = 'text-align:left;padding:5px 8px;color:#718096;font-weight:600;font-size:10px;text-transform:uppercase;cursor:pointer;white-space:nowrap;user-select:none;position:relative;';
  var ths = _CMP_COLS.map(col => {{
    var arrow = _cmpSortCol === col.key ? (_cmpSortDir < 0 ? ' ▼' : ' ▲') : '';
    var tip = col.tooltip
      ? `<div class="cmp-col-tip">${{col.tooltip}}</div>`
      : '';
    return `<th title="${{col.title}}" style="${{thStyle}}" onclick="_cmpSort('${{col.key}}')">${{col.label}}${{arrow}}${{tip}}</th>`;
  }}).join('');

  var rows = data.map((c, idx) => {{
    var bg = idx === 0 ? 'background:#f0fff4;' : '';
    var cells = _CMP_COLS.map(col => {{
      var v = c[col.key];
      if (col.key === 'rank') return `<td style="padding:6px 8px;font-weight:700;color:#718096;">${{v}}</td>`;
      if (col.key === 'ticker') return `<td style="padding:6px 8px;font-weight:700;font-size:13px;${{idx===0?'color:#276749;':''}}">${{v}}${{idx===0?' 🏆':''}}</td>`;
      if (col.key === 'sector') return `<td style="padding:6px 8px;font-size:11px;color:#718096;">${{v || '—'}}</td>`;
      if (['_q','_v','_pf','_c','_risk','_ec','_composite6'].includes(col.key))
        return `<td style="padding:4px 8px;">${{_scoreBar(v, 100)}}</td>`;
      return `<td style="padding:6px 8px;font-size:12px;">${{v != null ? v : '—'}}</td>`;
    }}).join('');
    return `<tr style="${{bg}}border-bottom:1px solid #e2e8f0;">${{cells}}</tr>`;
  }}).join('');

  wrap.innerHTML = `<div style="overflow-x:auto;"><table style="width:100%;border-collapse:collapse;">
    <thead><tr style="border-bottom:2px solid #e2e8f0;">${{ths}}</tr></thead>
    <tbody>${{rows}}</tbody>
  </table></div>`;
}}

function loadCandidateComparison() {{
  fetch('/api/candidates/comparison').then(r => r.json()).then(d => {{
    var card = document.getElementById('candidate-comparison-card');
    if (!d.ok || !d.comparison_available) {{
      if (card) card.style.display = 'none';
      return;
    }}
    if (card) card.style.display = 'block';
    _cmpData = d.candidates || [];
    _cmpSortCol = '_composite6';
    _cmpSortDir = -1;
    _renderComparisonTable(_cmpData);

    var recEl = document.getElementById('candidate-comparison-rec');
    var rec = d.recommendation;
    if (recEl && rec && rec.ticker) {{
      recEl.style.display = 'block';
      recEl.innerHTML = `
        <div style="font-size:11px;color:#2b6cb0;font-weight:700;text-transform:uppercase;letter-spacing:.05em;margin-bottom:5px;">&#128269; Research Pick</div>
        <div style="font-size:13px;font-weight:700;color:#1a365d;margin-bottom:4px;">${{rec.ticker}} — ${{rec.why || ''}}</div>
        <div style="font-size:12px;color:#2d3748;line-height:1.5;">${{rec.portfolio_rationale || ''}}</div>
        ${{rec.main_risk ? `<div style="font-size:11px;color:#744210;margin-top:6px;">&#9888; ${{rec.main_risk}}</div>` : ''}}
      `;
    }} else if (recEl) {{
      recEl.style.display = 'none';
    }}
  }}).catch(() => {{
    var card = document.getElementById('candidate-comparison-card');
    if (card) card.style.display = 'none';
  }});
}}

function candidateAction(ticker, action, reason) {{
  var promptId = 'cand-reject-prompt-' + ticker.replace(/[^A-Z0-9]/g,'_');
  var el = document.getElementById(promptId);
  if (el) el.remove();
  fetch('/api/candidates/' + ticker + '/' + action, {{
    method: 'POST',
    headers: {{'Content-Type':'application/json'}},
    body: JSON.stringify({{reason: reason || null}})
  }}).then(r => r.json())
    .then(d => {{ if (d.ok) loadCandidates(); }})
    .catch(() => {{}});
}}

// Auto-load candidates on page ready
document.addEventListener('DOMContentLoaded', function() {{
  loadCandidates();
  loadCandidateComparison();
}});

// ── Decision Queue ─────────────────────────────────────────────────────────────
const _DQ_BADGE = {{
  ROLL_CC:     'ROLL CC',
  CLOSE_CC:    'CLOSE CC',
  SELL_CC:     'COVERED CALL',
  TAX_HARVEST: 'TAX',
  TAX_SELL:    'TAX',
  REVIEW:      'THESIS REVIEW',
  REBALANCE:   'REBALANCE',
  ALLOCATE:    'ALLOCATE',
  TRIM:        'RISK',
}};

const _DQ_BADGE_COLOR = {{
  'COVERED CALL':  'background:#1e3a2f;color:#68d391;border:1px solid #276749;',
  'TAX':           'background:#2d1f45;color:#d6bcfa;border:1px solid #6b46c1;',
  'THESIS REVIEW': 'background:#1e2d40;color:#90cdf4;border:1px solid #2c5282;',
  'REBALANCE':     'background:#3d2c10;color:#f6ad55;border:1px solid #c05621;',
  'ALLOCATE':      'background:#3d2c10;color:#f6ad55;border:1px solid #c05621;',
  'RISK':          'background:#3d1515;color:#fc8181;border:1px solid #9b2c2c;',
}};

const _DQ_VERDICT_COLOR = {{
  APPROVE:               'background:#1e3a2f;color:#68d391;border:1px solid #276749;',
  APPROVE_WITH_CAUTION:  'background:#3d3010;color:#f6e05e;border:1px solid #b7791f;',
  CHALLENGE:             'background:#3d2010;color:#f6ad55;border:1px solid #c05621;',
  VETO:                  'background:#3d1515;color:#fc8181;border:1px solid #9b2c2c;',
}};

function _dqPriority(r) {{
  const I  = r.recommendation_score || 0;
  const C  = r.confidence || 0;
  const sfMap = {{high:100, medium:65, low:35}};
  const SF = sfMap[r.priority] || 50;
  const uMap = {{ROLL_CC:85, CLOSE_CC:75, SELL_CC:80, TAX_HARVEST:85, TAX_SELL:85, TRIM:75, REBALANCE:70, ALLOCATE:70, REVIEW:50}};
  const U  = uMap[r.action] || 55;
  return Math.round(0.35*I + 0.25*U + 0.25*C + 0.15*SF);
}}

function _renderDQCard(r) {{
  const badge   = _DQ_BADGE[r.action] || r.action;
  const badgeSt = _DQ_BADGE_COLOR[badge] || 'background:#2d3748;color:#a0aec0;border:1px solid #4a5568;';
  const pri     = _dqPriority(r);
  const conf    = r.confidence != null ? r.confidence + '%' : '—';
  const verdict = r.critic_verdict || null;
  const verdictBadge = verdict
    ? `<span style="font-size:10px;padding:1px 6px;border-radius:8px;font-weight:600;${{_DQ_VERDICT_COLOR[verdict] || ''}}">${{verdict.replace(/_/g,' ')}}</span>`
    : '<span style="font-size:10px;color:#718096;">Pending review</span>';
  const objection = r.critic_objection
    ? `<div style="margin-top:5px;padding:5px 8px;background:rgba(0,0,0,.2);border-radius:5px;font-size:11px;color:#a0aec0;font-style:italic;">&ldquo;${{r.critic_objection}}&rdquo;</div>`
    : '';
  let ccRow = '';
  if (r.action === 'SELL_CC' && r.action_payload_json) {{
    let pl = {{}};
    try {{ pl = JSON.parse(r.action_payload_json); }} catch(e) {{}}
    const parts = [];
    if (pl.strike)           parts.push(`Strike $${{pl.strike}}`);
    if (pl.expiration)       parts.push(`Exp ${{pl.expiration}}`);
    else if (pl.dte != null) {{ const d = new Date(); d.setDate(d.getDate() + pl.dte); parts.push(`Exp ${{d.toISOString().slice(0,10)}} (${{pl.dte}} DTE)`); }}
    if (pl.cc_alpha != null) parts.push(`Alpha ${{pl.cc_alpha > 0 ? '+' : ''}}${{Number(pl.cc_alpha).toFixed(2)}}%`);
    if (pl.regret_pct != null) parts.push(`Regret ${{Number(pl.regret_pct).toFixed(1)}}%`);
    if (pl.iv_richness)      parts.push(`IV ${{pl.iv_richness}}`);
    if (parts.length) ccRow = `<div style="margin-top:5px;font-size:11px;color:#68d391;display:flex;gap:12px;flex-wrap:wrap;">${{parts.map(p=>`<span>${{p}}</span>`).join('')}}</div>`;
  }} else if ((r.action === 'ROLL_CC' || r.action === 'CLOSE_CC') && r.action_payload_json) {{
    let pl = {{}};
    try {{ pl = JSON.parse(r.action_payload_json); }} catch(e) {{}}
    const existParts = [];
    if (pl.existing_strike) existParts.push(`Current: $${{pl.existing_strike}}`);
    if (pl.existing_expiry) existParts.push(`Exp ${{pl.existing_expiry}}`);
    if (pl.existing_dte != null) existParts.push(`${{pl.existing_dte}} DTE`);
    if (pl.existing_pnl != null) {{
      const sign = pl.existing_pnl >= 0 ? '+' : '';
      existParts.push(`P&L ${{sign}}$${{Number(pl.existing_pnl).toFixed(0)}}`);
    }}
    const rollParts = [];
    if (pl.roll_strike) rollParts.push(`Roll → $${{pl.roll_strike}}`);
    if (pl.roll_expiry) rollParts.push(`Exp ${{pl.roll_expiry}}`);
    if (pl.roll_dte != null) rollParts.push(`${{pl.roll_dte}} DTE`);
    if (pl.net_credit != null) {{
      const nc = pl.net_credit >= 0 ? `+$${{Number(pl.net_credit).toFixed(2)}}` : `-$${{Math.abs(pl.net_credit).toFixed(2)}}`;
      rollParts.push(`Net ${{nc}}/share`);
    }}
    const existRow = existParts.length ? `<div style="font-size:11px;color:#fc8181;display:flex;gap:10px;flex-wrap:wrap;">${{existParts.map(p=>`<span>${{p}}</span>`).join('')}}</div>` : '';
    const rollRow  = rollParts.length  ? `<div style="font-size:11px;color:#68d391;display:flex;gap:10px;flex-wrap:wrap;">${{rollParts.map(p=>`<span>${{p}}</span>`).join('')}}</div>` : '';
    if (existRow || rollRow) ccRow = `<div style="margin-top:5px;display:flex;flex-direction:column;gap:3px;">${{existRow}}${{rollRow}}</div>`;
  }}
  const trendNote = r.trend_note
    ? `<div style="margin-bottom:8px;padding:5px 9px;background:rgba(237,137,54,.12);border:1px solid rgba(237,137,54,.35);border-radius:5px;font-size:11px;color:#ed8936;">&#9650; ${{r.trend_note}}</div>`
    : '';
  let prefFitBadge = '';
  if (r.preference_fit != null) {{
    const pf = r.preference_fit;
    const pfColor = pf < 40 ? '#fc8181' : pf >= 75 ? '#68d391' : '#a0aec0';
    const pfBg    = pf < 40 ? 'rgba(245,101,101,.10)' : pf >= 75 ? 'rgba(72,187,120,.10)' : 'rgba(160,174,192,.08)';
    const pfBorder= pf < 40 ? 'rgba(245,101,101,.3)' : pf >= 75 ? 'rgba(72,187,120,.3)' : 'rgba(160,174,192,.2)';
    const pfNote  = r.preference_note ? ` — ${{r.preference_note}}` : '';
    prefFitBadge = `<div style="margin-bottom:8px;padding:5px 9px;background:${{pfBg}};border:1px solid ${{pfBorder}};border-radius:5px;font-size:11px;color:${{pfColor}};display:flex;align-items:center;gap:6px;"><span style="font-weight:700;">Pref Fit ${{pf}}</span><span style="color:#718096;">${{pfNote}}</span></div>`;
  }}
  const urgLvl  = r.urgency_level || 'INFORMATIONAL';
  const urgBorder = urgLvl === 'URGENT'    ? '2px solid #e53e3e'
                  : urgLvl === 'ATTENTION' ? '2px solid #c05621'
                  : '1px solid rgba(255,255,255,.07)';
  const urgBanner = urgLvl === 'URGENT'
    ? '<div style="font-size:10px;font-weight:700;letter-spacing:.08em;color:#fc8181;text-transform:uppercase;margin-bottom:8px;display:flex;align-items:center;gap:5px;">&#9889; URGENT &mdash; Act required</div>'
    : urgLvl === 'ATTENTION'
    ? '<div style="font-size:10px;font-weight:700;letter-spacing:.08em;color:#f6ad55;text-transform:uppercase;margin-bottom:8px;">&#8679; ATTENTION</div>'
    : '';
  return `
    <div id="dq-card-${{r.id}}" style="background:rgba(0,0,0,.2);border-radius:8px;padding:13px 15px;margin-bottom:10px;border:${{urgBorder}};">
      ${{urgBanner}}
      <div style="display:flex;align-items:flex-start;justify-content:space-between;gap:8px;margin-bottom:8px;">
        <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
          <span style="font-size:10px;padding:1px 7px;border-radius:8px;font-weight:700;letter-spacing:.04em;${{badgeSt}}">${{badge}}</span>
          <span style="font-size:15px;font-weight:700;color:#e2e8f0;">${{r.ticker || '—'}}</span>
          <span style="font-size:11px;color:#718096;">${{conf}} confidence</span>
        </div>
        <div style="display:flex;align-items:center;gap:8px;">
          <button onclick="openLineage('${{r.ticker}}')" style="font-size:10px;padding:2px 8px;background:rgba(255,255,255,.06);border:1px solid rgba(255,255,255,.15);border-radius:4px;cursor:pointer;color:#8ba4d4;">History</button>
          <span style="font-size:10px;color:#718096;white-space:nowrap;">Priority ${{pri}}</span>
        </div>
      </div>
      ${{trendNote}}
      ${{prefFitBadge}}
      ${{r.why_now ? `<div style="font-size:12px;color:#a0aec0;margin-bottom:6px;line-height:1.5;">${{r.why_now}}</div>` : ''}}
      ${{r.rationale ? `<div style="font-size:12px;color:#90cdf4;margin-bottom:6px;line-height:1.5;"><span style="color:#63b3ed;font-size:10px;text-transform:uppercase;letter-spacing:.05em;font-weight:700;">Rec</span>&nbsp; ${{r.action}} — ${{r.rationale}}</div>` : ''}}
      ${{ccRow}}
      <div style="margin-top:7px;display:flex;align-items:center;gap:6px;flex-wrap:wrap;">${{verdictBadge}}${{objection}}</div>
      <div id="dq-btns-${{r.id}}" style="margin-top:10px;display:flex;gap:7px;">
        <button onclick="dqDecide(${{r.id}},'accepted')"  style="flex:1;padding:5px;font-size:11px;font-weight:600;background:#1e3a2f;color:#68d391;border:1px solid #276749;border-radius:5px;cursor:pointer;">&#10003; Accept</button>
        <button onclick="dqDecide(${{r.id}},'rejected')"  style="flex:1;padding:5px;font-size:11px;font-weight:600;background:#3d1515;color:#fc8181;border:1px solid #9b2c2c;border-radius:5px;cursor:pointer;">&#10007; Reject</button>
        <button onclick="dqDefer(${{r.id}})"              style="flex:1;padding:5px;font-size:11px;font-weight:600;background:rgba(255,255,255,.07);color:#8ba4d4;border:1px solid rgba(255,255,255,.15);border-radius:5px;cursor:pointer;">&#8635; Defer</button>
      </div>
      <div id="dq-defer-${{r.id}}" style="display:none;margin-top:10px;background:rgba(139,164,212,.08);border:1px solid rgba(139,164,212,.2);border-radius:6px;padding:8px 10px;">
        <div style="font-size:10px;color:#8ba4d4;font-weight:600;text-transform:uppercase;letter-spacing:.06em;margin-bottom:7px;">Why defer?</div>
        <div style="display:flex;flex-wrap:wrap;gap:5px;">
          <button onclick="dqDecide(${{r.id}},'deferred','NO_CASH')"    style="padding:4px 9px;font-size:11px;background:rgba(255,255,255,.06);color:#cbd5e0;border:1px solid rgba(255,255,255,.15);border-radius:4px;cursor:pointer;">No cash</button>
          <button onclick="dqDecide(${{r.id}},'deferred','WAITING')"    style="padding:4px 9px;font-size:11px;background:rgba(255,255,255,.06);color:#cbd5e0;border:1px solid rgba(255,255,255,.15);border-radius:4px;cursor:pointer;">Better entry</button>
          <button onclick="dqDecide(${{r.id}},'deferred','SIZING')"     style="padding:4px 9px;font-size:11px;background:rgba(255,255,255,.06);color:#cbd5e0;border:1px solid rgba(255,255,255,.15);border-radius:4px;cursor:pointer;">Position sizing</button>
          <button onclick="dqDecide(${{r.id}},'deferred','OTHER')"      style="padding:4px 9px;font-size:11px;background:rgba(255,255,255,.06);color:#cbd5e0;border:1px solid rgba(255,255,255,.15);border-radius:4px;cursor:pointer;">Other</button>
          <button onclick="dqCancelDefer(${{r.id}})"                    style="padding:4px 9px;font-size:11px;background:none;color:#718096;border:1px solid rgba(255,255,255,.08);border-radius:4px;cursor:pointer;">Cancel</button>
        </div>
      </div>
    </div>`;
}}

function _renderDecisionQueue(recs) {{
  const cards  = document.getElementById('dq-cards');
  const noAct  = document.getElementById('dq-no-action');
  const hdrCnt = document.getElementById('dq-header-count');
  if (!cards) return;
  const open = (recs || []).filter(r => r.status === 'open');
  const _urgOrd = {{ URGENT: 2, ATTENTION: 1, INFORMATIONAL: 0 }};
  open.sort((a, b) => {{
    const ud = (_urgOrd[b.urgency_level] ?? 0) - (_urgOrd[a.urgency_level] ?? 0);
    return ud !== 0 ? ud : _dqPriority(b) - _dqPriority(a);
  }});
  if (open.length === 0) {{
    cards.innerHTML = '<div style="font-size:12px;color:#718096;text-align:center;padding:16px 0;">No items require attention right now.</div>';
  }} else {{
    cards.innerHTML = open.map(_renderDQCard).join('');
  }}
  if (hdrCnt) hdrCnt.textContent = open.length > 0 ? `${{open.length}} open` : '';
  const decBtn = document.getElementById('tab-btn-decisions');
  if (decBtn) decBtn.textContent = open.length > 0 ? `Decisions (${{open.length}})` : 'Decisions';
  const decDdBtn = document.getElementById('tab-dd-btn-decisions');
  if (decDdBtn) decDdBtn.textContent = open.length > 0 ? `Decisions (${{open.length}})` : 'Decisions';
  // Footer is populated by loadDecisionQueue after coverage fetch
}}

function dqDefer(recId) {{
  document.getElementById('dq-btns-' + recId).style.display = 'none';
  document.getElementById('dq-defer-' + recId).style.display = 'block';
}}

function dqCancelDefer(recId) {{
  document.getElementById('dq-defer-' + recId).style.display = 'none';
  document.getElementById('dq-btns-' + recId).style.display = 'flex';
}}

function dqDecide(recId, decision, reasonCode) {{
  const card = document.getElementById('dq-card-' + recId);
  if (card) {{ card.style.opacity = '0.4'; card.style.pointerEvents = 'none'; }}
  fetch('/api/agents/recommendations/' + recId + '/decision', {{
    method: 'POST',
    headers: {{'Content-Type': 'application/json'}},
    body: JSON.stringify({{decision, reason_code: reasonCode || 'OTHER'}})
  }}).then(r => r.json()).then(() => {{
    loadDecisionQueue();
  }}).catch(() => {{
    if (card) {{ card.style.opacity = '1'; card.style.pointerEvents = ''; }}
  }});
}}

function loadDecisionQueue() {{
  Promise.all([
    fetch('/api/agents/recommendations?status=open').then(r => r.json()),
    fetch('/api/agents/coverage').then(r => r.json()).catch(() => ({{}})),
  ]).then(([recData, covData]) => {{
    if (recData.ok) _renderDecisionQueue(recData.recommendations);
    const noAct  = document.getElementById('dq-no-action');
    if (noAct && covData.no_action_count_24h != null) {{
      noAct.style.display = 'block';
      noAct.textContent   = `No action: ${{covData.no_action_count_24h}} position${{covData.no_action_count_24h === 1 ? '' : 's'}} reviewed in last 24h`;
    }}
  }}).catch(() => {{}});
}}

document.addEventListener('DOMContentLoaded', () => {{ loadDecisionQueue(); }});
setInterval(loadDecisionQueue, 60000);

// ── Recommendation Lineage ────────────────────────────────────────────────────
const _LIN_ACTION_COLOR = {{
  HOLD:     'background:#e6f4ea;color:#276749;',
  REVIEW:   'background:#f0f4ff;color:#3b5bdb;',
  TRIM:     'background:#fff3e0;color:#8a4500;',
  EXIT:     'background:#fde8e8;color:#9b1c1c;',
  NO_ACTION:'background:#f7f8fa;color:#718096;',
}};
const _LIN_DECISION_COLOR = {{
  accepted:  'color:#276749;font-weight:600;',
  rejected:  'color:#9b1c1c;font-weight:600;',
  deferred:  'color:#3b5bdb;font-weight:600;',
  superseded:'color:#553c9a;',
}};

function _fmtDate(ts) {{
  if (!ts) return '—';
  const d = new Date(ts * 1000);
  return d.toLocaleDateString('en-US', {{month:'short', day:'numeric', year:'2-digit'}});
}}

function _renderLineageChain(chain) {{
  if (!chain.entries || chain.entries.length === 0) return '';
  const trendBanner = chain.trend_note
    ? `<div style="margin-bottom:10px;padding:7px 10px;background:#fff3e0;border:1px solid #f0a060;border-radius:6px;font-size:12px;color:#8a4500;">&#9650; ${{chain.trend_note}}</div>`
    : '';
  const rows = chain.entries.map((e, i) => {{
    const isLast = i === chain.entries.length - 1;
    const actionSt = _LIN_ACTION_COLOR[e.action] || 'background:#f7f8fa;color:#4a5568;';
    const actionBadge = `<span style="font-size:10px;padding:1px 7px;border-radius:8px;font-weight:700;${{actionSt}}">${{e.action}}</span>`;
    const verdict = e.critic_verdict
      ? `<span style="font-size:10px;color:#718096;margin-left:6px;">Critic: ${{e.critic_verdict}}</span>` : '';
    const decLabel = e.user_decision
      ? `<span style="font-size:11px;${{_LIN_DECISION_COLOR[e.user_decision] || ''}}">${{e.user_decision}}</span>` : '';
    const rowBg = isLast ? 'background:#f0f7ff;' : (i % 2 === 0 ? 'background:#fafafa;' : 'background:#fff;');
    return `<tr style="${{rowBg}}border-bottom:1px solid #eee;">
      <td style="padding:8px 10px;font-size:12px;color:#4a5568;white-space:nowrap;">${{_fmtDate(e.created_at)}}</td>
      <td style="padding:8px 10px;">${{actionBadge}}${{verdict}}</td>
      <td style="padding:8px 10px;font-size:11px;color:#718096;">${{e.confidence != null ? e.confidence+'%' : '—'}}</td>
      <td style="padding:8px 10px;">${{decLabel || '<span style="font-size:11px;color:#ccc;">—</span>'}}</td>
      <td style="padding:8px 10px;font-size:11px;color:#718096;max-width:260px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;" title="${{(e.why_now||'').replace(/"/g,'&quot;')}}">${{e.why_now || e.rationale_class || '—'}}</td>
    </tr>`;
  }}).join('');
  const agentLabel = chain.agent_type.replace(/_/g,' ').replace(/\b[a-z]/g,c=>c.toUpperCase());
  return `
    <div style="margin-bottom:20px;">
      <div style="font-size:11px;font-weight:700;color:#4a5568;text-transform:uppercase;letter-spacing:.06em;margin-bottom:8px;">${{agentLabel}}</div>
      ${{trendBanner}}
      <table style="width:100%;border-collapse:collapse;border:1px solid #eee;border-radius:6px;overflow:hidden;">
        <thead><tr style="background:#f7f8fa;">
          <th style="padding:7px 10px;font-size:10px;color:#718096;text-align:left;font-weight:600;text-transform:uppercase;letter-spacing:.05em;">Date</th>
          <th style="padding:7px 10px;font-size:10px;color:#718096;text-align:left;font-weight:600;text-transform:uppercase;letter-spacing:.05em;">Action</th>
          <th style="padding:7px 10px;font-size:10px;color:#718096;text-align:left;font-weight:600;text-transform:uppercase;letter-spacing:.05em;">Confidence</th>
          <th style="padding:7px 10px;font-size:10px;color:#718096;text-align:left;font-weight:600;text-transform:uppercase;letter-spacing:.05em;">Decision</th>
          <th style="padding:7px 10px;font-size:10px;color:#718096;text-align:left;font-weight:600;text-transform:uppercase;letter-spacing:.05em;">Reason</th>
        </tr></thead>
        <tbody>${{rows}}</tbody>
      </table>
    </div>`;
}}

function openLineage(ticker) {{
  const overlay = document.getElementById('lineage-overlay');
  const body    = document.getElementById('lineage-body');
  const title   = document.getElementById('lineage-title');
  const subtitle= document.getElementById('lineage-subtitle');
  if (!overlay) return;
  title.textContent   = ticker + ' — Recommendation History';
  subtitle.textContent= 'Loading…';
  body.innerHTML      = '<div style="text-align:center;padding:24px;color:#718096;font-size:13px;">Loading lineage…</div>';
  overlay.style.display = 'flex';
  fetch('/api/agents/recommendations/' + ticker + '/lineage')
    .then(r => r.json())
    .then(data => {{
      if (!data.ok || !data.chains || data.chains.length === 0) {{
        body.innerHTML = '<div style="color:#718096;font-size:13px;padding:12px 0;">No recommendation history found for ' + ticker + '.</div>';
        subtitle.textContent = 'No history';
        return;
      }}
      const total = data.chains.reduce((s, c) => s + c.entries.length, 0);
      subtitle.textContent = total + ' assessment' + (total === 1 ? '' : 's') + ' across ' + data.chains.length + ' agent' + (data.chains.length === 1 ? '' : 's');
      body.innerHTML = data.chains.map(_renderLineageChain).join('');
    }})
    .catch(() => {{ body.innerHTML = '<div style="color:#9b1c1c;font-size:13px;padding:12px 0;">Failed to load lineage.</div>'; }});
}}

function closeLineage(e) {{
  if (e && e.target !== document.getElementById('lineage-overlay')) return;
  document.getElementById('lineage-overlay').style.display = 'none';
}}

// ── Decision Journal ───────────────────────────────────────────────────────────
const _DJ_STATUS_COLOR = {{
  accepted:   'background:#e6f4ea;color:#276749;border:1px solid #b7dfc4;',
  rejected:   'background:#fde8e8;color:#9b1c1c;border:1px solid #f5a0a0;',
  deferred:   'background:#f0f4ff;color:#3b5bdb;border:1px solid #bac8ff;',
  vetoed:     'background:#fff3e0;color:#8a4500;border:1px solid #f0a060;',
  superseded: 'background:#f3f0ff;color:#553c9a;border:1px solid #d6bcfa;',
}};

const _DJ_STATUS_BORDER = {{
  accepted:   '#48bb78',
  rejected:   '#fc8181',
  deferred:   '#7c9ef9',
  vetoed:     '#f6ad55',
  superseded: '#b794f4',
}};

const _DJ_ACTION_LABEL = {{
  ROLL_CC:     'Roll CC',
  CLOSE_CC:    'Close CC',
  SELL_CC:     'Covered Call',
  TAX_HARVEST: 'Tax Harvest',
  TAX_SELL:    'Tax Sell',
  REVIEW:      'Thesis Review',
  REBALANCE:   'Rebalance',
  TRIM:        'Trim',
  ALLOCATE:    'Allocate',
}};

var _djActiveFilter = 'all';
var _djEntries      = null;

function _djFmt(val, isPercent) {{
  if (val == null) return '<span style="color:#ccc;">—</span>';
  if (isPercent) {{
    const pct = (val * 100).toFixed(1);
    const color = val >= 0 ? '#276749' : '#9b1c1c';
    return `<span style="color:${{color}};font-weight:600;">${{val >= 0 ? '+' : ''}}${{pct}}%</span>`;
  }}
  return val;
}}

function _fmtAlpha(v) {{
  if (v == null) return '<span style="color:#aaa;">—</span>';
  const pct = (v * 100).toFixed(2);
  const col = v > 0 ? '#276749' : v < 0 ? '#9b1c1c' : '#4a5568';
  return `<span style="color:${{col}};font-weight:700;">${{v >= 0 ? '+' : ''}}${{pct}}%</span>`;
}}

function _renderDJSummary(summary) {{
  const strip = document.getElementById('dj-summary-strip');
  const line  = document.getElementById('dj-summary-line');
  if (!strip) return;
  const s = summary || {{}};
  const by = s.by_status || {{}};
  const chips = [
    ['Generated',  s.total_generated   || 0, '#4a5568'],
    ['Accepted',   by.accepted         || 0, '#276749'],
    ['Rejected',   by.rejected         || 0, '#9b1c1c'],
    ['Deferred',   by.deferred         || 0, '#3b5bdb'],
    ['Vetoed',     by.vetoed           || 0, '#8a4500'],
    ['Superseded', by.superseded       || 0, '#553c9a'],
  ];
  strip.innerHTML = chips.map(([label, n, color]) =>
    `<div style="padding:5px 12px;border-radius:16px;background:#f7f8fa;border:1px solid #e2e8f0;">
       <span style="font-size:10px;color:#718096;text-transform:uppercase;letter-spacing:.05em;">${{label}}</span>
       <span style="font-size:14px;font-weight:700;color:${{color}};margin-left:6px;">${{n}}</span>
     </div>`
  ).join('');

  const alphaEl = document.getElementById('dj-alpha-stats');
  const alpha   = s.alpha_stats;
  if (alphaEl) {{
    if (alpha && alpha.total_rows >= 5) {{
      alphaEl.style.display = 'block';
      alphaEl.innerHTML = `
        <div style="margin-top:12px;padding:10px 14px;background:#f7f9ff;border:1px solid #dde3f5;border-radius:8px;">
          <div style="font-size:10px;font-weight:700;color:#4a5568;text-transform:uppercase;letter-spacing:.06em;margin-bottom:8px;">
            Agent Performance — ${{alpha.total_rows}} matured horizon${{alpha.total_rows===1?'':'s'}}
          </div>
          <div style="display:flex;gap:20px;flex-wrap:wrap;font-size:12px;">
            <div><span style="color:#718096;">vs Hold&nbsp;</span>${{_fmtAlpha(alpha.agent_alpha_vs_hold)}}</div>
            <div><span style="color:#718096;">vs SPY&nbsp;</span>${{_fmtAlpha(alpha.agent_alpha_vs_spy)}}</div>
            <div><span style="color:#718096;">Override Alpha&nbsp;</span>${{_fmtAlpha(alpha.user_override_alpha)}}</div>
          </div>
        </div>`;
    }} else {{
      alphaEl.style.display = 'none';
    }}
  }}

  if (line) {{
    const n   = s.matured_horizon_rows || s.outcomes_evaluated || 0;
    const opp = s.avg_opportunity_cost;
    line.textContent = n > 0
      ? `${{n}} matured horizon${{n !== 1 ? 's' : ''}} evaluated`
      : 'No outcomes evaluated yet — check back after 14 days';
  }}
}}

const _DJ_REASON_OPTS = ['NO_CASH','WAITING','SIZING','OTHER'];

function _djSaveEdit(recId) {{
  const rc   = document.getElementById(`dj-rc-${{recId}}`);
  const nt   = document.getElementById(`dj-nt-${{recId}}`);
  const btn  = document.getElementById(`dj-save-${{recId}}`);
  if (!rc || !nt) return;
  btn.disabled = true; btn.textContent = 'Saving…';
  fetch(`/api/agents/journal/${{recId}}`, {{
    method: 'PATCH',
    headers: {{'Content-Type':'application/json'}},
    body: JSON.stringify({{reason_code: rc.value, notes: nt.value.trim() || null}})
  }}).then(r => r.json()).then(d => {{
    if (d.ok) {{ loadDecisionJournal(); }}
    else {{ btn.disabled = false; btn.textContent = 'Save'; alert(d.error || 'Save failed'); }}
  }}).catch(() => {{ btn.disabled = false; btn.textContent = 'Save'; }});
}}

function _djToggleEdit(recId) {{
  const panel = document.getElementById('dj-edit-row-' + recId);
  if (!panel) return;
  panel.style.display = panel.style.display === 'none' ? '' : 'none';
}}

function _djToggleRec(recId) {{
  const panel = document.getElementById('dj-rec-' + recId);
  if (!panel) return;
  const btn = document.getElementById('dj-rec-btn-' + recId);
  const open = panel.style.display === 'none';
  panel.style.display = open ? '' : 'none';
  if (btn) btn.textContent = open ? 'Rec ▲' : 'Rec ▼';
}}

function _djSetFilter(status) {{
  _djActiveFilter = status;
  if (_djEntries) _renderDJTable(_djEntries);
}}

function _djToggleAll(open) {{
  document.querySelectorAll('[data-dj-day-body]').forEach(el => {{ el.style.display = open ? '' : 'none'; }});
  document.querySelectorAll('[data-dj-day-chev]').forEach(el => {{ el.textContent = open ? '▲' : '▼'; }});
}}

function _djToggleDay(uid) {{
  const body = document.getElementById(uid);
  const chev = document.getElementById(uid + '-chev');
  if (!body) return;
  const opening = body.style.display === 'none';
  body.style.display = opening ? '' : 'none';
  if (chev) chev.textContent = opening ? '▲' : '▼';
}}

function _djToggleSuperseded(uid) {{
  const wrap = document.getElementById(uid);
  const btn  = document.getElementById(uid + '-btn');
  if (!wrap) return;
  const opening = wrap.style.display === 'none';
  wrap.style.display = opening ? '' : 'none';
  if (btn) {{
    const n = wrap.dataset.djCount || '';
    btn.innerHTML = opening ? '▼ Hide superseded' : ('▶ Show ' + n + ' superseded');
  }}
}}

function _renderDJCard(e, isMuted) {{
  const action  = _DJ_ACTION_LABEL[e.action] || e.action;
  const border  = _DJ_STATUS_BORDER[e.status] || '#e2e8f0';
  const badge   = `<span style="font-size:10px;padding:1px 6px;border-radius:7px;font-weight:600;white-space:nowrap;${{_DJ_STATUS_COLOR[e.status] || ''}}">${{e.status}}</span>`;
  const reason  = e.status === 'superseded'
    ? (e.superseded_reason || 'premise changed')
    : (e.reason_code && e.reason_code !== 'OTHER' ? e.reason_code : '');
  const notes   = e.decision_notes
    ? `<span style="color:#b0bec5;font-style:italic;"> · ${{e.decision_notes}}</span>` : '';
  const retHtml = e.cc_assignment_state === 'assigned'
    ? `<span style="font-size:9px;color:#7c3aed;font-weight:600;background:#f3f0ff;padding:1px 4px;border-radius:3px;" title="Assigned at expiry">Asgn</span> ${{_djFmt(e.actual_return, true)}}`
    : _djFmt(e.actual_return, true);
  const editBtn = e.decision
    ? `<button onclick="_djToggleEdit(${{e.id}})" title="Edit" style="font-size:11px;padding:2px 7px;background:#f7f8fa;border:1px solid #dde;border-radius:4px;cursor:pointer;color:#555;line-height:1.4;">✎</button>`
    : '';
  const hasRec = e.rationale || e.why_now || e.counter_case;
  const recBtn = hasRec
    ? `<button id="dj-rec-btn-${{e.id}}" onclick="_djToggleRec(${{e.id}})" title="View original recommendation" style="font-size:11px;padding:2px 7px;background:#f7f8fa;border:1px solid #dde;border-radius:4px;cursor:pointer;color:#555;line-height:1.4;">Rec ▼</button>`
    : '';
  const rcOpts = _DJ_REASON_OPTS.map(o =>
    `<option value="${{o}}"${{o === (e.reason_code||'OTHER') ? ' selected' : ''}}>${{o}}</option>`
  ).join('');
  const editPanel = e.decision ? `
    <div id="dj-edit-row-${{e.id}}" style="display:none;padding:10px 12px;background:#fafbff;border-left:3px solid ${{border}};border-bottom:1px solid #f0f4f8;">
      <div style="display:flex;gap:10px;align-items:flex-start;flex-wrap:wrap;">
        <div>
          <div style="font-size:10px;color:#718096;margin-bottom:3px;text-transform:uppercase;letter-spacing:.05em;">Reason</div>
          <select id="dj-rc-${{e.id}}" style="font-size:12px;padding:4px 7px;border:1px solid #dde;border-radius:5px;background:#fff;">${{rcOpts}}</select>
        </div>
        <div style="flex:1;min-width:180px;">
          <div style="font-size:10px;color:#718096;margin-bottom:3px;text-transform:uppercase;letter-spacing:.05em;">Notes</div>
          <textarea id="dj-nt-${{e.id}}" rows="2" style="width:100%;font-size:12px;padding:4px 7px;border:1px solid #dde;border-radius:5px;resize:vertical;font-family:inherit;">${{(e.decision_notes||'').replace(/</g,'&lt;')}}</textarea>
        </div>
        <div style="align-self:flex-end;display:flex;gap:6px;">
          <button id="dj-save-${{e.id}}" onclick="_djSaveEdit(${{e.id}})" style="font-size:11px;padding:5px 12px;background:#3b5bdb;color:#fff;border:none;border-radius:5px;cursor:pointer;">Save</button>
          <button onclick="_djToggleEdit(${{e.id}})" style="font-size:11px;padding:5px 10px;background:#f7f8fa;border:1px solid #dde;border-radius:5px;cursor:pointer;color:#555;">Cancel</button>
        </div>
      </div>
    </div>` : '';
  const recPanel = hasRec ? `
    <div id="dj-rec-${{e.id}}" style="display:none;padding:12px 14px;background:#f8faff;border-left:3px solid ${{border}};border-bottom:1px solid #e8edf5;">
      ${{e.why_now ? `<div style="margin-bottom:9px;"><div style="font-size:10px;color:#718096;font-weight:600;text-transform:uppercase;letter-spacing:.05em;margin-bottom:3px;">Why Now</div><div style="font-size:12px;color:#4a5568;line-height:1.55;">${{e.why_now}}</div></div>` : ''}}
      ${{e.rationale ? `<div style="margin-bottom:9px;"><div style="font-size:10px;color:#718096;font-weight:600;text-transform:uppercase;letter-spacing:.05em;margin-bottom:3px;">Rationale</div><div style="font-size:12px;color:#4a5568;line-height:1.55;">${{e.rationale}}</div></div>` : ''}}
      ${{e.counter_case ? `<div><div style="font-size:10px;color:#9b1c1c;font-weight:600;text-transform:uppercase;letter-spacing:.05em;margin-bottom:3px;">Counter-Case</div><div style="font-size:12px;color:#744210;line-height:1.55;">${{e.counter_case}}</div></div>` : ''}}
    </div>` : '';
  const bg          = isMuted ? '#faf8ff' : '#fff';
  const tickerColor = isMuted ? '#9e9eb8' : '#1a202c';
  const opacity     = isMuted ? 'opacity:.75;' : '';
  return `<div data-dj-status="${{e.status}}">
    <div style="${{opacity}}display:flex;align-items:center;gap:10px;padding:7px 12px 7px 9px;background:${{bg}};border-left:3px solid ${{border}};border-bottom:1px solid #f0f4f8;">
      <div style="min-width:50px;font-size:13px;font-weight:700;color:${{tickerColor}};">${{e.ticker || '—'}}</div>
      <div class="dj-col-type" style="width:90px;font-size:11px;color:#4a5568;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">${{action}}</div>
      <div style="min-width:82px;">${{badge}}</div>
      <div style="flex:1;font-size:11px;color:#718096;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">${{reason}}${{notes}}</div>
      <div class="dj-col-ret" style="min-width:55px;text-align:right;font-size:12px;">${{retHtml}}</div>
      <div class="dj-col-opp" style="min-width:55px;text-align:right;font-size:12px;">${{_djFmt(e.opportunity_cost, true)}}</div>
      <div style="display:flex;gap:4px;justify-content:flex-end;">${{recBtn}}${{editBtn}}</div>
    </div>
    ${{recPanel}}
    ${{editPanel}}
  </div>`;
}}

function _renderDJTable(entries) {{
  _djEntries = entries;
  const wrap = document.getElementById('dj-table-wrap');
  if (!wrap) return;
  if (!entries || entries.length === 0) {{
    wrap.innerHTML = '<div style="font-size:12px;color:#a0aec0;text-align:center;padding:16px 0;">No closed recommendations yet — decisions made in the queue will appear here.</div>';
    return;
  }}

  // Group by day
  const groups = [];
  const groupMap = {{}};
  entries.forEach(e => {{
    const ts = (e.decided_at || e.created_at) * 1000;
    const dk = new Date(ts).toLocaleDateString('en-US', {{month:'short', day:'numeric', year:'numeric'}});
    if (!groupMap[dk]) {{ groupMap[dk] = []; groups.push(dk); }}
    groupMap[dk].push(e);
  }});

  // Filter bar
  const filterDefs = [
    ['all',        'All',        '#2d3748', '#4a5568', '#dde'],
    ['accepted',   'Accepted',   '#276749', '#276749', '#b7dfc4'],
    ['rejected',   'Rejected',   '#9b1c1c', '#9b1c1c', '#f5a0a0'],
    ['deferred',   'Deferred',   '#3b5bdb', '#3b5bdb', '#bac8ff'],
    ['vetoed',     'Vetoed',     '#8a4500', '#8a4500', '#f0a060'],
    ['superseded', 'Superseded', '#553c9a', '#553c9a', '#d6bcfa'],
  ];
  const filterBar = '<div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:8px;margin-bottom:12px;">'
    + '<div style="display:flex;gap:5px;flex-wrap:wrap;">'
    + filterDefs.map(([s, label, activeBg, idleColor, idleBorder]) => {{
        const active = s === _djActiveFilter;
        const style  = active
          ? `background:${{activeBg}};color:#fff;border-color:${{activeBg}};font-weight:700;`
          : `background:#f7f8fa;color:${{idleColor}};border-color:${{idleBorder}};font-weight:500;`;
        return `<button onclick="_djSetFilter('${{s}}')" style="font-size:11px;padding:3px 10px;border:1px solid;border-radius:12px;cursor:pointer;${{style}}">${{label}}</button>`;
      }}).join('')
    + '</div>'
    + '<div style="display:flex;gap:6px;">'
    + '<button onclick="_djToggleAll(true)"  style="font-size:11px;padding:2px 8px;background:#f7f8fa;border:1px solid #dde;border-radius:5px;cursor:pointer;color:#555;" title="Expand all">▼ All</button>'
    + '<button onclick="_djToggleAll(false)" style="font-size:11px;padding:2px 8px;background:#f7f8fa;border:1px solid #dde;border-radius:5px;cursor:pointer;color:#555;" title="Collapse all">▲ All</button>'
    + '</div></div>';

  // Column header strip (sits inside each day body)
  const colHeader = '<div style="display:flex;align-items:center;gap:10px;padding:5px 12px;background:#f7f8fa;border-bottom:1px solid #e2e8f0;">'
    + '<div style="min-width:50px;font-size:10px;color:#a0aec0;font-weight:600;text-transform:uppercase;letter-spacing:.05em;">Ticker</div>'
    + '<div class="dj-col-type" style="width:90px;font-size:10px;color:#a0aec0;font-weight:600;text-transform:uppercase;letter-spacing:.05em;">Type</div>'
    + '<div style="min-width:82px;font-size:10px;color:#a0aec0;font-weight:600;text-transform:uppercase;letter-spacing:.05em;">Decision</div>'
    + '<div style="flex:1;font-size:10px;color:#a0aec0;font-weight:600;text-transform:uppercase;letter-spacing:.05em;">Reason / Notes</div>'
    + '<div class="dj-col-ret" style="min-width:55px;text-align:right;font-size:10px;color:#a0aec0;font-weight:600;text-transform:uppercase;letter-spacing:.05em;">Return</div>'
    + '<div class="dj-col-opp" style="min-width:55px;text-align:right;font-size:10px;color:#a0aec0;font-weight:600;text-transform:uppercase;letter-spacing:.05em;">Opp.</div>'
    + '<div style="min-width:28px;"></div>'
    + '</div>';

  const accordionHtml = groups.map((dk, idx) => {{
    const dayEntries = groupMap[dk];
    const primary    = dayEntries.filter(e => e.status !== 'superseded');
    const superseded = dayEntries.filter(e => e.status === 'superseded');

    // Which entries are visible given the active filter
    let visiblePrimary, showSupToggle, showSupDirect;
    if (_djActiveFilter === 'all') {{
      visiblePrimary = primary;
      showSupToggle  = superseded.length > 0;
      showSupDirect  = [];
    }} else if (_djActiveFilter === 'superseded') {{
      visiblePrimary = [];
      showSupToggle  = false;
      showSupDirect  = superseded;
    }} else {{
      visiblePrimary = primary.filter(e => e.status === _djActiveFilter);
      showSupToggle  = false;
      showSupDirect  = [];
    }}

    if (visiblePrimary.length === 0 && !showSupToggle && showSupDirect.length === 0) return '';

    // Day header mini-summary chips
    const counts = {{}};
    dayEntries.forEach(e => {{ counts[e.status] = (counts[e.status] || 0) + 1; }});
    const miniSummary = ['accepted','rejected','deferred','vetoed','superseded']
      .filter(s => counts[s])
      .map(s => `<span style="font-size:10px;${{_DJ_STATUS_COLOR[s]}};padding:1px 7px;border-radius:8px;font-weight:600;">${{counts[s]}} ${{s}}</span>`)
      .join('');

    const isOpen = idx === 0;
    const uid    = 'dj-day-' + dk.replace(/[^a-z0-9]/gi, '-');
    const supUid = uid + '-sup';

    const supSection = showSupToggle
      ? `<div>
           <button id="${{supUid}}-btn" onclick="_djToggleSuperseded('${{supUid}}')"
             style="width:100%;display:flex;align-items:center;gap:6px;padding:5px 12px;background:#faf8ff;border:none;border-top:1px solid #ede9fe;cursor:pointer;color:#6b46c1;font-size:11px;text-align:left;">
             ▶ Show ${{superseded.length}} superseded
           </button>
           <div id="${{supUid}}" data-dj-count="${{superseded.length}}" style="display:none;">
             ${{superseded.map(e => _renderDJCard(e, true)).join('')}}
           </div>
         </div>`
      : '';

    const bodyHtml = colHeader
      + visiblePrimary.map(e => _renderDJCard(e, false)).join('')
      + showSupDirect.map(e => _renderDJCard(e, true)).join('')
      + supSection;

    return `<div data-dj-day-wrap style="border:1px solid #e2e8f0;border-radius:8px;margin-bottom:6px;overflow:hidden;">
      <button onclick="_djToggleDay('${{uid}}')"
        style="width:100%;display:flex;align-items:center;gap:10px;padding:9px 14px;background:${{isOpen ? '#f0f4ff' : '#f7f8fa'}};border:none;cursor:pointer;text-align:left;">
        <span style="font-size:13px;font-weight:600;color:#2d3748;white-space:nowrap;">${{dk}}</span>
        <span style="display:flex;gap:5px;flex-wrap:wrap;flex:1;">${{miniSummary}}</span>
        <span id="${{uid}}-chev" data-dj-day-chev style="font-size:11px;color:#a0aec0;">${{isOpen ? '▲' : '▼'}}</span>
      </button>
      <div id="${{uid}}" data-dj-day-body style="display:${{isOpen ? '' : 'none'}};">${{bodyHtml}}</div>
    </div>`;
  }}).filter(Boolean).join('');

  wrap.innerHTML = filterBar
    + (accordionHtml || '<div style="font-size:12px;color:#a0aec0;text-align:center;padding:16px 0;">No entries match the current filter.</div>');
}}

function loadDecisionJournal() {{
  fetch('/api/agents/journal').then(r => r.json()).then(d => {{
    if (d.ok) {{
      _renderDJSummary(d.summary);
      _renderDJTable(d.entries);
    }}
  }}).catch(() => {{}});
}}

document.addEventListener('DOMContentLoaded', () => {{ loadDecisionJournal(); }});

// ── Investor Model Tab ───────────────────────────────────────────────────────

const IM_PREF_LABELS = {{
  'action_acceptance_rate.BUY':    {{ label: 'Buy recommendation acceptance', fmt: v => (v*100).toFixed(0)+'%', desc: 'Rate at which you accept BUY recommendations' }},
  'action_acceptance_rate.SELL_CC':{{ label: 'Covered Call acceptance rate',  fmt: v => (v*100).toFixed(0)+'%', desc: 'Rate at which you accept SELL_CC (covered call) recommendations' }},
  'action_acceptance_rate.TRIM':   {{ label: 'Trim acceptance rate',           fmt: v => (v*100).toFixed(0)+'%', desc: 'Rate at which you accept TRIM recommendations' }},
  'action_acceptance_rate.EXIT':   {{ label: 'Exit/Sell acceptance rate',      fmt: v => (v*100).toFixed(0)+'%', desc: 'Rate at which you accept EXIT recommendations' }},
  'cc.preferred_delta':            {{ label: 'Preferred CC option delta',       fmt: v => parseFloat(v).toFixed(3), desc: 'Your typical delta for covered call contracts (lower = more OTM, less assignment risk)' }},
  'cc.preferred_dte':              {{ label: 'Preferred CC days-to-expiry',     fmt: v => parseFloat(v).toFixed(0)+' days', desc: 'Your preferred days-to-expiration when selling covered calls' }},
  'sell.score_threshold':          {{ label: 'Sell/Trim score floor',           fmt: v => 'score ≥ '+parseFloat(v).toFixed(0), desc: 'Lowest recommendation score at which you have accepted a trim or exit' }},
}};

function _imTier(confidence) {{
  if (confidence >= 80) return {{ label: 'HIGH CONFIDENCE', color: '#276749', bg: '#f0fff4', border: '#9ae6b4' }};
  if (confidence >= 50) return {{ label: 'MODERATE CONFIDENCE', color: '#744210', bg: '#fffbeb', border: '#f6e05e' }};
  return {{ label: 'EARLY OBSERVATION', color: '#744210', bg: '#fff8f0', border: '#fbd38d' }};
}}

function _imValueStr(p) {{
  var meta = IM_PREF_LABELS[p.preference_key];
  return meta ? meta.fmt(p.value) : String(p.value);
}}

function _imLabelStr(p) {{
  var meta = IM_PREF_LABELS[p.preference_key];
  return meta ? meta.label : p.preference_key;
}}

function _imDescStr(p) {{
  var meta = IM_PREF_LABELS[p.preference_key];
  return meta ? meta.desc : '';
}}

function _imNarrativeStr(p) {{
  var key = p.preference_key;
  var v = parseFloat(p.value);
  if (key.startsWith('action_acceptance_rate.')) {{
    var action = key.split('.').slice(1).join('.').replace('_', ' ');
    if (v >= 0.75) return 'You readily accept ' + action + ' recommendations (' + (v*100).toFixed(0) + '% acceptance rate).';
    if (v >= 0.4)  return 'You are selective about ' + action + ' recommendations (' + (v*100).toFixed(0) + '% acceptance rate).';
    return 'You rarely accept ' + action + ' recommendations (' + (v*100).toFixed(0) + '% acceptance rate).';
  }}
  if (key === 'cc.preferred_delta') return 'You tend to sell covered calls at delta ' + v.toFixed(3) + '.';
  if (key === 'cc.preferred_dte')   return 'You prefer covered calls with roughly ' + v.toFixed(0) + ' days to expiration.';
  if (key === 'sell.score_threshold') return 'The lowest recommendation score at which you have accepted a trim or exit is ' + v.toFixed(0) + '.';
  return '';
}}

function _imFeedbackBtn(pref_id, label, payload, colorClass) {{
  return '<button class="im-fb-btn im-fb-' + colorClass + '" '
    + 'data-pref-id="' + pref_id + '" '
    + "data-payload='" + JSON.stringify(payload) + "' "
    + 'onclick="imSendFeedback(this)">' + label + '</button>';
}}

function imSendFeedback(btn) {{
  var prefId = parseInt(btn.dataset.prefId);
  var payload = JSON.parse(btn.dataset.payload);
  var card = btn.closest('.im-pref-card');
  var btns = card.querySelectorAll('.im-fb-btn');
  btns.forEach(function(b) {{ b.disabled = true; b.style.opacity = '0.5'; }});
  btn.textContent = '...';
  fetch('/api/preferences/' + prefId + '/feedback', {{
    method: 'POST',
    headers: {{ 'Content-Type': 'application/json' }},
    body: JSON.stringify(payload),
  }})
  .then(function(r) {{ return r.json(); }})
  .then(function(data) {{
    if (!data.ok) {{ btn.textContent = 'Error'; return; }}
    var feedbackDiv = card.querySelector('.im-feedback-confirm');
    if (feedbackDiv) {{
      var msg = payload.suppressed ? 'Suppressed — this preference will no longer influence recommendations.'
              : payload.outcome === 'confirmed' ? 'Confirmed — noted, this will carry more weight.'
              : 'Marked incorrect — influence reset to neutral.';
      feedbackDiv.textContent = msg;
      feedbackDiv.style.display = 'block';
    }}
    // If suppressed, fade the card after a short delay
    if (payload.suppressed) {{
      setTimeout(function() {{ card.style.opacity = '0.4'; }}, 800);
    }}
  }})
  .catch(function() {{ btn.textContent = 'Error'; }});
}}

var _imLoaded = false;
function toggleInvestorModel() {{
  var body = document.getElementById('im-body');
  var icon = document.getElementById('im-toggle-icon');
  if (!body) return;
  var opening = body.style.display === 'none';
  body.style.display = opening ? 'block' : 'none';
  if (icon) icon.innerHTML = opening ? '&#9662; collapse' : '&#9656; expand';
  if (opening && !_imLoaded) {{ _imLoaded = true; loadInvestorModel(); }}
}}

function loadInvestorModel() {{
  var wrap = document.getElementById('im-prefs-wrap');
  if (!wrap) return;
  wrap.innerHTML = '<div style="color:#aaa;font-size:13px;padding:16px 0;">Loading...</div>';

  Promise.all([
    fetch('/api/preferences').then(function(r) {{ return r.json(); }}),
    fetch('/api/strategy-config').then(function(r) {{ return r.json(); }}),
  ]).then(function(results) {{
    var prefData = results[0];
    var cfgData  = results[1];

    // ── Preferences section ──────────────────────────────────────────────────
    var prefs = (prefData.preferences || []).filter(function(p) {{ return !p.suppressed; }});

    if (!prefs.length) {{
      wrap.innerHTML = '<div style="background:#f7f8fa;border:1px solid #e2e8f0;border-radius:8px;padding:32px 24px;text-align:center;color:#718096;font-size:14px;">'
        + 'Not enough decisions yet to infer preferences. Keep using the Decision Queue.'
        + '</div>';
    }} else {{
      var tiers = [
        {{ minConf: 80, prefs: prefs.filter(function(p) {{ return p.confidence >= 80; }}) }},
        {{ minConf: 50, prefs: prefs.filter(function(p) {{ return p.confidence >= 50 && p.confidence < 80; }}) }},
        {{ minConf: 0,  prefs: prefs.filter(function(p) {{ return p.confidence < 50; }}) }},
      ];
      var html = '';
      tiers.forEach(function(tier) {{
        if (!tier.prefs.length) return;
        var t = _imTier(tier.minConf || (tier.prefs[0] && tier.prefs[0].confidence) || 0);
        var tierLabel = tier.minConf >= 80 ? 'HIGH CONFIDENCE (≥ 80%)' : tier.minConf >= 50 ? 'MODERATE CONFIDENCE (50–79%)' : 'EARLY OBSERVATION (< 50%)';
        t = _imTier(tier.minConf >= 80 ? 80 : tier.minConf >= 50 ? 60 : 30);
        html += '<div style="margin-bottom:24px;">';
        html += '<div style="font-size:10px;font-weight:700;letter-spacing:.1em;color:' + t.color + ';text-transform:uppercase;margin-bottom:10px;">' + tierLabel + '</div>';
        tier.prefs.forEach(function(p) {{
          html += '<div class="im-pref-card" style="background:' + t.bg + ';border:1px solid ' + t.border + ';border-radius:8px;padding:16px 18px;margin-bottom:10px;">';
          html += '<div style="font-size:13px;font-weight:600;color:#2d3748;margin-bottom:4px;">' + _imLabelStr(p) + '</div>';
          html += '<div style="font-size:14px;font-weight:700;color:' + t.color + ';margin-bottom:6px;">' + _imValueStr(p) + '</div>';
          html += '<div style="font-size:12px;color:#4a5568;margin-bottom:8px;">' + _imNarrativeStr(p) + '</div>';
          html += '<div style="font-size:11px;color:#718096;margin-bottom:12px;">Evidence: ' + p.sample_size + ' decision' + (p.sample_size !== 1 ? 's' : '') + ' &nbsp;&middot;&nbsp; Confidence: ' + Math.round(p.confidence) + '%</div>';
          html += '<div style="display:flex;gap:8px;flex-wrap:wrap;">';
          html += _imFeedbackBtn(p.id, '✓ Correct',          {{ outcome: 'confirmed' }},         'confirm');
          html += _imFeedbackBtn(p.id, '✗ Incorrect',        {{ outcome: 'rejected' }},           'reject');
          html += _imFeedbackBtn(p.id, "⊘ Don't use this", {{ suppressed: true }},              'suppress');
          html += '</div>';
          html += '<div class="im-feedback-confirm" style="display:none;margin-top:8px;font-size:12px;color:#276749;font-style:italic;"></div>';
          html += '</div>';
        }});
        html += '</div>';
      }});
      wrap.innerHTML = html;
    }}

    // ── Hard rules section ───────────────────────────────────────────────────
    var rulesWrap = document.getElementById('im-rules-wrap');
    if (!rulesWrap || !cfgData.ok) return;
    var cfg = cfgData.config;
    var rhtml = '<div style="background:#f7f8fa;border:1px solid #e2e8f0;border-radius:8px;padding:18px 20px;">';
    rhtml += '<div style="font-size:13px;font-weight:700;color:#2d3748;margin-bottom:4px;">Hard Rules — Fixed Strategy Configuration</div>';
    rhtml += '<div style="font-size:11px;color:#718096;margin-bottom:16px;">These rules are fixed and require manual configuration to change.</div>';

    rhtml += '<div style="font-size:11px;font-weight:700;color:#4a5568;text-transform:uppercase;letter-spacing:.06em;margin-bottom:8px;">Portfolio Layers</div>';
    rhtml += '<div style="display:grid;grid-template-columns:repeat(auto-fill,minmax(180px,1fr));gap:6px;margin-bottom:16px;">';
    Object.keys(cfg.layers || {{}}).forEach(function(n) {{
      var l = cfg.layers[n];
      rhtml += '<div style="background:#fff;border:1px solid #e2e8f0;border-radius:6px;padding:8px 10px;">'
        + '<div style="font-size:11px;font-weight:600;color:#2d3748;">L' + n + ': ' + l.name + '</div>'
        + '<div style="font-size:12px;color:#4a5568;margin-top:2px;">Target: ' + l.target_pct + '%</div>'
        + '</div>';
    }});
    rhtml += '</div>';

    var cc = cfg.covered_calls || {{}};
    var risk = cfg.risk || {{}};
    var trig = cfg.triggers || {{}};
    var rows = [
      ['CC DTE window', cc.min_dte + '–' + cc.max_dte + ' days (ext: ' + cc.extended_max_dte + ')'],
      ['CC min bid', '$' + cc.min_bid],
      ['CC min return floor (r_min)', (cc.r_min*100).toFixed(1) + '%'],
      ['CC top-N candidates', cc.top_n],
      ['Layer drift threshold', risk.drift_threshold_pct + 'pp'],
      ['Layer gross dom cap', risk.layer_gross_dom_pct + '%'],
      ['Position gross dom cap', risk.holding_gross_dom_pct + '%'],
      ['Price-move trigger (Z)', trig.price_move_z + 'σ'],
      ['NAV impact trigger', trig.nav_impact_pct + '%'],
      ['Macro score change trigger', trig.macro_score_change + ' pts'],
      ['CC mgmt trigger (DTE)', trig.cc_mgmt_dte + ' days'],
      ['Tax LT window', trig.tax_lt_window_min + '–' + trig.tax_lt_window_max + ' days'],
      ['Tax loss min', '$' + trig.tax_loss_min],
      ['ST tax rate', (trig.st_tax_rate*100).toFixed(0) + '%'],
    ];
    rhtml += '<div style="font-size:11px;font-weight:700;color:#4a5568;text-transform:uppercase;letter-spacing:.06em;margin-bottom:8px;">Strategy Parameters</div>';
    rhtml += '<table style="width:100%;border-collapse:collapse;font-size:12px;">';
    rows.forEach(function(row, i) {{
      rhtml += '<tr style="background:' + (i%2===0?'#fff':'#f7f8fa') + ';">'
        + '<td style="padding:5px 8px;color:#4a5568;border-bottom:1px solid #e2e8f0;">' + row[0] + '</td>'
        + '<td style="padding:5px 8px;font-weight:600;color:#2d3748;border-bottom:1px solid #e2e8f0;text-align:right;">' + row[1] + '</td>'
        + '</tr>';
    }});
    rhtml += '</table>';
    rhtml += '</div>';
    rulesWrap.innerHTML = rhtml;

  }}).catch(function(err) {{
    var wrap = document.getElementById('im-prefs-wrap');
    if (wrap) wrap.innerHTML = '<div style="color:#c53030;font-size:13px;padding:16px 0;">Failed to load investor model: ' + err + '</div>';
  }});
}}

function showDashTab(name) {{
  document.querySelectorAll('.dash-tab-content').forEach(function(el) {{ el.style.display = 'none'; }});
  document.querySelectorAll('.dash-tab-btn').forEach(function(el) {{ el.classList.remove('active'); }});
  document.querySelectorAll('.nav-dd-btn').forEach(function(el) {{ el.classList.remove('active'); }});
  var content = document.getElementById('tab-' + name);
  var btn     = document.getElementById('tab-btn-' + name);
  var ddBtn   = document.getElementById('tab-dd-btn-' + name);
  if (content) content.style.display = 'block';
  if (btn)   btn.classList.add('active');
  if (ddBtn) ddBtn.classList.add('active');
  try {{ localStorage.setItem('dashTab', name); }} catch(e) {{}}
  if (name === 'decisions') {{ _startAgentStatusPolling(); }}
  else {{ _stopAgentStatusPolling(); }}
}}

function loadShadowPanel() {{
  var acctEl = document.getElementById('shadow-account-body');
  var intEl  = document.getElementById('shadow-intents-body');
  var posEl  = document.getElementById('shadow-positions-body');
  var fillEl = document.getElementById('shadow-fills-body');

  Promise.all([
    fetch('/api/shadow/account').then(r => r.json()),
    fetch('/api/shadow/intents?limit=20').then(r => r.json()),
    fetch('/api/shadow/fills?limit=20').then(r => r.json()),
  ]).then(function([acct, intents, fills]) {{
    // Account summary
    if (acct.ok) {{
      var pnl = acct.nav - acct.starting_capital;
      var pnlPct = acct.starting_capital > 0 ? (pnl / acct.starting_capital * 100).toFixed(2) : '0.00';
      var pnlColor = pnl >= 0 ? '#38a169' : '#e53e3e';
      acctEl.innerHTML = '<div style="display:flex;gap:32px;flex-wrap:wrap;">' +
        '<div><div style="font-size:10px;color:#8ba4d4;text-transform:uppercase;margin-bottom:2px;">NAV</div><div style="font-size:22px;font-weight:700;color:#fff;">$' + acct.nav.toLocaleString('en-US', {{minimumFractionDigits:2, maximumFractionDigits:2}}) + '</div></div>' +
        '<div><div style="font-size:10px;color:#8ba4d4;text-transform:uppercase;margin-bottom:2px;">Cash</div><div style="font-size:22px;font-weight:700;color:#fff;">$' + acct.current_cash.toLocaleString('en-US', {{minimumFractionDigits:2, maximumFractionDigits:2}}) + '</div></div>' +
        '<div><div style="font-size:10px;color:#8ba4d4;text-transform:uppercase;margin-bottom:2px;">P&amp;L</div><div style="font-size:22px;font-weight:700;color:' + pnlColor + ';">' + (pnl >= 0 ? '+' : '') + '$' + pnl.toFixed(2) + ' (' + (pnl >= 0 ? '+' : '') + pnlPct + '%)</div></div>' +
        '<div><div style="font-size:10px;color:#8ba4d4;text-transform:uppercase;margin-bottom:2px;">Positions</div><div style="font-size:22px;font-weight:700;color:#fff;">' + acct.position_count + '</div></div>' +
        '</div>';

      // Positions table
      if (acct.positions && acct.positions.length > 0) {{
        var rows = acct.positions.map(function(p) {{
          return '<tr><td style="padding:6px 8px;font-weight:600;">' + p.symbol + '</td>' +
            '<td style="padding:6px 8px;">' + p.qty + ' sh</td>' +
            '<td style="padding:6px 8px;">$' + p.avg_cost.toFixed(2) + '</td>' +
            '<td style="padding:6px 8px;font-weight:600;">$' + p.value.toLocaleString('en-US', {{minimumFractionDigits:2, maximumFractionDigits:2}}) + '</td></tr>';
        }}).join('');
        posEl.innerHTML = '<table style="width:100%;border-collapse:collapse;font-size:13px;">' +
          '<thead><tr style="color:#718096;font-size:11px;text-transform:uppercase;">' +
          '<th style="padding:6px 8px;text-align:left;">Symbol</th><th style="padding:6px 8px;text-align:left;">Shares</th>' +
          '<th style="padding:6px 8px;text-align:left;">Avg Cost</th><th style="padding:6px 8px;text-align:left;">Value</th></tr></thead>' +
          '<tbody>' + rows + '</tbody></table>';
      }} else {{
        posEl.innerHTML = '<span style="color:#a0aec0;font-style:italic;">No positions — account has not traded yet.</span>';
      }}
    }} else {{
      acctEl.innerHTML = '<span style="color:#fc8181;">Error: ' + (acct.error || 'unknown') + '</span>';
      posEl.innerHTML = '';
    }}

    // Intents
    if (intents.ok && intents.intents.length > 0) {{
      var irows = intents.intents.map(function(i) {{
        var statusColor = {{FILLED:'#38a169', APPROVED:'#3182ce', REJECTED:'#e53e3e', PENDING:'#d69e2e', EXPIRED:'#718096'}}[i.status] || '#718096';
        var dt = i.created_at ? i.created_at.slice(0, 16).replace('T', ' ') : '';
        var risk = i.risk_decision === 'APPROVED'
          ? '<span style="color:#38a169;">✓ ' + i.checks_passed + ' checks passed</span>'
          : (i.risk_decision === 'REJECTED'
            ? '<span style="color:#e53e3e;">✗ ' + (i.fail_reason || 'rejected') + '</span>'
            : '<span style="color:#718096;">—</span>');
        return '<tr style="border-top:1px solid #edf2f7;">' +
          '<td style="padding:7px 8px;font-size:11px;color:#718096;">' + dt + '</td>' +
          '<td style="padding:7px 8px;font-weight:600;">' + i.symbol + '</td>' +
          '<td style="padding:7px 8px;">' + i.side + ' ' + (i.quantity || '') + ' @ $' + (i.limit_price || '').toFixed(2) + '</td>' +
          '<td style="padding:7px 8px;"><span style="color:' + statusColor + ';font-weight:700;">' + i.status + '</span></td>' +
          '<td style="padding:7px 8px;font-size:11px;">' + risk + '</td></tr>';
      }}).join('');
      intEl.innerHTML = '<table style="width:100%;border-collapse:collapse;font-size:13px;">' +
        '<thead><tr style="color:#718096;font-size:11px;text-transform:uppercase;">' +
        '<th style="padding:6px 8px;text-align:left;">Date</th><th style="padding:6px 8px;text-align:left;">Symbol</th>' +
        '<th style="padding:6px 8px;text-align:left;">Order</th><th style="padding:6px 8px;text-align:left;">Status</th>' +
        '<th style="padding:6px 8px;text-align:left;">Risk</th></tr></thead>' +
        '<tbody>' + irows + '</tbody></table>';
    }} else {{
      intEl.innerHTML = '<span style="color:#a0aec0;font-style:italic;">No intents yet — run the trade engine to generate activity.</span>';
    }}

    // Fills
    if (fills.ok && fills.fills.length > 0) {{
      var frows = fills.fills.map(function(f) {{
        var dt = f.filled_at ? f.filled_at.slice(0, 16).replace('T', ' ') : '';
        var sideColor = f.side === 'BUY' ? '#3182ce' : '#e53e3e';
        return '<tr style="border-top:1px solid #edf2f7;">' +
          '<td style="padding:7px 8px;font-size:11px;color:#718096;">' + dt + '</td>' +
          '<td style="padding:7px 8px;font-weight:600;">' + f.symbol + '</td>' +
          '<td style="padding:7px 8px;color:' + sideColor + ';font-weight:700;">' + f.side + '</td>' +
          '<td style="padding:7px 8px;">' + f.qty + ' sh @ $' + f.price.toFixed(2) + '</td>' +
          '<td style="padding:7px 8px;font-size:11px;color:#718096;">' + (f.recommendation_id ? 'rec #' + f.recommendation_id : '—') + '</td></tr>';
      }}).join('');
      fillEl.innerHTML = '<table style="width:100%;border-collapse:collapse;font-size:13px;">' +
        '<thead><tr style="color:#718096;font-size:11px;text-transform:uppercase;">' +
        '<th style="padding:6px 8px;text-align:left;">Date</th><th style="padding:6px 8px;text-align:left;">Symbol</th>' +
        '<th style="padding:6px 8px;text-align:left;">Side</th><th style="padding:6px 8px;text-align:left;">Execution</th>' +
        '<th style="padding:6px 8px;text-align:left;">Rec</th></tr></thead>' +
        '<tbody>' + frows + '</tbody></table>';
    }} else {{
      fillEl.innerHTML = '<span style="color:#a0aec0;font-style:italic;">No fills yet.</span>';
    }}
  }}).catch(function(e) {{
    if (acctEl) acctEl.innerHTML = '<span style="color:#fc8181;">Failed to load: ' + e.message + '</span>';
  }});
  loadShadowRuns();
}}

function _renderRunsTable(runs) {{
  var stateColor = {{'OK':'#38a169','SKIPPED':'#718096','HALTED':'#e53e3e','ERROR':'#e53e3e'}};
  var rows = runs.map(function(r) {{
    var dt = r.run_at ? r.run_at.slice(0,16).replace('T',' ') : '—';
    var sc = stateColor[r.execution_state] || '#718096';
    var dur = r.duration_seconds != null ? r.duration_seconds.toFixed(1) + 's' : '—';
    var halt = r.halt_reason ? '<span style="font-size:10px;color:#718096;margin-left:4px;">(' + r.halt_reason + ')</span>' : '';
    var intents = r.new_intents_processed || 0;
    var orders = r.orders_submitted || 0;
    var fills = r.fills_applied || 0;
    var errs = r.broker_api_errors || 0;
    var errCell = errs > 0
      ? '<span style="color:#e53e3e;font-weight:700;">' + errs + '</span>'
      : '<span style="color:#a0aec0;">0</span>';
    var bObs = r.broker_fills_observed != null ? r.broker_fills_observed : '—';
    var bExt = r.external_fills_observed != null ? r.external_fills_observed : '—';
    var extCell = (r.external_fills_observed > 0)
      ? '<span style="color:#d69e2e;font-weight:700;">' + bExt + '</span>'
      : '<span style="color:#a0aec0;">' + bExt + '</span>';
    return '<tr style="border-top:1px solid #edf2f7;">' +
      '<td style="padding:6px 8px;font-size:11px;color:#718096;white-space:nowrap;">' + dt + '</td>' +
      '<td style="padding:6px 8px;font-weight:700;color:' + sc + ';">' + r.execution_state + halt + '</td>' +
      '<td style="padding:6px 8px;font-size:12px;">' + dur + '</td>' +
      '<td style="padding:6px 8px;font-size:12px;">' + intents + '</td>' +
      '<td style="padding:6px 8px;font-size:12px;">' + orders + '</td>' +
      '<td style="padding:6px 8px;font-size:12px;">' + fills + '</td>' +
      '<td style="padding:6px 8px;font-size:12px;">' + bObs + '</td>' +
      '<td style="padding:6px 8px;">' + extCell + '</td>' +
      '<td style="padding:6px 8px;">' + errCell + '</td>' +
      '</tr>';
  }}).join('');
  return '<div style="overflow-x:auto;"><table style="width:100%;border-collapse:collapse;font-size:13px;">' +
    '<thead><tr style="color:#718096;font-size:10px;text-transform:uppercase;border-bottom:2px solid #e2e8f0;">' +
    '<th style="padding:6px 8px;text-align:left;">Time (UTC)</th>' +
    '<th style="padding:6px 8px;text-align:left;">State</th>' +
    '<th style="padding:6px 8px;text-align:left;">Duration</th>' +
    '<th style="padding:6px 8px;text-align:left;">Intents</th>' +
    '<th style="padding:6px 8px;text-align:left;">Orders</th>' +
    '<th style="padding:6px 8px;text-align:left;">Fills</th>' +
    '<th style="padding:6px 8px;text-align:left;">Broker Obs</th>' +
    '<th style="padding:6px 8px;text-align:left;">External</th>' +
    '<th style="padding:6px 8px;text-align:left;">API Errs</th>' +
    '</tr></thead><tbody>' + rows + '</tbody></table></div>';
}}

function loadShadowRuns() {{
  var el = document.getElementById('shadow-runs-body');
  if (!el) return;
  fetch('/api/shadow/runs?limit=20').then(function(r) {{ return r.json(); }}).then(function(d) {{
    if (!d.ok || !d.runs.length) {{
      el.innerHTML = '<span style="color:#a0aec0;font-style:italic;">No runner cycles recorded yet.</span>';
      return;
    }}
    el.innerHTML = _renderRunsTable(d.runs);
  }}).catch(function() {{
    el.innerHTML = '<span style="color:#fc8181;">Failed to load runner history.</span>';
  }});
}}

function loadAlpacaRuns() {{
  var el = document.getElementById('alpaca-runs-body');
  if (!el) return;
  fetch('/api/alpaca/runs?limit=20').then(function(r) {{ return r.json(); }}).then(function(d) {{
    if (!d.ok || !d.runs.length) {{
      el.innerHTML = '<span style="color:#a0aec0;font-style:italic;">No Alpaca runner cycles recorded yet.</span>';
      return;
    }}
    el.innerHTML = _renderRunsTable(d.runs);
  }}).catch(function() {{
    el.innerHTML = '<span style="color:#fc8181;">Failed to load Alpaca runner history.</span>';
  }});
}}

// ── Learning Lab ─────────────────────────────────────────────────────────────

function loadWatchdogPanel() {{
  var el = document.getElementById('system-watchdog-panel');
  if (!el) return;
  fetch('/api/watchdog', {{cache: 'no-store'}}).then(function(r) {{ if (!r.ok) throw Error('Unavailable'); return r.json(); }}).then(function(d) {{
    var report = d.report || {{overall:'UNKNOWN',components:[]}};
    el.replaceChildren();
    var heading = document.createElement('strong');
    heading.textContent = report.overall + (report.stale ? ' · STALE checks' : '') + ' · Last check: ' + (report.checked_at ? new Date(report.checked_at*1000).toLocaleString() : 'Never');
    heading.style.color = report.overall === 'HEALTHY' ? '#276749' : report.overall === 'RED' ? '#c53030' : '#975a16';
    el.appendChild(heading);
    var _sbw = document.getElementById('learning-status-watchdog');
    if (_sbw) {{ _sbw.textContent = report.overall; _sbw.style.color = heading.style.color; }}
    var extra = document.createElement('details');
    var extraTitle = document.createElement('summary');
    extraTitle.textContent = 'Additional checks and timing'; extra.style.marginTop = '10px'; extra.appendChild(extraTitle);
    var primary = ['development_discovery','serve','macro_acceptance','influence_lock','opportunity_hunter','macro_experiment','outcome_completeness','learning_continuity','mtm_completeness','backup'];
    (report.components || []).forEach(function(c) {{
      var row = document.createElement('div'); row.style.marginTop = '7px';
      var detail = JSON.parse(c.detail), evidence = detail.evidence || {{}};
      row.textContent = c.component.replaceAll('_',' ') + ' · ' + c.status + ' · ' + detail.reason;
      if (c.component === 'development_discovery') {{
        row.textContent = 'Development Discovery · ' + (report.stale ? 'RED (stale inspection)' : evidence.status || 'RED') +
          ' · Acceptance: ' + (evidence.acceptance || 'BLOCKED') + ' · Source: ' + (evidence.source_head || 'unavailable').slice(0,12) +
          ' · Last Scout: ' + (evidence.last_success_at ? new Date(evidence.last_success_at*1000).toLocaleString() : 'Never') +
          ' · Next Scout: ' + (evidence.next_scout ? new Date(evidence.next_scout*1000).toLocaleString() : 'Unknown') +
          ' · Signals: ' + (evidence.signals || 'DEGRADED') + ' · Host Safety: ' + (evidence.host_safety || 'PENDING') +
          ' · Builder: ' + (evidence.builder || 'UNVERIFIED');
        var da = document.createElement('details'), ds = document.createElement('summary'), dd = document.createElement('pre');
        ds.textContent = 'Discovery inspection details';
        dd.textContent = JSON.stringify({{invocation:evidence.last_invocation,slot:evidence.expected_slot,collector_age_seconds:evidence.spool_age_seconds,scheduler_age_seconds:evidence.scheduler_age_seconds,unavailable:evidence.unavailable,candidate_count:evidence.candidate_count,incident:c.incident_id}}, null, 2);
        da.appendChild(ds); da.appendChild(dd); row.appendChild(da);
      }}
      if (c.component === 'macro_experiment') row.textContent += ' · ' + evidence.epoch_observed + ' total observed · since activation: expected ' + evidence.expected + ', observed ' + evidence.observed + ', excluded ' + evidence.excluded + ', unexplained ' + evidence.unexplained_missing;
      if (c.component === 'influence_lock' && evidence.current) row.textContent += c.status === 'INFO' ? ' · Stage 0 · production macro weight 0 (pinned source)' : ' · production influence UNVERIFIED';
      if (c.component === 'macro_acceptance' && evidence.current && evidence.current.acceptance) row.textContent += ' · ' + evidence.current.acceptance.config_version;
      if (evidence.overdue != null) row.textContent += ' · overdue ' + evidence.overdue;
      if (evidence.missing_n != null) row.textContent += ' · missing ' + evidence.missing_n;
      if (evidence.common_dimensions) row.textContent += ' · common: ' + (evidence.common_dimensions.join(', ') || 'none');
      if (c.last_success_at) row.textContent += ' · Last success: ' + new Date(c.last_success_at*1000).toLocaleString();
      if (c.last_expected_at) row.textContent += ' · Expected: ' + new Date(c.last_expected_at*1000).toLocaleString();
      (primary.indexOf(c.component) >= 0 || c.status !== 'INFO' ? el : extra).appendChild(row);
    }});
    el.appendChild(extra);
  }}).catch(function(e) {{ el.textContent = 'UNKNOWN · ' + (e && e.message ? e.message : 'Watchdog fetch failed — check the service journal on Optiplex.'); }});
}}
setInterval(function() {{
  var tab = document.getElementById('tab-learning');
  if (tab && tab.style.display !== 'none') loadWatchdogPanel();
}}, 60000);

function showLCalTab(name) {{
  ['score','feature','llm'].forEach(function(k) {{
    var pane = document.getElementById('lcal-' + k);
    var btn  = document.getElementById('lcal-btn-' + k);
    var active = k === name;
    if (pane) pane.style.display = active ? 'block' : 'none';
    if (btn) {{
      btn.style.color = active ? '#2b6cb0' : '#718096';
      btn.style.fontWeight = active ? '700' : '500';
      btn.style.background = active ? '#fff' : 'transparent';
      btn.style.boxShadow = active ? '0 1px 3px rgba(0,0,0,.12)' : 'none';
    }}
  }});
}}

function loadCoveredCallLab() {{
  var el = document.getElementById('learning-covered-calls');
  if (!el) return;
  fetch('/api/learning/covered-calls').then(function(r) {{ return r.json(); }}).then(function(d) {{
    el.replaceChildren();
    function line(text, parent) {{ var p=document.createElement('p'); p.textContent=text; (parent || el).appendChild(p); }}
    function number(x) {{ return x == null ? 'unavailable' : Number(x).toFixed(4); }}
    line('Scorer: ' + d.mode + ' · Decisions: ' + d.decision_n + ' · Independent sessions: ' + d.independent_n);
    line('Promotion: ' + (d.promotion.eligible ? 'eligible for explicit promotion' : d.promotion.failures.join(', ')));
    line('Paired evidence: N='+d.promotion.n+' · Divergent N='+d.promotion.divergent_n+' · Days='+d.promotion.prospective_days+' · Excluded='+d.promotion.excluded_n);
    line('Sources: '+JSON.stringify(d.promotion.source_composition)+' · Exclusions: '+JSON.stringify(d.promotion.exclusions));
    line('Exact cohort IDs: '+d.promotion.cohort_ids.join(', '));
    line('Simulator: '+d.simulator_validation.status+' · Validation N='+(d.simulator_validation.metrics.n || 0));
    line('Prospective virtual book: open '+d.virtual_book.open_chains+' · completed '+d.virtual_book.completed_chains+' · censored intervals '+d.virtual_book.censored_intervals);
    d.virtual_book.chains.forEach(function(c) {{
      var detail=document.createElement('details');var title=document.createElement('summary');
      title.textContent='Virtual · '+c.ticker+' · '+c.state.status+' · '+c.chain_id;detail.appendChild(title);el.appendChild(detail);
      line('Source: '+c.outcome_source+' · Simulator: '+c.simulator_version+' · Censored intervals: '+c.censored_intervals,detail);
      line('Modeled option cash / fees / management USD total: '+number(c.state.option_cash_total)+' / '+number(c.state.fees_total)+' / '+number(c.state.management_cost_total),detail);
      var raw=document.createElement('pre');raw.style.whiteSpace='pre-wrap';raw.textContent=JSON.stringify(c.actions,null,2);detail.appendChild(raw);
    }});

    Object.entries(d.calibration).forEach(function(entry) {{
      var name=entry[0], c=entry[1];
      var details=document.createElement('details'); var summary=document.createElement('summary');
      summary.textContent=name+' · N='+c.n+' · Brier='+number(c.brier)+' · Reliability error='+number(c.reliability_error);
      details.appendChild(summary); el.appendChild(details);
      c.buckets.forEach(function(b) {{ line(b.band.join('–')+' · N='+b.n+' · Predicted='+number(b.predicted)+' · Realized='+number(b.frequency)+(b.minimum_n_met?'':' · low N'),details); }});
    }});
    var table=document.createElement('table'); table.style.width='100%';
    var head=document.createElement('tr');
    ['Source','Cohort','Bucket','N','Eligible','Censored','Roll N / rate','Alpha N / USD per share'].forEach(function(x) {{ var th=document.createElement('th');th.textContent=x;head.appendChild(th); }});table.appendChild(head);
    d.cohorts.forEach(function(c) {{ var tr=document.createElement('tr');
      [c.outcome_source,c.dimension,c.bucket,c.n,c.eligible_n,c.censored_n,c.roll_n+' / '+number(c.roll_rate),c.alpha_n+' / '+number(c.incremental_alpha)].forEach(function(x) {{var td=document.createElement('td');td.textContent=x;tr.appendChild(td);}}); table.appendChild(tr);
    }}); el.appendChild(table);
    d.decisions.forEach(function(dec) {{
      var details=document.createElement('details'); var summary=document.createElement('summary');
      summary.textContent=dec.ticker+' · '+dec.timestamp+' · '+dec.divergence+(dec.independent_cohort?'':' · duplicate session');details.appendChild(summary);el.appendChild(details);
      line('Champion actual decision: '+JSON.stringify(dec.champion)+' · Challenger virtual decision: '+JSON.stringify(dec.challenger),details);
      line('Outcome provenance: '+JSON.stringify(dec.outcomes),details);
      dec.candidates.forEach(function(c) {{
        var inner=document.createElement('details');var title=document.createElement('summary');var f=c.features;
        title.textContent=c.id+' · '+(c.selected_v2?'Champion ':'')+(c.selected_v3?'Challenger ':'')+' · V2 '+number(f.score)+' · V3 margin '+number(f.utility_margin)+' · '+(f.eligible?'eligible':f.rejection_reasons.join(', '));
        inner.appendChild(title); details.appendChild(inner);
        line('Coverage '+number(f.overwrite_fraction)+' · Premium '+number(f.expected_premium)+' − upside '+number(f.expected_upside_surrendered)+' − management '+number(f.expected_management_cost)+' − execution '+number(f.expected_execution_cost)+' − tax '+number(f.expected_tax_cost)+' = alpha '+number(f.adjusted_cc_alpha),inner);
        line('Publication 550 · '+(f.qualified_covered_call_state || 'Unassessed')+' · '+(f.tax_rule_warning || 'Standard investor assumptions'),inner);
        line('Terminal regret base / conservative '+number(f.regret_prob_base)+' / '+number(f.regret_prob_conservative)+' · Strike touch '+number(f.strike_touch_prob)+' · Delta 30 / 50 touch '+number(f.delta30_touch_prob)+' / '+number(f.delta50_touch_prob),inner);
        line('Market path / reconstructed delta / censoring: '+JSON.stringify(c.labels),inner);
        line('Surface IV: observed '+number(f.impliedVolatility)+' / expected '+number(f.surface_expected_iv)+' · '+f.surface_interpolation_quality+' · Event variance '+number(f.event_variance_estimate_v2)+' · '+f.event_variance_quality,inner);
        line('Flexibility cost '+number(f.flexibility_cost)+' · Duration-adjusted alpha '+number(f.duration_adjusted_alpha)+' · Benchmark '+(f.benchmark_available?JSON.stringify(f.benchmark_candidate_reference):'unavailable')+' · '+f.sequential_benchmark_assumptions,inner);
        var raw=document.createElement('pre');raw.style.whiteSpace='pre-wrap';raw.textContent=JSON.stringify(f,null,2);inner.appendChild(raw);
      }});
    }});
    if (!d.decision_n) line('No prospective covered-call episodes yet. The next entry scan will capture them.');
  }}).catch(function(e) {{el.textContent='Covered-call diagnostics unavailable: '+e.message;}});
}}

function loadLearningRoadmap() {{
  var el = document.getElementById('learning-roadmap');
  if (!el) return;
  fetch('/api/learning/cohort-timeline', {{cache:'no-store'}}).then(function(r) {{ return r.json(); }}).then(function(d) {{
    if (!d.ok) {{ el.innerHTML = '<span style="color:#fc8181;">Error: ' + (d.error||'unknown') + '</span>'; return; }}
    var g = d.gates || {{}};
    var cohorts = d.cohorts || [];
    var now = Date.now();

    function _bar(label, value, minimum, unit) {{
      var pct = minimum > 0 ? Math.min(100, Math.round(100 * value / minimum)) : (value ? 100 : 0);
      var done = (typeof minimum === 'boolean') ? (value === minimum) : (value >= minimum);
      var barColor = done ? '#38a169' : (pct >= 60 ? '#d69e2e' : '#3182ce');
      var valStr = (value === null || value === undefined) ? '—' : String(value);
      var minStr = typeof minimum === 'boolean' ? 'required' : (minimum + (unit||''));
      return '<div style="margin-bottom:14px;">' +
        '<div style="display:flex;justify-content:space-between;margin-bottom:4px;">' +
          '<span style="font-size:12px;font-weight:600;color:#2d3748;">' + label + '</span>' +
          '<span style="font-size:12px;color:' + (done?'#38a169':'#4a5568') + ';font-weight:' + (done?'700':'400') + ';">' +
            valStr + ' / ' + minStr + (done ? ' ✓' : '') + '</span>' +
        '</div>' +
        '<div style="background:#e2e8f0;border-radius:4px;height:8px;overflow:hidden;">' +
          '<div style="background:' + barColor + ';height:8px;width:' + pct + '%;transition:width .4s;border-radius:4px;"></div>' +
        '</div>' +
      '</div>';
    }}

    var gatesHtml =
      '<div style="display:grid;grid-template-columns:1fr 1fr;gap:0 32px;">' +
      _bar('Unique Decision Dates', g.unique_decision_dates ? g.unique_decision_dates.value : 0, 30) +
      _bar('Unique Weeks', g.unique_weeks ? g.unique_weeks.value : 0, 4) +
      _bar('CV Folds (walk-forward)', g.cv_folds ? g.cv_folds.value : 0, 3) +
      _bar('Beats Baseline', (g.beats_baseline && g.beats_baseline.value===true) ? 1 : 0, 1, ' (requires CV folds)') +
      '</div>';

    // Cohort timeline
    var nowDate = new Date().toISOString().slice(0,10);
    var tlRows = cohorts.map(function(c) {{
      var labeledPct = c.pct_labeled;
      var isMature = c.is_mature;
      var statusColor = c.labeled_3m === c.total_episodes ? '#38a169' : (isMature ? '#d69e2e' : '#3182ce');
      var statusLabel = c.labeled_3m === c.total_episodes ? 'Complete' : (isMature ? 'Labeling' : 'Pending');
      var daysUntil = c.label_open ? Math.max(0, Math.ceil((c.label_open * 1000 - now) / 86400000)) : 0;
      var daysStr = isMature ? '' : (' · in ' + daysUntil + 'd');
      return '<tr style="border-top:1px solid #edf2f7;">' +
        '<td style="padding:7px 10px;font-weight:600;color:#2d3748;">' + c.capture_month + '</td>' +
        '<td style="padding:7px 10px;color:#4a5568;">' + c.total_episodes + '</td>' +
        '<td style="padding:7px 10px;">' +
          '<div style="display:flex;align-items:center;gap:8px;">' +
            '<div style="flex:1;min-width:60px;background:#e2e8f0;border-radius:3px;height:6px;">' +
              '<div style="background:' + statusColor + ';height:6px;width:' + labeledPct + '%;border-radius:3px;"></div>' +
            '</div>' +
            '<span style="font-size:11px;color:#4a5568;white-space:nowrap;">' + c.labeled_3m + ' / ' + c.total_episodes + '</span>' +
          '</div>' +
        '</td>' +
        '<td style="padding:7px 10px;color:#4a5568;">' + (c.last_captured||'—') + '</td>' +
        '<td style="padding:7px 10px;color:#4a5568;white-space:nowrap;">' + c.label_date + daysStr + '</td>' +
        '<td style="padding:7px 10px;"><span style="display:inline-block;padding:2px 7px;border-radius:4px;font-size:10px;font-weight:700;background:' + statusColor + ';color:#fff;">' + statusLabel + '</span></td>' +
      '</tr>';
    }}).join('');

    var tableHtml = tlRows.length ? (
      '<div style="overflow-x:auto;margin-top:16px;">' +
      '<div style="font-size:10px;color:#718096;text-transform:uppercase;font-weight:700;margin-bottom:8px;">Cohort Maturity Timeline</div>' +
      '<table style="width:100%;border-collapse:collapse;font-size:12px;">' +
      '<thead><tr style="color:#718096;font-size:10px;text-transform:uppercase;background:#f7fafc;">' +
        '<th style="padding:6px 10px;text-align:left;">Month</th>' +
        '<th style="padding:6px 10px;text-align:left;">Episodes</th>' +
        '<th style="padding:6px 10px;text-align:left;min-width:140px;">3m Labels</th>' +
        '<th style="padding:6px 10px;text-align:left;">Last Captured</th>' +
        '<th style="padding:6px 10px;text-align:left;">All Eligible By</th>' +
        '<th style="padding:6px 10px;text-align:left;">Status</th>' +
      '</tr></thead><tbody>' + tlRows + '</tbody></table></div>'
    ) : '';

    var lifecycle = g.lifecycle || 'TRAINED';
    var lcColors = {{TRAINED:'#d69e2e',OBSERVE:'#3182ce',PAPER_ACTIVE:'#38a169',SUSPENDED:'#e53e3e',RETIRED:'#a0aec0'}};
    var lcColor = lcColors[lifecycle] || '#4a5568';
    var lcNote = {{
      TRAINED: 'Accumulating labeled cohorts. Gates clear as Oct → Nov → Dec decisions mature (Jan–Mar 2027).',
      OBSERVE: 'Shadow-scoring new decisions. Needs 14+ days + 5 fresh episodes + 5 mature observations to reach PAPER_ACTIVE.',
      PAPER_ACTIVE: 'Live scoring — challenger adjustments are applied to candidate scores.',
      SUSPENDED: 'Edge degradation detected. Suspended until remediated.',
      RETIRED: 'Model retired.',
    }}[lifecycle] || '';

    el.innerHTML =
      '<div style="display:flex;align-items:center;gap:10px;margin-bottom:16px;">' +
        '<span style="display:inline-block;padding:3px 10px;border-radius:5px;font-size:12px;font-weight:700;background:' + lcColor + ';color:#fff;">' + lifecycle + '</span>' +
        '<span style="font-size:12px;color:#718096;">' + lcNote + '</span>' +
      '</div>' +
      '<div style="font-size:10px;color:#718096;text-transform:uppercase;font-weight:700;margin-bottom:10px;">Gate Progress — TRAINED → OBSERVE</div>' +
      gatesHtml +
      tableHtml;
  }}).catch(function(e) {{ el.innerHTML = '<span style="color:#fc8181;">Failed: ' + e.message + '</span>'; }});
}}

function loadLearningPanel(btn) {{
  loadCoveredCallLab();
  loadLearningRoadmap();
  var _t0 = Date.now();
  if (btn) {{ btn.textContent = 'Refreshing…'; btn.disabled = true; }}
  var _restoreBtn = function() {{
    var wait = Math.max(0, 800 - (Date.now() - _t0));
    setTimeout(function() {{ if (btn) {{ btn.textContent = 'Refresh'; btn.disabled = false; }} }}, wait);
  }};
  loadWatchdogPanel();
  var overviewEl = document.getElementById('learning-overview');
  var scoreEl    = document.getElementById('learning-score-cal');
  var featureEl  = document.getElementById('learning-feature-attr');
  var llmEl      = document.getElementById('learning-llm-cal');
  var riskEl     = document.getElementById('learning-risk-audit');
  var ccEl       = document.getElementById('learning-cc-portfolio');
  if (!overviewEl) return;

  fetch('/api/learning/stats').then(function(r) {{ return r.json(); }}).then(function(d) {{
    _restoreBtn();
    if (!d.ok) {{
      overviewEl.innerHTML = '<span style="color:#fc8181;">Error: ' + (d.error||'unknown') + '</span>';
      return;
    }}

    // Overview
    var ov = d.overview || {{}};
    var nEp = ov.total_episodes || 0;
    var nLab = ov.labeled_episodes || 0;
    var nSel = ov.selected_episodes || 0;
    overviewEl.innerHTML =
      '<div style="display:flex;gap:28px;flex-wrap:wrap;">' +
      '<div><div style="font-size:10px;color:#718096;text-transform:uppercase;margin-bottom:2px;">Candidates Captured</div>' +
        '<div style="font-size:20px;font-weight:700;color:#2d3748;">' + nEp + '</div></div>' +
      '<div><div style="font-size:10px;color:#718096;text-transform:uppercase;margin-bottom:2px;">Selected (Recommended)</div>' +
        '<div style="font-size:20px;font-weight:700;color:#2d3748;">' + nSel + '</div></div>' +
      '<div><div style="font-size:10px;color:#718096;text-transform:uppercase;margin-bottom:2px;">90d Outcomes Labeled</div>' +
        '<div style="font-size:20px;font-weight:700;color:#2d3748;">' + nLab + '</div></div>' +
      (ov.earliest_date ? '<div><div style="font-size:10px;color:#718096;text-transform:uppercase;margin-bottom:2px;">Date Range</div>' +
        '<div style="font-size:14px;font-weight:600;color:#4a5568;">' + ov.earliest_date + ' → ' + (ov.latest_date || '…') + '</div></div>' : '') +
      '</div>' +
      (nLab < 10 ? '<p style="margin:14px 0 0;font-size:12px;color:#a0aec0;font-style:italic;">Calibration tables below require ≥10 labeled 90-day outcomes. ' + nLab + ' available so far — check back in 3 months.</p>' : '');

    // Helper: render a calibration table
    function _calTable(rows, cols) {{
      if (!rows || rows.length === 0) {{
        return '<span style="color:#a0aec0;font-style:italic;">No labeled data yet.</span>';
      }}
      var hdr = cols.map(function(c) {{ return '<th style="padding:6px 10px;text-align:left;font-weight:600;">' + c.label + '</th>'; }}).join('');
      var body = rows.map(function(r) {{
        var cells = cols.map(function(c) {{
          var val = r[c.key];
          if (val === null || val === undefined) val = '—';
          if (c.pct && val !== '—') val = (val > 0 ? '+' : '') + val + '%';
          if (c.color && val !== '—') {{
            var cl = val.toString().startsWith('+') ? '#38a169' : (val.toString().startsWith('-') ? '#e53e3e' : '#2d3748');
            return '<td style="padding:6px 10px;color:' + cl + ';font-weight:600;">' + val + '</td>';
          }}
          return '<td style="padding:6px 10px;color:#4a5568;">' + val + '</td>';
        }}).join('');
        return '<tr style="border-top:1px solid #edf2f7;">' + cells + '</tr>';
      }}).join('');
      return '<div style="overflow-x:auto;"><table style="width:100%;border-collapse:collapse;font-size:13px;">' +
        '<thead style="background:#f7fafc;"><tr style="color:#718096;font-size:11px;text-transform:uppercase;">' + hdr + '</tr></thead>' +
        '<tbody>' + body + '</tbody></table></div>';
    }}

    // Score calibration
    var sCols = [
      {{key:'bucket',label:'Score Range'}},
      {{key:'n',label:'N'}},
      {{key:'mean_return_pct',label:'Mean Return',pct:true,color:true}},
      {{key:'mean_spy_pct',label:'Mean SPY',pct:true,color:true}},
      {{key:'mean_alpha_pct',label:'Mean Alpha',pct:true,color:true}},
    ];
    scoreEl.innerHTML = _calTable(d.score_calibration, sCols);

    // Feature attribution — one sub-table per component
    var fa = d.feature_attribution || {{}};
    var fCols = [{{key:'bucket',label:'Score Range'}},{{key:'n',label:'N'}},{{key:'mean_alpha_pct',label:'Mean 90d Alpha',pct:true,color:true}}];
    var fHtml = '';
    ['Q','V','PF','C','EC'].forEach(function(k) {{
      var name = {{Q:'Quality',V:'Valuation',PF:'Portfolio Fit',C:'Catalyst',EC:'Evidence Confidence'}}[k];
      fHtml += '<div style="margin-bottom:14px;">' +
        '<div style="font-size:12px;font-weight:700;color:#4a5568;margin-bottom:6px;">' + name + ' (' + k + ')</div>' +
        _calTable(fa[k], fCols) + '</div>';
    }});
    featureEl.innerHTML = fHtml || '<span style="color:#a0aec0;font-style:italic;">No labeled data yet.</span>';

    // LLM calibration
    var llmCols = [
      {{key:'stars',label:'Conviction Stars'}},
      {{key:'n',label:'N Selected'}},
      {{key:'hit_rate_pct',label:'Hit Rate (alpha>0)'}},
      {{key:'mean_alpha_pct',label:'Mean Alpha',pct:true,color:true}},
    ];
    var llmRows = (d.llm_calibration || []).map(function(r) {{
      var s = r.stars === -1 ? 'N/A (no data)' : (r.stars + ' ★');
      return Object.assign({{}}, r, {{stars: s}});
    }});
    llmEl.innerHTML = _calTable(llmRows.length ? llmRows : null, llmCols);

    // Risk gate audit
    var rCols = [
      {{key:'rule',label:'Rule'}},
      {{key:'n_blocked',label:'Blocked'}},
      {{key:'losses_avoided',label:'Losses Avoided'}},
      {{key:'alpha_missed',label:'Alpha Missed'}},
      {{key:'mean_alpha_pct',label:'Mean Blocked Alpha',pct:true,color:true}},
    ];
    riskEl.innerHTML = (d.risk_audit && d.risk_audit.length)
      ? _calTable(d.risk_audit, rCols)
      : '<span style="color:#a0aec0;font-style:italic;">No counterfactual data yet — outcomes are labeled for risk-rejected intents once 90 days have elapsed.</span>';

    // Active model card with uncertainty bands (0343)
    var modelCardEl = document.getElementById('learning-model-card');
    if (modelCardEl) {{
      var mc = d.active_model_card;
      if (!mc) {{
        modelCardEl.innerHTML = '<span style="color:#a0aec0;font-style:italic;">No PAPER_ACTIVE model yet.</span>';
      }} else {{
        var precisionColor = {{HIGH:'#38a169',MEDIUM:'#d69e2e',LOW:'#e53e3e',INSUFFICIENT_DATA:'#a0aec0'}};
        var edgeColor = {{POSITIVE:'#38a169',INCONCLUSIVE:'#d69e2e',NEGATIVE:'#e53e3e',INSUFFICIENT_DATA:'#a0aec0'}};
        var prec = mc.alpha_precision || 'INSUFFICIENT_DATA';
        var edge = mc.alpha_edge_evidence || 'INSUFFICIENT_DATA';
        var q_spread = mc.top_vs_bottom_quintile_alpha;
        var qPct = q_spread !== null && q_spread !== undefined ? ((q_spread*100).toFixed(2)+'%') : '—';
        var ciLow  = mc.ranking_spread_ci_low  !== null && mc.ranking_spread_ci_low  !== undefined ? (mc.ranking_spread_ci_low*100).toFixed(2)+'%' : null;
        var ciHigh = mc.ranking_spread_ci_high !== null && mc.ranking_spread_ci_high !== undefined ? (mc.ranking_spread_ci_high*100).toFixed(2)+'%' : null;
        var ciStr  = (ciLow && ciHigh) ? (ciLow + ' – ' + ciHigh) : '—';
        modelCardEl.innerHTML =
          '<div style="display:flex;gap:20px;flex-wrap:wrap;align-items:flex-start;">' +
          '<div>' +
            '<div style="font-size:10px;color:#718096;text-transform:uppercase;margin-bottom:2px;">Model</div>' +
            '<div style="font-size:14px;font-weight:700;color:#2d3748;">' + mc.model_version + '</div>' +
            '<div style="font-size:11px;color:#718096;margin-top:2px;">' + mc.training_n + ' training rows · ' + (mc.unique_tickers||'?') + ' tickers · ' + (mc.cv_folds||0) + ' CV folds</div>' +
          '</div>' +
          '<div style="background:#f7fafc;border-radius:8px;padding:12px 16px;">' +
            '<div style="font-size:10px;color:#718096;text-transform:uppercase;margin-bottom:4px;">Out-of-Sample Ranking Alpha Spread</div>' +
            '<div style="font-size:22px;font-weight:700;color:#2d3748;">' + qPct + '</div>' +
            '<div style="font-size:12px;color:#4a5568;margin-top:2px;">90% CI: ' + ciStr + '</div>' +
            '<div style="margin-top:6px;display:flex;gap:6px;">' +
              '<span style="display:inline-block;padding:2px 8px;border-radius:4px;font-size:11px;font-weight:700;background:' + precisionColor[prec] + ';color:#fff;">Precision: ' + prec + '</span>' +
              '<span style="display:inline-block;padding:2px 8px;border-radius:4px;font-size:11px;font-weight:700;background:' + edgeColor[edge] + ';color:#fff;">Edge: ' + edge + '</span>' +
            '</div>' +
          '</div>' +
          '<div>' +
            '<div style="font-size:10px;color:#718096;text-transform:uppercase;margin-bottom:2px;">Beats Baseline</div>' +
            '<div style="font-size:18px;font-weight:700;color:' + (mc.beats_baseline ? '#38a169' : '#e53e3e') + ';">' + (mc.beats_baseline ? 'Yes' : (mc.beats_baseline===false ? 'No' : '—')) + '</div>' +
          '</div>' +
          '</div>';
      }}
    }}

  }}).catch(function(e) {{
    _restoreBtn();
    if (overviewEl) overviewEl.innerHTML = '<span style="color:#fc8181;">Failed to load: ' + e.message + '</span>';
  }});

  // Learning Readiness card (0385)
  var readinessEl = document.getElementById('learning-readiness-card');
  if (readinessEl) {{
    fetch('/api/learning/readiness').then(function(r) {{ return r.json(); }}).then(function(d) {{
      if (!d.ok) {{ readinessEl.innerHTML = '<span style="color:#fc8181;">Error: ' + (d.error||'unknown') + '</span>'; return; }}
      var rp = d.report || {{}};
      var macroEl = document.getElementById('macro-experiment-panel');
      if (macroEl) {{
        var mx = rp.macro_experiment || {{}};
        var safeMacro = function(v) {{ var el = document.createElement('span'); el.textContent = String(v == null ? '—' : v); return el.innerHTML; }};
        var pctMacro = function(v) {{ return typeof v === 'number' ? (v * 100).toFixed(2) + '%' : '—'; }};
        var ciMacro = mx.mean_ci ? '[' + mx.mean_ci.map(pctMacro).join(', ') + ']' : 'Not estimable';
        var mxHtml = '<b>' + safeMacro(mx.evidence_state || 'UNAVAILABLE') + '</b>';
        mxHtml += '<p>Acceptance: ' + safeMacro(mx.acceptance ? mx.acceptance.config_version : 'Unavailable') +
          ' · Epoch: ' + safeMacro(mx.epoch_id ? mx.epoch_id.slice(0, 12) : 'Awaiting registration') + '</p>';
        mxHtml += '<p>Prospective cohorts: ' + safeMacro(mx.prospective_cohorts) + ' · Divergent: ' + safeMacro(mx.divergent_cohorts) +
          ' · 90d matured divergent: ' + safeMacro(mx.matured_divergent) + ' · Excluded: ' + safeMacro(mx.excluded_cohorts) + '</p>';
        mxHtml += '<p>Macro wins / control wins / ties: ' + safeMacro(mx.macro_wins) + ' / ' + safeMacro(mx.control_wins) + ' / ' + safeMacro(mx.ties) +
          '<br>Mean selection delta: ' + pctMacro(mx.mean_selection_delta) + ' · 95% CI: ' + safeMacro(ciMacro) + '</p>';
        mxHtml += '<p>Primary: 63 trading sessions, approximately 90 days. Early outcomes and dimension analyses are diagnostics. Production influence remains zero.</p>';
        mxHtml += '<p>Latest common dimensions: ' + safeMacro((mx.latest_common_dimensions || []).join(', ') || 'None') + '</p>';
        mxHtml += '<p>Prospective clock: ' + safeMacro(mx.collection_started_at ? new Date(mx.collection_started_at * 1000).toLocaleString() : 'Awaiting a passing real coverage canary') + '</p>';
        mxHtml += '<p>Median selection delta: ' + pctMacro(mx.median_selection_delta) +
          ' · Matured but unevaluable: ' + safeMacro(mx.unevaluable_matured || 0) + '</p>';
        if (mx.secondary) {{
          mxHtml += '<p>Early diagnostics — 1w: ' + pctMacro(mx.secondary['1w'].mean) +
            ' (N=' + safeMacro(mx.secondary['1w'].n) + ') · 1m: ' + pctMacro(mx.secondary['1m'].mean) +
            ' (N=' + safeMacro(mx.secondary['1m'].n) + ')</p>';
        }}
        if (mx.exclusions) {{
          Object.keys(mx.exclusions).forEach(function(k) {{ mxHtml += '<p>Excluded: ' + safeMacro(k) + ' — ' + safeMacro(mx.exclusions[k]) + '</p>'; }});
        }}
        if (mx.dimension_ablations) {{
          mxHtml += '<table style="width:100%;text-align:left;"><tr><th>Exploratory dimension</th><th>N</th><th>Δ alpha</th><th>Δ MAE</th></tr>';
          Object.keys(mx.dimension_ablations).forEach(function(k) {{ var a = mx.dimension_ablations[k];
            mxHtml += '<tr><td>' + safeMacro(k) + '</td><td>' + safeMacro(a.n) + '</td><td>' + pctMacro(a.mean) + '</td><td>' + pctMacro(a.delta_mae) + '</td></tr>';
          }});
          mxHtml += '</table>';
        }}
        mxHtml += '<p>' + (mx.blockers || []).concat(mx.risk_blockers || []).map(safeMacro).join(' · ') + '</p>';
        macroEl.innerHTML = mxHtml;
      }}
      var lc = rp.current_lifecycle || '—';
      var lcColors = {{TRAINED:'#d69e2e',OBSERVE:'#3182ce',PAPER_ACTIVE:'#38a169',SUSPENDED:'#e53e3e',RETIRED:'#a0aec0'}};
      var lcColor = lcColors[lc] || '#4a5568';
      var gatesHtml = '';
      var gMap = rp.promotion_gates || {{}};
      var gResColors = {{PASS:'#38a169',FAIL:'#e53e3e',NOT_EVALUABLE:'#d69e2e'}};
      Object.keys(gMap).forEach(function(gk) {{
        var g = gMap[gk];
        var res = g.result || (g.pass ? 'PASS' : 'FAIL');
        var col = gResColors[res] || '#a0aec0';
        gatesHtml += '<span style="display:inline-block;margin:2px 3px;padding:2px 7px;background:' + col + ';color:#fff;border-radius:4px;font-size:10px;font-weight:700;">' +
          gk.replace(/_/g,' ') + ': ' + res + '</span>';
      }});
      var dhColor = {{ok:'#38a169',warn:'#d69e2e',block:'#e53e3e'}}[rp.data_health] || '#a0aec0';
      var _sbLC = document.getElementById('learning-status-lifecycle');
      if (_sbLC) {{ _sbLC.textContent = lc; _sbLC.style.color = lcColor; }}
      var _sbDH = document.getElementById('learning-status-health');
      if (_sbDH) {{ _sbDH.textContent = (rp.data_health||'—').toUpperCase(); _sbDH.style.color = dhColor; }}
      var _sbMat = document.getElementById('learning-status-maturity');
      if (_sbMat) {{
        var _matLabel = rp.next_maturity_date || '—';
        if (rp.next_maturity_estimated && rp.next_maturity_date) _matLabel = 'est. ' + rp.next_maturity_date;
        _sbMat.textContent = _matLabel;
        if (rp.next_maturity_estimated) _sbMat.style.color = '#a0aec0';
      }}
      var _sbTrain = document.getElementById('learning-status-next-train');
      if (_sbTrain) {{
        if (rp.next_training_date === 'ready') {{
          _sbTrain.textContent = 'Ready now';
          _sbTrain.style.color = '#38a169';
        }} else {{
          _sbTrain.textContent = rp.next_training_date || '—';
          _sbTrain.style.color = '#4a5568';
        }}
      }}
      var incSpread = rp.incremental_ranking_spread;
      var incStr = incSpread !== null && incSpread !== undefined ? ((incSpread*100).toFixed(2)+'%') : '—';
      var incColor = incSpread > 0 ? '#38a169' : (incSpread < 0 ? '#e53e3e' : '#4a5568');
      // Decision evidence section (0392) — only shown when enough divergent cohorts
      var nDiv = rp.n_divergent_cohorts || 0;
      var decisionHtml = '';
      if (nDiv >= 3) {{
        var winRate = rp.challenger_win_rate;
        var winRateStr = winRate !== null && winRate !== undefined ? (winRate*100).toFixed(1)+'%' : '—';
        var winColor = winRate > 0.5 ? '#38a169' : (winRate < 0.5 ? '#e53e3e' : '#4a5568');
        var msd = rp.mean_selection_delta;
        var msdStr = msd !== null && msd !== undefined ? ((msd*100).toFixed(2)+'%') : '—';
        var msdColor = msd > 0 ? '#38a169' : (msd < 0 ? '#e53e3e' : '#4a5568');
        decisionHtml = '<div style="margin-top:12px;padding-top:10px;border-top:1px solid #e2e8f0;">' +
          '<div style="font-size:10px;color:#718096;text-transform:uppercase;margin-bottom:6px;font-weight:700;">Decision Evidence (' + nDiv + ' divergent cohorts)</div>' +
          '<div style="display:flex;gap:14px;flex-wrap:wrap;">' +
          '<div><div style="font-size:10px;color:#718096;text-transform:uppercase;">Win Rate</div><div style="font-size:13px;font-weight:700;color:' + winColor + ';">' + winRateStr + '</div></div>' +
          '<div><div style="font-size:10px;color:#718096;text-transform:uppercase;">Mean Δ</div><div style="font-size:13px;font-weight:700;color:' + msdColor + ';">' + msdStr + '</div></div>' +
          '<div><div style="font-size:10px;color:#718096;text-transform:uppercase;">W/L/T</div><div style="font-size:13px;font-weight:700;color:#2d3748;">' + (rp.challenger_wins||0) + '/' + (rp.base_wins||0) + '/' + (rp.ties||0) + '</div></div>' +
          '</div></div>';
      }}
      var gateTargetLabel = rp.promotion_target_state ? ' → ' + rp.promotion_target_state.replace('_',' ') : '';
      readinessEl.innerHTML =
        '<div style="display:flex;gap:16px;flex-wrap:wrap;margin-bottom:12px;">' +
        '<div><div style="font-size:10px;color:#718096;text-transform:uppercase;">Horizon</div><div style="font-size:13px;font-weight:700;color:#2d3748;">' + (rp.training_horizon_version||rp.canonical_horizon||'—') + '</div></div>' +
        '<div><div style="font-size:10px;color:#718096;text-transform:uppercase;">Lifecycle</div><div style="font-size:13px;font-weight:700;color:' + lcColor + ';">' + lc + '</div></div>' +
        '<div><div style="font-size:10px;color:#718096;text-transform:uppercase;">Eligible Episodes</div><div style="font-size:13px;font-weight:700;color:#2d3748;">' + (rp.eligible_episodes||0) + '</div></div>' +
        '<div><div style="font-size:10px;color:#718096;text-transform:uppercase;">Mature Obs</div><div style="font-size:13px;font-weight:700;color:#2d3748;">' + (rp.mature_observations||0) + '</div></div>' +
        '<div><div style="font-size:10px;color:#718096;text-transform:uppercase;">Cohort Days</div><div style="font-size:13px;font-weight:700;color:#2d3748;">' + (rp.independent_cohort_days||0) + '</div></div>' +
        '<div><div style="font-size:10px;color:#718096;text-transform:uppercase;">Incremental Spread</div><div style="font-size:13px;font-weight:700;color:' + incColor + ';">' + incStr + '</div></div>' +
        '<div><div style="font-size:10px;color:#718096;text-transform:uppercase;">Data Health</div><div style="font-size:13px;font-weight:700;color:' + dhColor + ';">' + (rp.data_health||'—').toUpperCase() + '</div></div>' +
        (rp.next_maturity_date ? '<div><div style="font-size:10px;color:#718096;text-transform:uppercase;">Next Maturity</div><div style="font-size:13px;font-weight:700;color:#4a5568;">' + rp.next_maturity_date + '</div></div>' : '') +
        '</div>' +
        decisionHtml +
        (gatesHtml ? '<div style="margin-top:10px;"><div style="font-size:10px;color:#718096;text-transform:uppercase;margin-bottom:4px;">Promotion Gates' + gateTargetLabel + '</div>' + gatesHtml + '</div>' : '') +
        (rp.promotion_failed && rp.promotion_failed.length ? '<div style="margin-top:8px;font-size:11px;color:#e53e3e;font-weight:600;">Blockers: ' + rp.promotion_failed.join(', ') + '</div>' : '');
    }}).catch(function(e) {{
      if (readinessEl) readinessEl.innerHTML = '<span style="color:#fc8181;">Failed to load: ' + e.message + '</span>';
    }});
  }}

  // Experiment Pipeline Status card
  var expStatusEl = document.getElementById('learning-experiment-status');
  if (expStatusEl) {{
    fetch('/api/learning/readiness').then(function(r) {{ return r.json(); }}).then(function(d) {{
      if (!d.ok) {{ expStatusEl.innerHTML = '<span style="color:#fc8181;">Error loading readiness data</span>'; return; }}
      var rp = d.report || {{}};
      var ir  = rp.integrity_record  || null;
      var sc  = rp.shadow_canary     || null;
      var pc  = rp.paper_canary      || null;
      var ep  = rp.episode_stats     || null;

      // ── Operational integrity record ──────────────────────────────────────
      var irHtml = '';
      if (ir) {{
        var irPass = ir.failed === 0;
        var irColor = irPass ? '#38a169' : '#e53e3e';
        var irDate = (ir.recorded_at || '').slice(0,10);
        var irSha = (ir.commit_sha || '').slice(0,10);
        var canary = ir.canary_audit_result || '—';
        var canaryColor = /^PASS/.test(canary) ? '#38a169' : (/^FAIL/.test(canary) ? '#e53e3e' : '#d69e2e');
        irHtml =
          '<div style="margin-bottom:14px;">' +
          '<div style="font-size:10px;color:#718096;text-transform:uppercase;margin-bottom:6px;font-weight:700;">Operational Integrity Record <span style="color:#a0aec0;font-weight:400;">(' + irDate + ' · ' + irSha + ')</span></div>' +
          '<div style="display:flex;gap:14px;flex-wrap:wrap;margin-bottom:6px;">' +
          '<div><div style="font-size:10px;color:#718096;text-transform:uppercase;">Tests</div><div style="font-size:13px;font-weight:700;color:' + irColor + ';">' + (ir.passed||0) + ' passed</div></div>' +
          '<div><div style="font-size:10px;color:#718096;text-transform:uppercase;">Skipped</div><div style="font-size:13px;font-weight:700;color:#718096;">' + (ir.skipped||0) + '</div></div>' +
          '<div><div style="font-size:10px;color:#e53e3e;text-transform:uppercase;">Failed</div><div style="font-size:13px;font-weight:700;color:' + (ir.failed ? '#e53e3e' : '#38a169') + ';">' + (ir.failed||0) + '</div></div>' +
          '<div><div style="font-size:10px;color:#718096;text-transform:uppercase;">Strategy Hash</div><div style="font-size:13px;font-weight:700;color:#4a5568;font-family:monospace;">' + (ir.strategy_hash||'—') + '</div></div>' +
          '<div><div style="font-size:10px;color:#718096;text-transform:uppercase;">Policy Hash</div><div style="font-size:13px;font-weight:700;color:#4a5568;font-family:monospace;">' + (ir.policy_hash||'—') + '</div></div>' +
          '</div>' +
          '<div style="font-size:11px;padding:4px 8px;background:#f7fafc;border-radius:4px;border-left:3px solid ' + canaryColor + ';">' +
          '<span style="color:#718096;">Canary at start: </span><span style="color:' + canaryColor + ';font-weight:600;">' + canary.split('—')[0].trim() + '</span>' +
          (ir.canary_audit_note ? '<span style="color:#a0aec0;"> — ' + ir.canary_audit_note + '</span>' : '') +
          '</div></div>';
      }} else {{
        irHtml = '<div style="margin-bottom:14px;color:#a0aec0;font-style:italic;font-size:12px;">No integrity record found (config/experiment_integrity_record.json)</div>';
      }}

      // ── Acceptance milestone checklist ────────────────────────────────────
      function _milestone(label, artifact, extra) {{
        var done = artifact !== null;
        var icon = done ? '✓' : '✗';
        var col  = done ? '#38a169' : '#a0aec0';
        var date = done ? ((artifact.recorded_at||'').slice(0,10)) : '';
        var sha  = done ? ((artifact.source_commit_sha||'').slice(0,8)) : '';
        var detail = done
          ? '<span style="color:#718096;font-size:10px;margin-left:6px;">' + date + (sha ? ' · ' + sha : '') + (extra ? ' · ' + extra : '') + '</span>'
          : '';
        return '<div style="display:flex;align-items:center;gap:6px;padding:3px 0;">' +
          '<span style="font-size:13px;font-weight:700;color:' + col + ';width:14px;">' + icon + '</span>' +
          '<span style="font-size:12px;color:#2d3748;">' + label + '</span>' + detail + '</div>';
      }}
      var sweepsExist = (rp.current_lifecycle && rp.current_lifecycle !== 'none') || (ep && ep.total > 0);
      var modelTrained = !!(rp.current_lifecycle && rp.current_lifecycle !== 'none');
      var irExists = ir !== null;
      var baselineExists = rp.experiment_baseline !== null && rp.experiment_baseline !== undefined;
      var milestoneHtml =
        '<div style="margin-bottom:14px;">' +
        '<div style="font-size:10px;color:#718096;text-transform:uppercase;margin-bottom:6px;font-weight:700;">Acceptance Milestones</div>' +
        _milestone('Operational integrity recorded', irExists ? ir : null) +
        _milestone('Baseline frozen', baselineExists ? (rp.experiment_baseline||{{}}) : null) +
        _milestone('Episodes accumulating', ep && ep.total > 0 ? {{recorded_at: '', source_commit_sha: ''}} : null,
                   ep ? (ep.total + ' eps · ' + (ep.tickers||0) + ' tickers') : '') +
        _milestone('First OBSERVE sweep completed', rp.current_lifecycle ? {{recorded_at:'',source_commit_sha:''}} : null) +
        _milestone('Shadow canary PASS', sc, sc ? 'mode=' + (sc.mode||'shadow') : '') +
        _milestone('Paper canary PASS', pc, pc ? 'mode=' + (pc.mode||'paper') : '') +
        '</div>';

      // ── Episode maturity timeline ─────────────────────────────────────────
      var matHtml = '';
      if (ep && ep.total > 0 && ep.first_at) {{
        // first_at is a Unix timestamp (float)
        var firstMs = ep.first_at * 1000;
        var matMs   = firstMs + 91 * 24 * 3600 * 1000;  // ~91 calendar days for calendar_v1
        var matDate = new Date(matMs).toISOString().slice(0,10);
        var now = Date.now();
        var daysLeft = Math.ceil((matMs - now) / 86400000);
        var lastDate = ep.last_at ? new Date(ep.last_at * 1000).toISOString().slice(0,10) : '—';
        var progressPct = Math.min(100, Math.max(0, Math.round(100 * (now - firstMs) / (matMs - firstMs))));
        matHtml =
          '<div>' +
          '<div style="font-size:10px;color:#718096;text-transform:uppercase;margin-bottom:6px;font-weight:700;">Episode Maturity Timeline</div>' +
          '<div style="display:flex;gap:14px;flex-wrap:wrap;margin-bottom:8px;">' +
          '<div><div style="font-size:10px;color:#718096;text-transform:uppercase;">Episodes</div><div style="font-size:13px;font-weight:700;color:#2d3748;">' + ep.total + '</div></div>' +
          '<div><div style="font-size:10px;color:#718096;text-transform:uppercase;">Tickers</div><div style="font-size:13px;font-weight:700;color:#2d3748;">' + (ep.tickers||0) + '</div></div>' +
          '<div><div style="font-size:10px;color:#718096;text-transform:uppercase;">Last Captured</div><div style="font-size:13px;font-weight:700;color:#2d3748;">' + lastDate + '</div></div>' +
          '<div><div style="font-size:10px;color:#718096;text-transform:uppercase;">First Cohort Matures</div><div style="font-size:13px;font-weight:700;color:#4a5568;">' + matDate + '</div></div>' +
          (daysLeft > 0 ? '<div><div style="font-size:10px;color:#718096;text-transform:uppercase;">Days Until Maturity</div><div style="font-size:13px;font-weight:700;color:#d69e2e;">' + daysLeft + 'd</div></div>' : '') +
          '</div>' +
          '<div style="background:#e2e8f0;border-radius:4px;height:6px;overflow:hidden;">' +
          '<div style="background:#3182ce;height:6px;width:' + progressPct + '%;transition:width .4s;"></div>' +
          '</div>' +
          '<div style="font-size:10px;color:#718096;margin-top:3px;">' + progressPct + '% of 91-day maturity window elapsed</div>' +
          '</div>';
      }}

      expStatusEl.innerHTML = irHtml + milestoneHtml + matHtml;
    }}).catch(function(e) {{
      if (expStatusEl) expStatusEl.innerHTML = '<span style="color:#fc8181;">Failed to load: ' + e.message + '</span>';
    }});
  }}

  // Champion / Challenger portfolio books (0340)
  if (ccEl) {{
    fetch('/api/learning/champion-challenger').then(function(r) {{ return r.json(); }}).then(function(d) {{
      function _bookCard(book, label, color) {{
        if (!book || !book.available) return '<div style="flex:1;min-width:200px;padding:14px 18px;background:#f7fafc;border-radius:8px;color:#a0aec0;font-style:italic;">No data yet</div>';
        var cum = book.cumulative_return_cost_basis;
        var cumPct = cum !== null && cum !== undefined ? ((cum * 100).toFixed(2) + '%') : '—';
        var cumColor = cum > 0 ? '#38a169' : (cum < 0 ? '#e53e3e' : '#718096');
        var dd = book.max_drawdown;
        var ddPct = dd !== null && dd !== undefined ? ((dd * 100).toFixed(2) + '%') : '—';
        var wr = book.win_rate !== null && book.win_rate !== undefined ? (book.win_rate * 100).toFixed(1) + '%' : '—';
        var pf = book.profit_factor !== null && book.profit_factor !== undefined ? book.profit_factor.toFixed(2) : '—';
        return '<div style="flex:1;min-width:200px;padding:14px 18px;background:#f7fafc;border-radius:8px;">' +
          '<div style="font-size:11px;font-weight:700;color:' + color + ';text-transform:uppercase;margin-bottom:8px;">' + label + '</div>' +
          '<div style="display:flex;flex-wrap:wrap;gap:12px;">' +
          '<div><div style="font-size:10px;color:#718096;text-transform:uppercase;">Cum. Return</div>' +
            '<div style="font-size:18px;font-weight:700;color:' + cumColor + ';">' + cumPct + '</div></div>' +
          '<div><div style="font-size:10px;color:#718096;text-transform:uppercase;">Max DD</div>' +
            '<div style="font-size:18px;font-weight:700;color:#e53e3e;">' + ddPct + '</div></div>' +
          '<div><div style="font-size:10px;color:#718096;text-transform:uppercase;">Trades</div>' +
            '<div style="font-size:18px;font-weight:700;color:#2d3748;">' + (book.trade_count||0) + '</div></div>' +
          '<div><div style="font-size:10px;color:#718096;text-transform:uppercase;">Win Rate</div>' +
            '<div style="font-size:14px;font-weight:600;color:#2d3748;">' + wr + '</div></div>' +
          '<div><div style="font-size:10px;color:#718096;text-transform:uppercase;">Profit Factor</div>' +
            '<div style="font-size:14px;font-weight:600;color:#2d3748;">' + pf + '</div></div>' +
          '<div><div style="font-size:10px;color:#718096;text-transform:uppercase;">Deployed</div>' +
            '<div style="font-size:14px;font-weight:600;color:#2d3748;">' + (book.deployed_pct||0).toFixed(1) + '%</div></div>' +
          '<div><div style="font-size:10px;color:#718096;text-transform:uppercase;">Open Pos.</div>' +
            '<div style="font-size:14px;font-weight:600;color:#2d3748;">' + (book.open_positions||0) + '</div></div>' +
          '<div><div style="font-size:10px;color:#718096;text-transform:uppercase;">Turnover</div>' +
            '<div style="font-size:14px;font-weight:600;color:#2d3748;">' + (book.turnover||0).toFixed(2) + 'x</div></div>' +
          '</div></div>';
      }}

      var _expBadge = (d.mtm_nav_available)
        ? ''
        : '<span style="font-size:10px;padding:1px 7px;border-radius:10px;background:#ecc94b;color:#744210;font-weight:700;">EXPERIMENTAL — cost-basis accounting</span>';
      var html = '<div style="display:flex;gap:8px;align-items:center;margin-bottom:8px;">' +
        '<span style="font-size:11px;font-weight:700;color:#718096;text-transform:uppercase;">Portfolio Simulation</span>' +
        _expBadge +
        '</div>' +
        '<div style="display:flex;gap:14px;flex-wrap:wrap;">' +
        _bookCard(d.champion_book, 'Champion Book', '#2b6cb0') +
        _bookCard(d.challenger_book, 'Challenger Book', '#6b46c1') +
        '</div>';

      // Per-trade stats row
      var ch = d.champion || {{}};
      var cr = d.challenger || {{}};
      var _fmt = function(v, pct) {{
        if (v === null || v === undefined) return '—';
        var n = pct ? (v * 100).toFixed(2) + '%' : v.toFixed(4);
        if (pct) return (v > 0 ? '<span style="color:#38a169;">' : (v < 0 ? '<span style="color:#e53e3e;">' : '<span>')) + n + '</span>';
        return n;
      }};
      html += '<div style="margin-top:14px;">' +
        '<div style="font-size:11px;font-weight:700;color:#718096;text-transform:uppercase;margin-bottom:8px;">Per-Trade Outcomes (90d, labeled fills)</div>' +
        '<table style="width:100%;border-collapse:collapse;font-size:12px;">' +
        '<thead><tr style="background:#f7fafc;color:#718096;font-size:10px;text-transform:uppercase;">' +
        '<th style="padding:5px 8px;text-align:left;">Arm</th>' +
        '<th style="padding:5px 8px;">N fills</th>' +
        '<th style="padding:5px 8px;">Alpha mean</th>' +
        '<th style="padding:5px 8px;">Hit rate</th>' +
        '<th style="padding:5px 8px;">Decision ret.</th>' +
        '<th style="padding:5px 8px;">MAE</th>' +
        '<th style="padding:5px 8px;">MFE</th>' +
        '<th style="padding:5px 8px;">Impl. shortfall</th>' +
        '</tr></thead><tbody>' +
        '<tr style="border-top:1px solid #edf2f7;">' +
        '<td style="padding:5px 8px;font-weight:700;color:#2b6cb0;">Champion</td>' +
        '<td style="padding:5px 8px;text-align:center;">' + (ch.n_labeled||0) + '</td>' +
        '<td style="padding:5px 8px;text-align:center;">' + _fmt(ch.alpha_mean, true) + '</td>' +
        '<td style="padding:5px 8px;text-align:center;">' + (ch.hit_rate !== null && ch.hit_rate !== undefined ? (ch.hit_rate*100).toFixed(1)+'%' : '—') + '</td>' +
        '<td style="padding:5px 8px;text-align:center;">' + _fmt(ch.decision_return_mean, true) + '</td>' +
        '<td style="padding:5px 8px;text-align:center;">' + _fmt(ch.mae_mean, true) + '</td>' +
        '<td style="padding:5px 8px;text-align:center;">' + _fmt(ch.mfe_mean, true) + '</td>' +
        '<td style="padding:5px 8px;text-align:center;">' + _fmt(ch.impl_shortfall_mean, true) + '</td>' +
        '</tr><tr style="border-top:1px solid #edf2f7;">' +
        '<td style="padding:5px 8px;font-weight:700;color:#6b46c1;">Challenger</td>' +
        '<td style="padding:5px 8px;text-align:center;">' + (cr.n_labeled||0) + '</td>' +
        '<td style="padding:5px 8px;text-align:center;">' + _fmt(cr.alpha_mean, true) + '</td>' +
        '<td style="padding:5px 8px;text-align:center;">' + (cr.hit_rate !== null && cr.hit_rate !== undefined ? (cr.hit_rate*100).toFixed(1)+'%' : '—') + '</td>' +
        '<td style="padding:5px 8px;text-align:center;">' + _fmt(cr.decision_return_mean, true) + '</td>' +
        '<td style="padding:5px 8px;text-align:center;">' + _fmt(cr.mae_mean, true) + '</td>' +
        '<td style="padding:5px 8px;text-align:center;">' + _fmt(cr.mfe_mean, true) + '</td>' +
        '<td style="padding:5px 8px;text-align:center;">' + _fmt(cr.impl_shortfall_mean, true) + '</td>' +
        '</tr></tbody></table>' +
        '<div style="margin-top:6px;font-size:11px;color:#a0aec0;">' +
        'Variants recorded: ' + (d.variants_recorded||0) + ' · Would diverge: ' + (d.variants_would_diverge||0) +
        (d.active_model ? ' · Active model: ' + d.active_model.model_version : '') +
        '</div></div>';

      ccEl.innerHTML = html;
    }}).catch(function(e) {{
      if (ccEl) ccEl.innerHTML = '<span style="color:#fc8181;">Failed to load: ' + e.message + '</span>';
    }});
  }}
}}

// ── Agent status badge ────────────────────────────────────────────────────────
var _agentStatusTimer   = null;
var _agentTickTimer     = null;
var _agentStatusData    = null;

function _fmtDur(s) {{
  if (s < 60) return s + 's';
  return Math.floor(s / 60) + 'm ' + (s % 60) + 's';
}}

function _renderAgentBadge() {{
  var badge = document.getElementById('agent-status-badge');
  if (!badge || !_agentStatusData) return;
  var d = _agentStatusData;
  if (d.running) {{
    var names = (d.agents || []).join(', ') || 'agents';
    var extra = '';
    if (d.running_since) {{
      var elapsed = Math.floor(Date.now() / 1000 - d.running_since);
      var totalEst = (d.agents || []).reduce(function(sum, a) {{
        return sum + (d.avg_durations && d.avg_durations[a] ? d.avg_durations[a] : 90);
      }}, 0);
      var remaining = Math.max(0, totalEst - elapsed);
      extra = ' &middot; ' + _fmtDur(elapsed);
      if (remaining > 5) extra += ' &middot; ~' + _fmtDur(remaining) + ' left';
    }}
    badge.innerHTML = '<span style="display:inline-flex;align-items:center;gap:5px;">'
      + '<span style="width:7px;height:7px;border-radius:50%;background:#f6ad55;'
      + 'display:inline-block;animation:agent-pulse 1.2s ease-in-out infinite;"></span>'
      + '<span style="color:#f6ad55;">&#9889; ' + names + ' running' + extra + '</span></span>';
  }} else {{
    if (_agentTickTimer) {{ clearInterval(_agentTickTimer); _agentTickTimer = null; }}
    var ts = d.last_completed_at;
    if (ts) {{
      var dt = new Date(ts * 1000);
      var dateStr = dt.toLocaleDateString([], {{month:'short', day:'numeric'}});
      var hm = dt.toLocaleTimeString([], {{hour:'2-digit', minute:'2-digit'}});
      badge.innerHTML = '<span style="color:#68d391;">&#10003; ' + dateStr + ', ' + hm + '</span>';
    }} else {{
      badge.innerHTML = '';
    }}
  }}
}}

function _pollAgentStatus() {{
  fetch('/api/agent-status')
    .then(function(r) {{ return r.json(); }})
    .then(function(d) {{
      _agentStatusData = d;
      _renderAgentBadge();
      if (d.running && !_agentTickTimer) {{
        _agentTickTimer = setInterval(_renderAgentBadge, 1000);
      }}
    }})
    .catch(function() {{}});
}}
function _startAgentStatusPolling() {{
  _pollAgentStatus();
  if (_agentStatusTimer) clearInterval(_agentStatusTimer);
  _agentStatusTimer = setInterval(_pollAgentStatus, 5000);
}}
function _stopAgentStatusPolling() {{
  if (_agentStatusTimer) {{ clearInterval(_agentStatusTimer); _agentStatusTimer = null; }}
  if (_agentTickTimer)   {{ clearInterval(_agentTickTimer);   _agentTickTimer   = null; }}
  _agentStatusData = null;
}}
function toggleNavMenu(e) {{
  e.stopPropagation();
  document.getElementById('nav-dropdown').classList.toggle('open');
}}
function closeNavMenu() {{
  document.getElementById('nav-dropdown').classList.remove('open');
}}
document.addEventListener('click', function(e) {{
  if (!e.target.closest('#dash-tab-nav')) closeNavMenu();
}});
(function() {{
  var saved = '';
  try {{ saved = localStorage.getItem('dashTab') || ''; }} catch(e) {{}}
  if (saved && document.getElementById('tab-' + saved)) {{
    showDashTab(saved);
    if (saved === 'shadow') loadShadowPanel();
    if (saved === 'learning') loadLearningPanel();
  }}
}})();

// ── Investment Thesis Modal ───────────────────────────────────────────────────
let _thesisTicker = null;
let _thesisDraftJobId = null;
let _thesisDraftJobTimer = null;
let _thesisCurrentIntake = null;

async function openThesisModal(ticker) {{
  _thesisTicker = ticker;
  const overlay = document.getElementById('thesis-modal-overlay');
  const title   = document.getElementById('thesis-modal-title');
  const sub     = document.getElementById('thesis-modal-subtitle');
  const body    = document.getElementById('thesis-modal-body');
  title.textContent = ticker + ' — Investment Thesis';
  sub.textContent   = 'Loading…';
  body.innerHTML    = '<div style="text-align:center;padding:40px;color:#aaa;">Loading…</div>';
  overlay.style.display = 'flex';
  try {{
    const r = await fetch('/api/theses/' + ticker);
    const d = await r.json();
    if (!d.ok) throw new Error(d.error);
    _renderThesisModal(d.thesis);
  }} catch(e) {{
    body.innerHTML = `<div style="color:#e74c3c;padding:20px;">Error: ${{e.message}}</div>`;
  }}
}}

function closeThesisModal(e) {{
  if (!e || e.target === document.getElementById('thesis-modal-overlay')) {{
    document.getElementById('thesis-modal-overlay').style.display = 'none';
    if (_thesisDraftJobTimer) {{ clearInterval(_thesisDraftJobTimer); _thesisDraftJobTimer = null; }}
  }}
}}

function _renderThesisModal(thesis) {{
  const sub  = document.getElementById('thesis-modal-subtitle');
  const body = document.getElementById('thesis-modal-body');
  if (!thesis) {{
    sub.textContent = 'No thesis yet — complete the form below';
    body.innerHTML  = _thesisIntakeFormHtml('', {{}});
    return;
  }}
  if (thesis.status === 'DRAFT') {{
    sub.textContent = 'Draft — review and approve to activate';
    const draft  = thesis.draft_json  || {{}};
    const intake = thesis.intake_json || {{}};
    body.innerHTML = _thesisDraftReviewHtml(draft, intake);
    return;
  }}
  if (thesis.status === 'ACTIVE') {{
    sub.textContent = `Active · v${{thesis.version}} · Approved by ${{thesis.approved_by || 'USER'}}`;
    const draft     = thesis.draft_json    || {{}};
    const intake    = thesis.intake_json   || {{}};
    const proposals = thesis.open_proposals || [];
    const dbPillars   = thesis.db_pillars   || [];
    const dbRisks     = thesis.db_risks     || [];
    const dbCatalysts = thesis.db_catalysts || [];
    _thesisCurrentIntake = intake;
    body.innerHTML = _thesisActiveHtml(draft, intake, proposals, dbPillars, dbRisks, dbCatalysts);
    return;
  }}
  // Fallback for SUPERSEDED etc.
  sub.textContent = thesis.status;
  body.innerHTML  = _thesisIntakeFormHtml('', thesis.intake_json || {{}});
}}

function _thesisIntakeFormHtml(err, prefill) {{
  const roles = [
    ['STRUCTURAL_BALLAST', 'Structural Ballast'],
    ['CASH_FLOW',          'Cash Flow Engine'],
    ['QUALITY_GROWTH',     'Quality Compounder'],
    ['ASYMMETRIC',         'Asymmetric Bet'],
    ['TACTICAL',           'Tactical Position'],
  ];
  const periods = [
    ['<1_YEAR',      '< 1 Year'],
    ['1_3_YEARS',    '1–3 Years'],
    ['3_5_YEARS',    '3–5 Years'],
    ['5_PLUS_YEARS', '5+ Years'],
    ['INDEFINITE',   'Indefinite'],
  ];
  // Support legacy plain-text values stored in older intake_json
  const ccPolicies = [
    ['ALLOW_DEFAULT',      'Allow assignment (default)'],
    ['PRESERVE_CONVICTION','Preserve if high-conviction & thesis healthy'],
    ['ONLY_IF_OVERWEIGHT', 'Only if position is overweight'],
    ['NEVER_ASSIGN',       'Never assign'],
  ];
  const _roleNorm = {{ Core:'STRUCTURAL_BALLAST', Income:'CASH_FLOW', Growth:'QUALITY_GROWTH', Speculative:'ASYMMETRIC', Tactical:'TACTICAL' }};
  const _periodNorm = {{ '< 1 year':'<1_YEAR', '1–3 years':'1_3_YEARS', '3–5 years':'3_5_YEARS', '5+ years':'5_PLUS_YEARS', Indefinite:'INDEFINITE' }};
  const selRole     = _roleNorm[prefill.role]   || prefill.role   || '';
  const selPeriod   = _periodNorm[prefill.period] || prefill.period || '';
  const selCCPolicy = prefill.cc_assignment_policy || 'ALLOW_DEFAULT';
  const roleOpts     = roles.map(([v,l])     => `<option value="${{v}}"${{selRole===v?' selected':''}}>${{l}}</option>`).join('');
  const periodOpts   = periods.map(([v,l])   => `<option value="${{v}}"${{selPeriod===v?' selected':''}}>${{l}}</option>`).join('');
  const ccPolicyOpts = ccPolicies.map(([v,l]) => `<option value="${{v}}"${{selCCPolicy===v?' selected':''}}>${{l}}</option>`).join('');
  const conds = (prefill.conditions || ['','']).join('\\n');
  return `
    ${{err ? `<div style="color:#e74c3c;margin-bottom:12px;font-size:13px;">${{err}}</div>` : ''}}
    <div style="display:grid;gap:14px;">
      <div>
        <label style="font-size:11px;font-weight:600;color:#555;text-transform:uppercase;letter-spacing:.04em;">Why do I own this?</label>
        <textarea id="ti-why" rows="3" style="width:100%;margin-top:4px;padding:8px;border:1px solid #dde;border-radius:6px;font-size:13px;resize:vertical;box-sizing:border-box;">${{prefill.why||''}}</textarea>
      </div>
      <div style="display:grid;grid-template-columns:1fr 1fr;gap:12px;">
        <div>
          <label style="font-size:11px;font-weight:600;color:#555;text-transform:uppercase;letter-spacing:.04em;">Portfolio role</label>
          <select id="ti-role" style="width:100%;margin-top:4px;padding:8px;border:1px solid #dde;border-radius:6px;font-size:13px;">${{roleOpts}}</select>
        </div>
        <div>
          <label style="font-size:11px;font-weight:600;color:#555;text-transform:uppercase;letter-spacing:.04em;">Holding period</label>
          <select id="ti-period" style="width:100%;margin-top:4px;padding:8px;border:1px solid #dde;border-radius:6px;font-size:13px;">${{periodOpts}}</select>
        </div>
      </div>
      <div style="display:grid;grid-template-columns:1fr 1fr;gap:12px;">
        <div>
          <label style="font-size:11px;font-weight:600;color:#555;text-transform:uppercase;letter-spacing:.04em;">Conviction (1–5)</label>
          <input id="ti-conviction" type="number" min="1" max="5" value="${{prefill.conviction||3}}" style="width:100%;margin-top:4px;padding:8px;border:1px solid #dde;border-radius:6px;font-size:13px;box-sizing:border-box;"/>
        </div>
        <div>
          <label style="font-size:11px;font-weight:600;color:#555;text-transform:uppercase;letter-spacing:.04em;">Max %</label>
          <input id="ti-maxpct" type="number" min="0" max="100" step="0.5" value="${{prefill.max_pct||prefill.max_weight_pct||10}}" style="width:100%;margin-top:4px;padding:8px;border:1px solid #dde;border-radius:6px;font-size:13px;box-sizing:border-box;"/>
        </div>
      </div>
      <div>
        <label style="font-size:11px;font-weight:600;color:#555;text-transform:uppercase;letter-spacing:.04em;">CC Assignment Policy</label>
        <select id="ti-cc-policy" style="width:100%;margin-top:4px;padding:8px;border:1px solid #dde;border-radius:6px;font-size:13px;">${{ccPolicyOpts}}</select>
      </div>
      <div>
        <label style="font-size:11px;font-weight:600;color:#555;text-transform:uppercase;letter-spacing:.04em;">Key thesis conditions (one per line, 3–5)</label>
        <textarea id="ti-conditions" rows="4" placeholder="Revenue growth remains strong&#10;Competitive moat is intact&#10;Management executes on capital allocation" style="width:100%;margin-top:4px;padding:8px;border:1px solid #dde;border-radius:6px;font-size:13px;resize:vertical;box-sizing:border-box;">${{conds}}</textarea>
      </div>
      <div>
        <label style="font-size:11px;font-weight:600;color:#555;text-transform:uppercase;letter-spacing:.04em;">What would make me sell?</label>
        <textarea id="ti-sell" rows="2" style="width:100%;margin-top:4px;padding:8px;border:1px solid #dde;border-radius:6px;font-size:13px;resize:vertical;box-sizing:border-box;">${{prefill.sell||''}}</textarea>
      </div>
      <div>
        <label style="font-size:11px;font-weight:600;color:#555;text-transform:uppercase;letter-spacing:.04em;">What would make me trim?</label>
        <textarea id="ti-trim" rows="2" style="width:100%;margin-top:4px;padding:8px;border:1px solid #dde;border-radius:6px;font-size:13px;resize:vertical;box-sizing:border-box;">${{prefill.trim||''}}</textarea>
      </div>
      <div>
        <label style="font-size:11px;font-weight:600;color:#555;text-transform:uppercase;letter-spacing:.04em;">Special considerations</label>
        <textarea id="ti-special" rows="2" placeholder="e.g. Prefer CC-friendly, long-term tax treatment" style="width:100%;margin-top:4px;padding:8px;border:1px solid #dde;border-radius:6px;font-size:13px;resize:vertical;box-sizing:border-box;">${{prefill.special||''}}</textarea>
      </div>
      <div style="text-align:right;margin-top:4px;">
        <button onclick="submitThesisIntake()" style="background:#1a2340;color:#fff;border:none;border-radius:6px;padding:10px 22px;font-size:13px;font-weight:600;cursor:pointer;">
          Generate AI Draft →
        </button>
      </div>
      <div id="thesis-intake-status" style="font-size:12px;color:#888;text-align:center;"></div>
    </div>`;
}}

function _fmtRule(ruleJson) {{
  try {{
    const r = JSON.parse(ruleJson || '{{}}');
    if (r.operator === 'BETWEEN') return `${{r.min}}–${{r.max}}`;
    return `${{r.operator}} ${{r.value ?? ''}}`;
  }} catch(e) {{ return ruleJson || '—'; }}
}}

function _thesisDraftReviewHtml(draft, intake) {{
  const pillars   = draft.pillars   || [];
  const rules     = draft.rules     || [];
  const keyRisks  = draft.key_risks || [];
  const catalysts = draft.catalysts || [];

  let pillarsHtml = '';
  pillars.forEach((p, i) => {{
    const metricsRows = (p.metrics || []).map(m => {{
      const unv = m.unverified ? ' <span style="color:#e67e22;font-size:9px;vertical-align:super;">⚠</span>' : '';
      return `<tr>
        <td style="padding:4px 8px;font-size:11px;font-family:monospace;color:#1a2340;">${{m.metric_key||''}}${{unv}}</td>
        <td style="padding:4px 8px;font-size:11px;color:#27ae60;">${{_fmtRule(m.healthy_rule_json)}}</td>
        <td style="padding:4px 8px;font-size:11px;color:#e67e22;">${{_fmtRule(m.warning_rule_json)}}</td>
        <td style="padding:4px 8px;font-size:11px;color:#e74c3c;">${{_fmtRule(m.violation_rule_json)}}</td>
        <td style="padding:4px 8px;font-size:11px;color:#888;">${{m.persistence_periods||1}}q</td>
      </tr>`;
    }}).join('');
    pillarsHtml += `
      <div style="background:#f8fafc;border:1px solid #e2e8f0;border-radius:8px;padding:14px;margin-bottom:12px;">
        <div style="display:flex;align-items:center;gap:10px;margin-bottom:6px;">
          <span style="background:#1a2340;color:#fff;border-radius:4px;padding:2px 8px;font-size:10px;font-weight:700;">${{p.importance||0}}%</span>
          <span style="font-size:14px;font-weight:700;color:#1a2340;flex:1;">${{p.name||''}}</span>
          <label style="font-size:11px;color:#888;display:flex;align-items:center;gap:4px;cursor:pointer;white-space:nowrap;">
            <input type="checkbox" class="pillar-critical-cb" data-idx="${{i}}" ${{p.critical?'checked':''}}/>
            Critical
          </label>
        </div>
        ${{p.description ? `<div style="font-size:12px;color:#666;margin-bottom:10px;line-height:1.4;">${{p.description}}</div>` : ''}}
        ${{metricsRows ? `<table style="width:100%;border-collapse:collapse;">
          <thead><tr>
            <th style="text-align:left;padding:4px 8px;font-size:10px;color:#888;font-weight:600;text-transform:uppercase;">Metric</th>
            <th style="text-align:left;padding:4px 8px;font-size:10px;color:#27ae60;font-weight:600;text-transform:uppercase;">Healthy</th>
            <th style="text-align:left;padding:4px 8px;font-size:10px;color:#e67e22;font-weight:600;text-transform:uppercase;">Warning</th>
            <th style="text-align:left;padding:4px 8px;font-size:10px;color:#e74c3c;font-weight:600;text-transform:uppercase;">Violation</th>
            <th style="text-align:left;padding:4px 8px;font-size:10px;color:#888;font-weight:600;text-transform:uppercase;">Persist.</th>
          </tr></thead>
          <tbody>${{metricsRows}}</tbody>
        </table>` : ''}}
      </div>`;
  }});

  let rulesHtml = '';
  if (rules.length) {{
    rulesHtml = `<div style="margin-top:12px;border:1px solid #e2e8f0;border-radius:8px;overflow:hidden;">
      <div style="background:#f4f6f9;padding:7px 14px;font-size:10px;font-weight:700;color:#555;text-transform:uppercase;letter-spacing:.04em;">Rules</div>`;
    rules.forEach(r => {{
      let cond = r.rule_json;
      try {{ cond = JSON.parse(r.rule_json).condition || r.rule_json; }} catch(e) {{}}
      rulesHtml += `<div style="padding:7px 14px;border-top:1px solid #f0f0f0;font-size:12px;color:#444;">
        <span style="background:#eef2ff;border-radius:3px;padding:1px 6px;font-size:10px;font-weight:700;color:#3456;margin-right:6px;">${{r.rule_type}}</span>${{cond}}
      </div>`;
    }});
    rulesHtml += '</div>';
  }}

  function _riskText(r) {{ return typeof r === 'string' ? r : (r.description || ''); }}
  function _riskBadge(r) {{
    const sev = typeof r === 'object' ? (r.severity||'') : '';
    const col = {{HIGH:'#e74c3c',MEDIUM:'#e67e22',LOW:'#888'}}[sev] || '';
    return sev ? `<span style="font-size:9px;font-weight:700;color:${{col}};margin-left:6px;vertical-align:middle;">${{sev}}</span>` : '';
  }}
  function _catalystText(c) {{ return typeof c === 'string' ? c : (c.description || ''); }}
  function _catalystBadge(c) {{
    const imp = typeof c === 'object' ? (c.importance||'') : '';
    const col = {{HIGH:'#27ae60',MEDIUM:'#e67e22',LOW:'#888'}}[imp] || '';
    return imp ? `<span style="font-size:9px;font-weight:700;color:${{col}};margin-left:6px;vertical-align:middle;">${{imp}}</span>` : '';
  }}

  const risksHtml = keyRisks.length ? `<div style="margin-top:12px;">
    <div style="font-size:10px;font-weight:700;color:#e74c3c;text-transform:uppercase;letter-spacing:.04em;margin-bottom:5px;">Key Risks</div>
    ${{keyRisks.map(r=>`<div style="font-size:12px;color:#555;padding:2px 0 2px 10px;border-left:2px solid #f0c0c0;">${{_riskText(r)}}${{_riskBadge(r)}}</div>`).join('')}}
  </div>` : '';

  const catalystsHtml = catalysts.length ? `<div style="margin-top:12px;">
    <div style="font-size:10px;font-weight:700;color:#27ae60;text-transform:uppercase;letter-spacing:.04em;margin-bottom:5px;">Catalysts</div>
    ${{catalysts.map(c=>`<div style="font-size:12px;color:#555;padding:2px 0 2px 10px;border-left:2px solid #b0e0c0;">${{_catalystText(c)}}${{_catalystBadge(c)}}</div>`).join('')}}
  </div>` : '';

  return `
    <div style="margin-bottom:14px;padding:10px 14px;background:#fffbf0;border:1px solid #f0e0a0;border-radius:8px;font-size:13px;color:#7a6000;">
      AI-generated draft — review each pillar, toggle Critical if a violation alone should alert, then approve.
    </div>
    ${{pillarsHtml}}${{rulesHtml}}${{risksHtml}}${{catalystsHtml}}
    <div style="display:flex;gap:10px;justify-content:flex-end;margin-top:16px;">
      <button onclick="editThesisIntake()" style="padding:9px 18px;border:1px solid #dde;border-radius:6px;background:#f4f6f9;font-size:13px;cursor:pointer;color:#555;">← Edit Rationale</button>
      <button onclick="approveThesis()" style="padding:9px 20px;border:none;border-radius:6px;background:#27ae60;color:#fff;font-size:13px;font-weight:600;cursor:pointer;">Approve Thesis ✓</button>
    </div>
    <div id="thesis-approve-status" style="font-size:12px;color:#888;text-align:center;margin-top:8px;"></div>`;
}}

function _thesisActiveHtml(draft, intake, proposals, dbPillars, dbRisks, dbCatalysts) {{
  const _statusColor = {{ STRONG:'#27ae60', HEALTHY:'#27ae60', WATCH:'#e67e22', WARNING:'#e67e22', VIOLATED:'#e74c3c', UNKNOWN:'#aaa' }};

  // Prefer DB pillar rows (evaluated health); fall back to draft.pillars (AI proposal)
  const displayPillars = (dbPillars && dbPillars.length > 0) ? dbPillars : (draft.pillars || []);
  const usingDb = dbPillars && dbPillars.length > 0;

  let pillarsHtml = displayPillars.map(p => {{
    const sc = _statusColor[p.status] || '#aaa';
    const critMark = p.critical ? ' <span style="color:#e74c3c;font-size:10px;">●</span>' : '';
    const statusBadge = usingDb ? `<span style="font-size:10px;font-weight:700;color:${{sc}};margin-left:6px;">${{p.status||'UNKNOWN'}}</span>` : '';
    const desc = p.description ? `<div style="font-size:12px;color:#777;margin-top:3px;line-height:1.4;">${{p.description}}</div>` : '';
    return `<div style="padding:10px 12px;border-left:3px solid ${{sc}};background:#f8fafc;border-radius:0 6px 6px 0;margin-bottom:8px;">
      <div style="display:flex;align-items:center;gap:8px;">
        <span style="background:#1a2340;color:#fff;border-radius:4px;padding:1px 7px;font-size:10px;font-weight:700;">${{p.importance||0}}%</span>
        <span style="font-size:13px;font-weight:600;color:#1a2340;flex:1;">${{p.name||''}}${{critMark}}</span>
        ${{statusBadge}}
      </div>
      ${{desc}}
    </div>`;
  }}).join('');

  // Fallback: old flat claims (legacy theses)
  if (!pillarsHtml) {{
    const claims = draft.claims || [];
    pillarsHtml = claims.map(c => `
      <div style="padding:10px 12px;border-left:3px solid #27ae60;background:#f6fff8;border-radius:0 6px 6px 0;margin-bottom:8px;">
        <div style="display:flex;align-items:center;gap:8px;">
          <span style="background:#27ae60;color:#fff;border-radius:4px;padding:1px 7px;font-size:10px;font-weight:700;">${{c.importance||0}}%</span>
          <span style="font-size:13px;font-weight:600;color:#1a2340;">${{c.claim||''}}</span>
        </div>
      </div>`).join('');
  }}

  let proposalHtml = '';
  if (proposals.length > 0) {{
    proposalHtml = `<div style="margin-top:18px;"><div style="font-size:11px;font-weight:700;color:#e67e22;text-transform:uppercase;letter-spacing:.05em;margin-bottom:8px;">Pending Change Proposals</div>`;
    proposals.forEach(p => {{
      let payload = {{}};
      try {{ payload = JSON.parse(p.action_payload_json||'{{}}'); }} catch(e) {{}}
      proposalHtml += `
        <div style="background:#fff8f0;border:1px solid #f0c070;border-radius:8px;padding:12px;margin-bottom:8px;">
          <div style="font-size:13px;font-weight:600;color:#1a2340;margin-bottom:4px;">${{payload.claim_summary||'Proposal'}}</div>
          <div style="font-size:12px;color:#555;margin-bottom:8px;">${{payload.reason||''}}</div>
          <div style="display:flex;gap:8px;">
            <button onclick="acceptThesisProposal(${{p.id}})" style="padding:6px 14px;border:none;border-radius:5px;background:#27ae60;color:#fff;font-size:12px;cursor:pointer;font-weight:600;">Accept</button>
            <button onclick="rejectThesisProposal(${{p.id}})" style="padding:6px 14px;border:1px solid #dde;border-radius:5px;background:#fff;color:#555;font-size:12px;cursor:pointer;">Reject</button>
          </div>
        </div>`;
    }});
    proposalHtml += '</div>';
  }}

  const whyHtml = intake.why ? `<div style="margin-bottom:14px;padding:12px;background:#f4f6f9;border-radius:8px;font-size:13px;color:#555;line-height:1.5;"><b>Why I own this:</b> ${{intake.why}}</div>` : '';

  const sevColor = {{HIGH:'#e74c3c',MEDIUM:'#e67e22',LOW:'#888'}};
  const impColor = {{HIGH:'#27ae60',MEDIUM:'#e67e22',LOW:'#888'}};
  const dbRisksHtml = (dbRisks||[]).length ? `<div style="margin-top:14px;border:1px solid #f0e0e0;border-radius:8px;overflow:hidden;">
    <div style="background:#fdf0f0;padding:6px 12px;font-size:10px;font-weight:700;color:#e74c3c;text-transform:uppercase;letter-spacing:.04em;">Key Risks</div>
    ${{(dbRisks||[]).map(r=>`<div style="padding:6px 12px;border-top:1px solid #fce;font-size:12px;color:#444;display:flex;align-items:baseline;gap:8px;">
      <span style="flex:1;">${{r.description||''}}</span>
      ${{r.severity?`<span style="font-size:9px;font-weight:700;color:${{sevColor[r.severity]||'#888'}};white-space:nowrap;">${{r.severity}}</span>`:''}}</div>`).join('')}}
  </div>` : '';

  const dbCatalystsHtml = (dbCatalysts||[]).length ? `<div style="margin-top:10px;border:1px solid #d0eed0;border-radius:8px;overflow:hidden;">
    <div style="background:#f0fdf4;padding:6px 12px;font-size:10px;font-weight:700;color:#27ae60;text-transform:uppercase;letter-spacing:.04em;">Catalysts</div>
    ${{(dbCatalysts||[]).map(c=>`<div style="padding:6px 12px;border-top:1px solid #cec;font-size:12px;color:#444;display:flex;align-items:baseline;gap:8px;">
      <span style="flex:1;">${{c.description||''}}</span>
      ${{c.importance?`<span style="font-size:9px;font-weight:700;color:${{impColor[c.importance]||'#888'}};white-space:nowrap;">${{c.importance}}</span>`:''}}</div>`).join('')}}
  </div>` : '';

  const reviseBtn = `<div style="margin-top:18px;text-align:right;"><button onclick="reviseThesis()" style="background:#fff;color:#1a2340;border:1px solid #bbc;border-radius:6px;padding:8px 18px;font-size:12px;font-weight:600;cursor:pointer;">Revise Thesis</button></div>`;
  return `${{whyHtml}}${{pillarsHtml}}${{dbRisksHtml}}${{dbCatalystsHtml}}${{proposalHtml}}${{reviseBtn}}`;
}}

function reviseThesis() {{
  const body = document.getElementById('thesis-modal-body');
  const sub  = document.getElementById('thesis-modal-subtitle');
  sub.textContent = 'Revising — update your thesis and regenerate';
  body.innerHTML  = _thesisIntakeFormHtml('', _thesisCurrentIntake || {{}});
}}

async function submitThesisIntake() {{
  const statusEl = document.getElementById('thesis-intake-status');
  const intake = {{
    why:                  document.getElementById('ti-why').value.trim(),
    role:                 document.getElementById('ti-role').value,
    period:               document.getElementById('ti-period').value,
    conditions:           document.getElementById('ti-conditions').value.split('\\n').map(s=>s.trim()).filter(Boolean),
    sell:                 document.getElementById('ti-sell').value.trim(),
    trim:                 document.getElementById('ti-trim').value.trim(),
    conviction:           parseInt(document.getElementById('ti-conviction').value)||3,
    max_pct:              parseFloat(document.getElementById('ti-maxpct').value)||10,
    special:              document.getElementById('ti-special').value.trim(),
    cc_assignment_policy: document.getElementById('ti-cc-policy').value,
  }};
  if (!intake.why) {{ statusEl.textContent = 'Please describe why you own this.'; return; }}
  statusEl.innerHTML = '⏳ Generating AI draft — this takes 30–60 seconds…';
  try {{
    const r = await fetch('/api/theses/' + _thesisTicker + '/draft', {{
      method: 'POST',
      headers: {{'Content-Type': 'application/json'}},
      body: JSON.stringify({{intake}}),
    }});
    const d = await r.json();
    if (!d.ok) throw new Error(d.error);
    _thesisDraftJobId = d.job_id;
    _pollThesisJob();
  }} catch(e) {{
    statusEl.textContent = 'Error: ' + e.message;
  }}
}}

function _pollThesisJob() {{
  const statusEl = document.getElementById('thesis-intake-status');
  if (!statusEl) return;
  _thesisDraftJobTimer = setInterval(async () => {{
    try {{
      const r = await fetch('/api/theses/' + _thesisTicker + '/job?id=' + _thesisDraftJobId);
      const d = await r.json();
      if (d.status === 'done') {{
        clearInterval(_thesisDraftJobTimer);
        _thesisDraftJobTimer = null;
        if (!d.ok) {{
          statusEl.textContent = 'AI draft failed: ' + (d.error||'unknown error');
          return;
        }}
        // Reload thesis from DB (now has DRAFT status)
        const r2 = await fetch('/api/theses/' + _thesisTicker);
        const d2 = await r2.json();
        _renderThesisModal(d2.thesis);
        document.getElementById('thesis-modal-subtitle').textContent = 'Draft generated — review and approve';
      }}
    }} catch(e) {{
      clearInterval(_thesisDraftJobTimer);
      statusEl.textContent = 'Poll error: ' + e.message;
    }}
  }}, 3000);
}}

async function approveThesis() {{
  const statusEl = document.getElementById('thesis-approve-status');
  statusEl.textContent = 'Approving…';
  const lastDraftR = await fetch('/api/theses/' + _thesisTicker);
  const lastDraftD = await lastDraftR.json();
  const draft = (lastDraftD.thesis && lastDraftD.thesis.draft_json) || {{}};

  // Collect critical checkbox states from the review UI
  const critChecks = document.querySelectorAll('.pillar-critical-cb');
  const pillars = draft.pillars || [];
  critChecks.forEach((cb, i) => {{ if (pillars[i]) pillars[i].critical = cb.checked; }});
  draft.pillars = pillars;

  // Legacy: collect inline claim edits for old-schema theses
  const claimInputs = document.querySelectorAll('.thesis-claim-text');
  const claims = draft.claims || [];
  claimInputs.forEach((inp, i) => {{ if (claims[i]) claims[i].claim = inp.value; }});
  draft.claims = claims;

  try {{
    const r = await fetch('/api/theses/' + _thesisTicker + '/approve', {{
      method: 'POST',
      headers: {{'Content-Type': 'application/json'}},
      body: JSON.stringify({{draft}}),
    }});
    const d = await r.json();
    if (!d.ok) throw new Error(d.error);
    statusEl.innerHTML = '<span style="color:#27ae60;">✓ Thesis approved and active.</span>';
    setTimeout(() => openThesisModal(_thesisTicker), 1000);
  }} catch(e) {{
    statusEl.textContent = 'Error: ' + e.message;
  }}
}}

function editThesisIntake() {{
  fetch('/api/theses/' + _thesisTicker).then(r=>r.json()).then(d => {{
    const intake = (d.thesis && d.thesis.intake_json) || {{}};
    document.getElementById('thesis-modal-body').innerHTML = _thesisIntakeFormHtml('', intake);
    document.getElementById('thesis-modal-subtitle').textContent = 'Edit your rationale and regenerate';
  }});
}}

async function acceptThesisProposal(recId) {{
  try {{
    const r = await fetch('/api/theses/' + _thesisTicker + '/accept-proposal', {{
      method: 'POST',
      headers: {{'Content-Type': 'application/json'}},
      body: JSON.stringify({{recommendation_id: recId}}),
    }});
    const d = await r.json();
    if (!d.ok) throw new Error(d.error||'failed');
    openThesisModal(_thesisTicker);
  }} catch(e) {{
    alert('Error accepting proposal: ' + e.message);
  }}
}}

async function rejectThesisProposal(recId) {{
  try {{
    await fetch('/api/recommendations/' + recId + '/reject', {{method: 'POST'}});
  }} catch(e) {{}}
  openThesisModal(_thesisTicker);
}}
</script>

<!-- Portfolio Chat FAB -->
<button id="pc-fab" onclick="openPortfolioChat()" title="Ask AI about your portfolio">💬</button>

<!-- Portfolio Chat Drawer -->
<div id="pc-drawer">
  <div id="pc-header">
    <div>
      <div id="pc-header-label">AI Portfolio Advisor</div>
      <div id="pc-header-title">Ask about your portfolio</div>
    </div>
    <div style="display:flex;align-items:center;gap:.4rem;">
      <button onclick="pcClear()" id="pc-clear-btn"
        style="background:none;border:1px solid #4a5568;border-radius:5px;padding:.15rem .5rem;font-size:11px;color:#718096;cursor:pointer;display:none;">Clear</button>
      <button id="pc-close" onclick="closePortfolioChat()">×</button>
    </div>
  </div>
  <div class="advisor-mode-controls" role="group" aria-label="Advisor mode">
    <button type="button" data-advisor-mode="explore" aria-pressed="true" onclick="setAdvisorMode('explore')">Explore</button>
    <button type="button" data-advisor-mode="decision" aria-pressed="false" onclick="setAdvisorMode('decision')">Decision</button>
  </div>
  <label id="ad-account-label" style="display:none;padding:6px 14px;font-size:11px;">Risk-preview account (optional)
    <select id="ad-risk-account"><option value="">Unspecified · review required</option></select>
  </label>
  <div id="ad-mode-description">Explore: conversational analysis. Not a governed decision or execution approval.</div>
  <div id="pc-body">
    <div id="pc-empty">Ask anything about your portfolio — macro risks, rebalancing, tax strategy, position analysis.</div>
    <div id="pc-messages"></div>
    <div id="pc-error" style="display:none;"></div>
  </div>
  <div id="pc-input-area">
    <div id="pc-chips">
      <button class="pc-chip" onclick="pcChip(this)">What's my tariff exposure?</button>
      <button class="pc-chip" onclick="pcChip(this)">Which layer hurts most if rates rise?</button>
      <button class="pc-chip" onclick="pcChip(this)">Tax-loss harvesting opportunities?</button>
      <button class="pc-chip" onclick="pcChip(this)">Is the current drift defensible?</button>
    </div>
    <div id="pc-input-row">
      <textarea id="pc-input" rows="2" placeholder="Ask about your portfolio… (Enter to send)"></textarea>
      <button id="pc-send" onclick="pcSend()">↑</button>
    </div>
  </div>
</div>

<script>
(function() {{
  // ── Macro Bar ─────────────────────────────────────────────────────────────
  function fmtSign(v, dec=2) {{
    if (v == null) return 'N/A';
    return (v >= 0 ? '+' : '') + v.toFixed(dec) + '%';
  }}
  function chipColor(val, thresholds, invert=false) {{
    if (val == null) return '';
    const [lo, hi] = thresholds;
    if (invert) {{ return val <= lo ? 'mc-red' : val <= hi ? 'mc-yellow' : 'mc-green'; }}
    return val >= hi ? 'mc-red' : val >= lo ? 'mc-yellow' : 'mc-green';
  }}
  function macroChip(label, val, cls='') {{
    return `<div class="macro-chip"><span class="mc-label">${{label}}</span><span class="mc-val ${{cls}}">${{val}}</span></div>`;
  }}

  function loadMacroBar() {{
    fetch('/api/macro').then(r => r.json()).then(data => {{
      if (!data.ok) return;
      const m = data.macro;
      const bar = document.getElementById('macro-bar');
      if (!bar) return;
      const vixColor = m.vix == null ? '' : m.vix >= 25 ? 'mc-red' : m.vix >= 18 ? 'mc-yellow' : 'mc-green';
      const spreadColor = m.spread_bps == null ? '' : m.spread_bps < -50 ? 'mc-red' : m.spread_bps < 0 ? 'mc-yellow' : 'mc-green';
      const cpiColor = m.cpi_yoy == null ? '' : m.cpi_yoy >= 4 ? 'mc-red' : m.cpi_yoy >= 2.5 ? 'mc-yellow' : 'mc-green';
      const gldColor = m.gld_chg == null ? '' : Math.abs(m.gld_chg) < 0.3 ? '' : m.gld_chg > 0 ? 'mc-yellow' : '';
      const dxColor  = m.uup_chg == null ? '' : Math.abs(m.uup_chg) < 0.3 ? '' : m.uup_chg > 0 ? 'mc-yellow' : 'mc-green';
      let chips = '';
      chips += macroChip('VIX', m.vix != null ? m.vix.toFixed(1) : 'N/A', vixColor);
      if (m.yield_10y != null) chips += macroChip('10Y', m.yield_10y.toFixed(2)+'%');
      if (m.spread_bps != null) chips += macroChip('Spread', m.spread_bps.toFixed(0)+'bps', spreadColor);
      if (m.fed_funds  != null) chips += macroChip('Fed', m.fed_funds.toFixed(2)+'%');
      if (m.cpi_yoy    != null) chips += macroChip('CPI', m.cpi_yoy.toFixed(1)+'% YoY', cpiColor);
      chips += macroChip('GLD', fmtSign(m.gld_chg), gldColor);
      chips += macroChip('DXY', fmtSign(m.uup_chg), dxColor);
      if (m.unemployment != null) chips += macroChip('Unemp', m.unemployment.toFixed(1)+'%');
      if (m.vix_interp)    chips += `<span style="font-size:11px;color:#718096;margin-left:4px;">· ${{m.vix_interp}}</span>`;
      if (m.curve_interp)  chips += `<span style="font-size:11px;color:#718096;margin-left:4px;">· ${{m.curve_interp}}</span>`;
      bar.innerHTML = chips;
    }}).catch(() => {{
      const bar = document.getElementById('macro-bar');
      if (bar) bar.innerHTML = '<span class="macro-bar-loading">Macro data unavailable</span>';
    }});
  }}

  // ── AI Insight Panel ──────────────────────────────────────────────────────
  window.toggleAiInsight = function() {{
    const card = document.getElementById('ai-insight-card');
    card.classList.toggle('collapsed');
    localStorage.setItem('aiInsightCollapsed', card.classList.contains('collapsed') ? '1' : '0');
  }};

  // Default collapsed; restore open only if user previously opened it
  (function() {{
    if (localStorage.getItem('aiInsightCollapsed') !== '0') {{
      document.getElementById('ai-insight-card').classList.add('collapsed');
    }}
  }})();

  function _esc(s) {{
    return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');
  }}

  let _briefId = null;  // track current brief_id for response submissions

  function _renderAiInsight(ins) {{
    // New schema (0621): headline/what_changed/needs_attention/opportunities/watch/key_question/portfolio_state
    if (!ins.headline && !ins.needs_attention && ins.macro_summary) {{
      return _renderAiInsightLegacy(ins);
    }}

    let html = '';
    const state = ins.portfolio_state || 'STABLE';
    const stateClass = state === 'URGENT' ? 'ai-state-urgent' : state === 'ATTENTION' ? 'ai-state-attention' : 'ai-state-stable';

    if (ins.headline) {{
      html += `<div class="ai-headline ${{stateClass}}">${{_esc(ins.headline)}}</div>`;
    }}

    // What Changed — grouped by ticker (multiple items for same ticker → single card)
    if (ins.what_changed && ins.what_changed.length) {{
      const _tcRe = /^([A-Z][A-Z0-9.\\-]{{1,9}})\\s/;
      const byTicker = new Map();
      ins.what_changed.forEach((c, i) => {{
        const m = c.match(_tcRe);
        const key = m ? m[1] : `__${{i}}`;
        if (!byTicker.has(key)) byTicker.set(key, []);
        byTicker.get(key).push({{ ticker: m ? m[1] : null, text: c }});
      }});
      const cards = Array.from(byTicker.entries()).map(([, items]) => {{
        const ticker = items[0].ticker;
        const tickerLabel = ticker
          ? `<div style="font-weight:700;color:#9ae6b4;font-size:11px;letter-spacing:.05em;margin-bottom:4px;">${{_esc(ticker)}}</div>`
          : '';
        const lines = items.map((item, idx) => {{
          const text = ticker ? item.text.replace(new RegExp('^' + ticker + '\\s+'), '') : item.text;
          const sep = idx > 0 ? 'padding-top:3px;margin-top:3px;border-top:1px solid rgba(72,187,120,.15);' : '';
          return `<div style="font-size:12px;color:#9ae6b4;line-height:1.5;${{sep}}">• ${{_esc(text)}}</div>`;
        }}).join('');
        return `<div class="ai-changed" style="padding:6px 8px;">${{tickerLabel}}${{lines}}</div>`;
      }}).join('');
      html += `<div class="ai-section"><div class="ai-section-label">What Changed</div>${{cards}}</div>`;
    }}

    // Needs Attention — grouped by ticker (same pattern as Watch)
    if (ins.needs_attention && ins.needs_attention.length) {{
      const byTicker = new Map();
      ins.needs_attention.forEach((a, i) => {{
        const key = a.ticker || `__noticker_${{i}}`;
        if (!byTicker.has(key)) byTicker.set(key, []);
        byTicker.get(key).push(a);
      }});
      const cards = Array.from(byTicker.entries()).map(([key, items]) => {{
        const ticker = items[0].ticker;
        const tickerLabel = ticker ? `<span class="ai-item-ticker">${{_esc(ticker)}}</span>` : '';
        const signals = items.map((a, si) => {{
          const newBadge = a.is_new ? '<span class="ai-new-badge">NEW</span>' : '';
          const dismissed = a.previously_dismissed ? '<span class="ai-dismissed-badge">previously dismissed</span>' : '';
          const meta = a.source ? `<div class="ai-item-meta">${{_esc(a.source)}}${{a.link_tab ? ` · <a href="#" onclick="switchTab('${{a.link_tab}}');return false;" style="color:#718096;">${{_esc(a.link_tab)}}</a>` : ''}}</div>` : '';
          const itemKey = a.key || `attention_${{key}}_${{si}}`;
          const btns = `<div class="ai-respond-btns">
            <button class="ai-respond-btn act" onclick="_briefRespond('${{_esc(itemKey)}}','ACT')">REVIEW</button>
            <button class="ai-respond-btn dismiss" onclick="_briefRespond('${{_esc(itemKey)}}','DISMISS')">DISMISS</button>
            <button class="ai-respond-btn defer" onclick="_briefRespond('${{_esc(itemKey)}}','DEFER')">DEFER</button>
          </div>`;
          return `<div class="ai-attention-signal">${{newBadge}}${{dismissed}}${{_esc(a.summary || '')}}${{meta}}${{btns}}</div>`;
        }}).join('');
        return `<div class="ai-attention-item">${{tickerLabel}}${{signals}}</div>`;
      }}).join('');
      html += `<div class="ai-section"><div class="ai-section-label">⚠ Needs Attention (${{byTicker.size}} stock${{byTicker.size === 1 ? '' : 's'}} · ${{ins.needs_attention.length}} item${{ins.needs_attention.length === 1 ? '' : 's'}})</div>${{cards}}</div>`;
    }}

    // Opportunities
    if (ins.opportunities && ins.opportunities.length) {{
      const items = ins.opportunities.map((o, i) => {{
        const ticker = o.ticker ? `<span class="ai-item-ticker">${{_esc(o.ticker)}}</span>` : '';
        const newBadge = o.is_new ? '<span class="ai-new-badge">NEW</span>' : '';
        const meta = o.source ? `<div class="ai-item-meta">${{_esc(o.source)}}</div>` : '';
        const itemKey = o.key || `opp_${{i}}`;
        const btns = `<div class="ai-respond-btns">
          <button class="ai-respond-btn act" onclick="_briefRespond('${{_esc(itemKey)}}','ACT')">REVIEW</button>
          <button class="ai-respond-btn dismiss" onclick="_briefRespond('${{_esc(itemKey)}}','DISMISS')">DISMISS</button>
          <button class="ai-respond-btn defer" onclick="_briefRespond('${{_esc(itemKey)}}','DEFER')">DEFER</button>
        </div>`;
        return `<div class="ai-opp-item">${{newBadge}}${{ticker}}${{_esc(o.summary || '')}}${{meta}}${{btns}}</div>`;
      }}).join('');
      html += `<div class="ai-section"><div class="ai-section-label">↑ Opportunities (${{ins.opportunities.length}})</div>${{items}}</div>`;
    }}

    // Watch / No Action — one card per ticker, color-coded by direction
    if (ins.watch && ins.watch.length) {{
      function _wDir(w) {{
        const s = w.summary || '';
        if (w.signal_type === 'thesis_health') return 'neg';
        if (w.signal_type === 'recommendation') {{
          const action = s.split(':')[0].trim().toUpperCase();
          const positiveActions = ['SELL_CC','BUY','OPPORTUNITY'];
          const negativeActions = ['EXIT','TRIM','SELL'];
          if (positiveActions.includes(action)) return 'pos';
          if (negativeActions.includes(action)) return 'neg';
          return 'neu'; // HOLD_CALL, HOLD, ROLL_OUT, ROLL_UP_AND_OUT, BUY_TO_CLOSE, etc.
        }}
        if (s.includes('(POSITIVE)')) return 'pos';
        if (s.includes('(NEGATIVE)')) return 'neg';
        return 'neu';
      }}
      function _wSignalHtml(w) {{
        const dir = _wDir(w);
        const textColor = dir === 'pos' ? '#68d391' : dir === 'neg' ? '#fc8181' : '#a0aec0';
        // Highlight the direction tag in bold, escape the rest
        let escaped = _esc(w.summary || '');
        if (dir === 'pos') escaped = escaped.replace('(POSITIVE)', '<strong>(POSITIVE)</strong>');
        if (dir === 'neg') escaped = escaped.replace('(NEGATIVE)', '<strong>(NEGATIVE)</strong>');
        return `<div class="ai-watch-signal" style="color:${{textColor}}">${{escaped}}</div>`;
      }}
      const byTicker = new Map();
      ins.watch.forEach(w => {{
        const key = w.ticker || '—';
        if (!byTicker.has(key)) byTicker.set(key, []);
        byTicker.get(key).push(w);
      }});
      const sortedEntries = Array.from(byTicker.entries()).sort(([, a], [, b]) => {{
        function cardRank(items) {{
          const dirs = items.map(_wDir);
          const hasNeg = dirs.includes('neg'), hasPos = dirs.includes('pos');
          return hasPos && !hasNeg ? 0 : hasNeg ? 2 : 1;
        }}
        return cardRank(a) - cardRank(b);
      }});
      const cards = sortedEntries.map(([ticker, items]) => {{
        const dirs = items.map(_wDir);
        const hasNeg = dirs.includes('neg'), hasPos = dirs.includes('pos');
        const borderColor = hasNeg && hasPos ? '#f6ad55' : hasNeg ? '#e05252' : hasPos ? '#48bb78' : '#4a5568';
        const tickerColor = hasNeg && hasPos ? '#f6ad55' : hasNeg ? '#fc8181' : hasPos ? '#68d391' : '#e2e8f0';
        const tickerLabel = ticker !== '—' ? `<span class="ai-item-ticker" style="color:${{tickerColor}}">${{_esc(ticker)}}</span>` : '';
        const signals = items.map(_wSignalHtml).join('');
        return `<div class="ai-watch-item" style="border-left-color:${{borderColor}}">${{tickerLabel}}${{signals}}</div>`;
      }}).join('');
      html += `<div class="ai-section"><div class="ai-section-label">· Watch / No Action (${{byTicker.size}} stock${{byTicker.size === 1 ? '' : 's'}} · ${{ins.watch.length}} signal${{ins.watch.length === 1 ? '' : 's'}})</div>${{cards}}</div>`;
    }}

    // Stable state compact message
    if (!ins.needs_attention?.length && !ins.opportunities?.length) {{
      html += `<div style="color:#48bb78;font-size:13px;padding:8px 0;">Portfolio stable. No decisions required.</div>`;
    }}

    // Key Question
    if (ins.key_question) {{
      html += `<div class="ai-section"><div class="ai-section-label">Key Question</div><div class="ai-key-question">${{_esc(ins.key_question)}}</div></div>`;
    }}

    // Evidence Footer
    if (ins._freshness || ins._evidence || ins.policy_overrides) {{
      const f = ins._freshness || {{}};
      const overall = f.overall || 'UNKNOWN';
      const dotClass = overall === 'CURRENT' ? 'current' : overall === 'DEGRADED' ? 'degraded' : 'stale';
      const parts = [];
      if (ins._evidence) {{
        const ev = ins._evidence;
        if (ev.agent_count != null) parts.push(`${{ev.agent_count}} agents`);
        if (ev.rec_count != null) parts.push(`${{ev.rec_count}} recs`);
        if (ev.news_count != null) parts.push(`${{ev.news_count}} news signals`);
        if (ev.pipeline_time) parts.push(`pipeline: ${{_esc(ev.pipeline_time)}}`);
      }}
      parts.push(`<span class="ai-freshness-dot ${{dotClass}}"></span>data: ${{_esc(overall)}}`);
      if (ins.policy_overrides && ins.policy_overrides.length > 0) {{
        parts.push(`<span style="color:#f6ad55;font-weight:600">policy override</span>`);
      }}
      html += `<div class="ai-evidence-footer">${{parts.join(' · ')}}</div>`;
    }}

    // Glossary (shown whenever any watch/attention items exist, to define jargon)
    const hasGuardianItems = (ins.watch || []).concat(ins.needs_attention || [])
      .some(it => it.signal_type === 'guardian_finding');
    if (hasGuardianItems) {{
      html += `<div style="font-size:10px;color:#4a5568;margin-top:8px;padding-top:8px;border-top:1px solid rgba(255,255,255,.06);">
        <span style="color:#718096;font-weight:700;text-transform:uppercase;letter-spacing:.05em;">Glossary · </span>
        <span title="Z-score: how many of the stock's normal daily standard deviations today's price move represents. Computed as |daily move %| ÷ (20-day historical vol ÷ √252). Flagged when Z ≥ 2.0 (a 2σ+ event)."><span style="color:#a0aec0;font-weight:600;">Z</span> = daily move ÷ normal daily vol (HV20/√252); flagged when Z ≥ 2.0 · </span>
        <span title="NAV impact in percentage points: position weight × daily change %."><span style="color:#a0aec0;font-weight:600;">NAV impact</span> = weight × daily Δ%</span>
      </div>`;
    }}

    return html || '<span class="ai-loading">Brief returned no content.</span>';
  }}

  function _renderAiInsightLegacy(ins) {{
    let html = '';
    if (ins.macro_summary) {{
      html += `<div class="ai-section"><div class="ai-section-label">Macro Regime</div><div class="ai-section-body">${{_esc(ins.macro_summary)}}</div></div>`;
    }}
    if (ins.risk_flags && ins.risk_flags.length) {{
      const flags = ins.risk_flags.map(f => `<div class="ai-attention-item">⚠ ${{_esc(f)}}</div>`).join('');
      html += `<div class="ai-section"><div class="ai-section-label">Risk Flags</div>${{flags}}</div>`;
    }}
    if (ins.tax_timing_note && ins.tax_timing_note.toLowerCase() !== 'no immediate tax flags') {{
      html += `<div class="ai-section"><div class="ai-section-label">Tax / Timing</div><div class="ai-section-body">${{_esc(ins.tax_timing_note)}}</div></div>`;
    }}
    if (ins.key_question) {{
      html += `<div class="ai-section"><div class="ai-section-label">Key Question</div><div class="ai-key-question">${{_esc(ins.key_question)}}</div></div>`;
    }}
    return html || '<span class="ai-loading">Analysis returned no content.</span>';
  }}

  function _fmtTimestamp(ts, ts_et) {{
    if (!ts && !ts_et) return '';
    // Prefer the pre-computed Eastern string from the API (_et field)
    if (ts_et) return 'generated ' + ts_et;
    try {{
      const d = new Date(ts.replace(' ', 'T'));
      return 'generated ' + d.toLocaleTimeString([], {{hour:'numeric', minute:'2-digit'}});
    }} catch(e) {{ return ''; }}
  }}

  let _aiPollTimer = null;
  let _aiPollStart = null;
  const _aiSpinner = '<span class="ai-spinner"></span>';

  function _aiElapsed() {{
    return _aiPollStart ? Math.round((Date.now() - _aiPollStart) / 1000) : 0;
  }}

  function _briefRespond(itemKey, action) {{
    if (!_briefId) return;
    fetch('/api/brief/respond', {{
      method: 'POST',
      headers: {{'Content-Type': 'application/json'}},
      body: JSON.stringify({{brief_id: _briefId, item_key: itemKey, action: action}}),
    }}).catch(() => {{}});
  }}

  function _pollAiInsight(attempts) {{
    fetch('/api/ai/daily').then(r => r.json()).then(data => {{
      const body = document.getElementById('ai-insight-body');
      if (!body) return;
      if (data.status === 'generating') {{
        const elapsed = _aiElapsed();
        const msg = elapsed > 160
          ? `Still generating… ${{elapsed}}s elapsed (35B MoE model takes 1-2 min)`
          : `Generating… ${{elapsed}}s elapsed`;
        body.innerHTML = `<div class="ai-loading-wrap">${{_aiSpinner}}<span>${{msg}}</span></div>`;
        _aiPollTimer = setTimeout(() => _pollAiInsight(attempts - 1), 8000);
        return;
      }}
      if (!data.ok || !data.insight) {{ body.innerHTML = `<span class="ai-loading">Error: ${{data.error || 'no data'}}</span>`; return; }}
      const ins = data.insight;
      if (ins.error) {{ body.innerHTML = `<span class="ai-loading">AI unavailable: ${{ins.error}}</span>`; return; }}
      _briefId = data.brief_id || null;
      body.innerHTML = _renderAiInsight(ins);
      const ts = document.getElementById('ai-insight-timestamp');
      if (ts) ts.textContent = _fmtTimestamp(data.generated_at, data.generated_at_et);
    }}).catch(e => {{
      const body = document.getElementById('ai-insight-body');
      if (body) body.innerHTML = `<span class="ai-loading">Could not reach AI: ${{e.message}}</span>`;
    }});
  }}

  window.loadAiInsight = function(force=false) {{
    const body = document.getElementById('ai-insight-body');
    if (!body) return;
    if (_aiPollTimer) {{ clearTimeout(_aiPollTimer); _aiPollTimer = null; }}

    if (force) {{
      body.innerHTML = `<div class="ai-loading-wrap">${{_aiSpinner}}<span>Queuing fresh analysis…</span></div>`;
      fetch('/api/ai/daily?force=1').then(r => r.json()).then(data => {{
        if (data.status === 'generating') {{
          _aiPollStart = Date.now();
          body.innerHTML = `<div class="ai-loading-wrap">${{_aiSpinner}}<span>Generating… 0s elapsed</span></div>`;
          _aiPollTimer = setTimeout(() => _pollAiInsight(45), 8000);
        }}
      }}).catch(e => {{
        body.innerHTML = `<span class="ai-loading">Request failed: ${{e.message}}</span>`;
      }});
      return;
    }}

    body.innerHTML = `<div class="ai-loading-wrap">${{_aiSpinner}}<span>Loading…</span></div>`;
    fetch('/api/ai/daily').then(r => r.json()).then(data => {{
      const body = document.getElementById('ai-insight-body');
      if (!body) return;
      if (data.status === 'generating') {{
        _aiPollStart = Date.now();
        body.innerHTML = `<div class="ai-loading-wrap">${{_aiSpinner}}<span>Generating… 0s elapsed</span></div>`;
        _aiPollTimer = setTimeout(() => _pollAiInsight(45), 8000);
        return;
      }}
      if (!data.ok || !data.insight) {{ body.innerHTML = `<span class="ai-loading">Error: ${{data.error || 'no data'}}</span>`; return; }}
      const ins = data.insight;
      if (ins.error) {{ body.innerHTML = `<span class="ai-loading">AI unavailable: ${{ins.error}}</span>`; return; }}
      _briefId = data.brief_id || null;
      body.innerHTML = _renderAiInsight(ins);
      const ts = document.getElementById('ai-insight-timestamp');
      if (ts) ts.textContent = _fmtTimestamp(data.generated_at, data.generated_at_et);
    }}).catch(e => {{
      body.innerHTML = `<span class="ai-loading">Could not reach AI: ${{e.message}}</span>`;
    }});
  }}

  // ── Portfolio Chat ────────────────────────────────────────────────────────
  let pcMessages = [];
  let pcStreaming = false;

  window.openPortfolioChat = function() {{
    document.getElementById('pc-drawer').style.display = 'flex';
    document.getElementById('pc-fab').style.display = 'none';
    document.getElementById('pc-input').focus();
  }};
  window.closePortfolioChat = function() {{
    document.getElementById('pc-drawer').style.display = 'none';
    document.getElementById('pc-fab').style.display = 'flex';
  }};
  window.pcClear = function() {{
    pcMessages = [];
    document.getElementById('pc-messages').innerHTML = '';
    document.getElementById('pc-empty').style.display = 'flex';
    document.getElementById('pc-clear-btn').style.display = 'none';
    document.getElementById('pc-error').style.display = 'none';
  }};
  window.pcChip = function(btn) {{
    if (pcStreaming) return;
    document.getElementById('pc-input').value = btn.textContent.trim();
    pcSend();
  }};

  function pcScrollBottom() {{
    const body = document.getElementById('pc-body');
    if (body) body.scrollTop = body.scrollHeight;
  }}
  function pcMarkdown(text) {{
    // Simple markdown → HTML: headers, bold, bullets, line breaks
    let html = text
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/\\*\\*(.+?)\\*\\*/g, '<strong>$1</strong>')
      .replace(/^#{{1,3}} (.+)$/gm, '<div style="font-weight:700;margin:.6rem 0 .2rem;font-size:13px;color:#1a2340">$1</div>')
      .replace(/^[-•] (.+)$/gm, '<li style="margin-bottom:.25rem">$1</li>')
      .replace(/(<li[\\s\\S]+?<\\/li>)/g, '<ul style="margin:.3rem 0 .3rem 1.1rem;padding:0">$1</ul>')
      .replace(/\\n\\n+/g, '</p><p style="margin:.5rem 0">')
      .replace(/\\n/g, '<br>');
    return '<p style="margin:.25rem 0">' + html + '</p>';
  }}
  function pcAddMsg(role, text) {{
    const msgs = document.getElementById('pc-messages');
    const div = document.createElement('div');
    div.className = 'pc-msg ' + (role === 'user' ? 'pc-msg-user' : 'pc-msg-ai');
    if (role === 'user') {{
      div.textContent = text;
    }} else {{
      div.innerHTML = text;
      div.dataset.streaming = '1';
    }}
    msgs.appendChild(div);
    document.getElementById('pc-empty').style.display = 'none';
    document.getElementById('pc-clear-btn').style.display = '';
    pcScrollBottom();
    return div;
  }}

  window.pcSend = function() {{
    if (pcStreaming) return;
    const inp = document.getElementById('pc-input');
    const text = inp.value.trim();
    if (!text) return;
    inp.value = '';
    if (window.advisorMode !== 'decision') pcMessages.push({{ role: 'user', content: text }});
    pcAddMsg('user', text);
    const aiDiv = pcAddMsg('assistant', '<span class="pc-thinking">Thinking…</span>');
    document.getElementById('pc-error').style.display = 'none';
    pcStreaming = true;
    document.getElementById('pc-send').disabled = true;
    document.querySelectorAll('.pc-chip').forEach(b => b.disabled = true);

    if (window.advisorMode === 'decision') {{
      sendAdvisorDecision(text, aiDiv).then(() => {{
        pcStreaming = false;
        document.getElementById('pc-send').disabled = false;
        document.querySelectorAll('.pc-chip').forEach(b => b.disabled = false);
        pcScrollBottom();
      }}).catch(e => {{
        aiDiv.textContent = 'REVIEW_REQUIRED · Decision unavailable: ' + e.message;
        pcStreaming = false;
        document.getElementById('pc-send').disabled = false;
        document.querySelectorAll('.pc-chip').forEach(b => b.disabled = false);
      }});
      return;
    }}

    fetch('/api/ai/chat', {{
      method: 'POST',
      headers: {{ 'Content-Type': 'application/json' }},
      body: JSON.stringify({{ messages: pcMessages }}),
    }}).then(resp => {{
      if (resp.status === 429) {{ pcShowError('AI advisor is busy — try again in a moment.'); finishPc(aiDiv, '', ''); return; }}
      const reader = resp.body.getReader();
      const dec = new TextDecoder();
      let buf = '', fullText = '', answering = false;
      function pump() {{
        return reader.read().then(({{ done, value }}) => {{
          if (done) {{ finishPc(aiDiv, fullText, fullText); return; }}
          buf += dec.decode(value, {{ stream: true }});
          const parts = buf.split('\\n\\n');
          buf = parts.pop();
          for (const part of parts) {{
            if (!part.startsWith('data: ')) continue;
            try {{
              const evt = JSON.parse(part.slice(6));
              if (evt.status === 'thinking' && !answering) {{
                aiDiv.innerHTML = '<span class="pc-thinking">Thinking…</span>';
              }} else if (evt.status === 'answer') {{
                answering = true;
                aiDiv.innerHTML = '';
              }} else if (evt.token) {{
                if (!answering) {{ answering = true; aiDiv.innerHTML = ''; }}
                fullText += evt.token;
                aiDiv.innerHTML = pcMarkdown(fullText);
                pcScrollBottom();
              }} else if (evt.status === 'done') {{
                finishPc(aiDiv, fullText, fullText);
                return;
              }} else if (evt.error) {{
                pcShowError(evt.error);
                finishPc(aiDiv, fullText, fullText);
                return;
              }}
            }} catch(e) {{}}
          }}
          return pump();
        }});
      }}
      pump().catch(e => {{ pcShowError(e.message); finishPc(aiDiv, fullText, fullText); }});
    }}).catch(e => {{ pcShowError(e.message); finishPc(aiDiv, '', ''); }});
  }};

  function finishPc(div, text, rawText) {{
    if (text) {{
      div.innerHTML = pcMarkdown(text);
      pcMessages.push({{ role: 'assistant', content: rawText || text }});
    }} else {{
      div.innerHTML = '<em style="color:#999">(no response)</em>';
    }}
    pcStreaming = false;
    document.getElementById('pc-send').disabled = false;
    document.querySelectorAll('.pc-chip').forEach(b => b.disabled = false);
    pcScrollBottom();
  }}
  function pcShowError(msg) {{
    const err = document.getElementById('pc-error');
    err.textContent = 'Error: ' + msg;
    err.style.display = 'block';
  }}

  document.getElementById('pc-input').addEventListener('keydown', function(e) {{
    if (e.key === 'Enter' && !e.shiftKey) {{ e.preventDefault(); pcSend(); }}
  }});

  // ── Holdings News ─────────────────────────────────────────────────────────
  window.toggleAiNews = function() {{
    const card = document.getElementById('ai-news-card');
    if (card) {{
      card.classList.toggle('collapsed');
      localStorage.setItem('aiNewsCollapsed', card.classList.contains('collapsed') ? '1' : '0');
    }}
  }};

  // Default collapsed; restore open only if user previously opened it
  (function() {{
    if (localStorage.getItem('aiNewsCollapsed') !== '0') {{
      const card = document.getElementById('ai-news-card');
      if (card) card.classList.add('collapsed');
    }}
  }})();

  function _fmtPubDate(s) {{
    if (!s) return '';
    try {{
      const d = new Date(s);
      const now = new Date();
      const diffH = Math.round((now - d) / 3600000);
      if (diffH < 1) return 'just now';
      if (diffH < 24) return diffH + 'h ago';
      if (diffH < 48) return 'yesterday';
      return d.toLocaleDateString('en-US', {{month:'short', day:'numeric'}});
    }} catch(e) {{ return ''; }}
  }}

  let _newsSummaryPollTimer = null;

  function _setNewsStatus(msg) {{
    let el = document.getElementById('ai-news-status');
    if (!el) {{
      el = document.createElement('div');
      el.id = 'ai-news-status';
      el.style.cssText = 'font-size:11px;color:#718096;margin-bottom:10px;display:flex;align-items:center;gap:6px;';
      const body = document.getElementById('ai-news-body');
      if (body) body.parentNode.insertBefore(el, body);
    }}
    el.textContent = msg;
  }}
  function _clearNewsStatus() {{
    const el = document.getElementById('ai-news-status');
    if (el) el.remove();
  }}

  // ── News Intelligence helpers (0587 + 0588 fixes) ────────────────────────
  // Thresholds use signal_strength (0-100, absolute event quality) NOT portfolio_priority.
  // portfolio_priority is used only for ordering within buckets (0588).
  const _EMERGING_RISK_THRESH = 45;
  const _EMERGING_OPP_THRESH  = 45;
  const _THESIS_THRESH        = 25;

  function _trendBadge(trend) {{
    const map = {{
      'NEW':'badge-new','CONFIRMING':'badge-confirming','ACCELERATING':'badge-accel',
      'REVERSING':'badge-reversing','FADING':'badge-fading','RESOLVED':'badge-fading',
    }};
    return `<span class="news-badge ${{map[trend]||'badge-watch'}}">${{trend||''}}</span>`;
  }}
  function _confirmBadge(c) {{
    if (c === 'MULTI_SIGNAL_CONFIRMATION') return `<span class="news-badge badge-multi">MULTI-SIG</span>`;
    if (c === 'SOFT_CONFIRMATION')         return `<span class="news-badge badge-soft">SOFT CONF</span>`;
    if (c === 'CONTRADICTED')              return `<span class="news-badge badge-contradicted">CONTRA</span>`;
    return '';
  }}
  function _sigClass(dir) {{
    if (dir === 'NEGATIVE') return 'risk-card';
    if (dir === 'POSITIVE') return 'opp-card';
    return 'watch-card';
  }}
  // Classify by signal_strength (absolute event quality), not portfolio_priority (0588 fix)
  function _bucketClass(dir, hasThesis, sig, triggerProx) {{
    if (dir === 'NEGATIVE' && sig >= _EMERGING_RISK_THRESH) return 'risk';
    if (dir === 'POSITIVE' && sig >= _EMERGING_OPP_THRESH)  return 'opp';
    if (hasThesis && (sig >= _THESIS_THRESH || (triggerProx && triggerProx > 0))) return 'thesis';
    return 'watch';
  }}
  function _watchNextText(ev) {{
    const horizon = (ev.expected_horizon || ev.horizon || 'SHORT').toLowerCase();
    const et = (ev.event_type || '').toUpperCase();
    const trend = ev.trend_status || 'NEW';
    const dir = ev.direction || 'NEUTRAL';
    if (et === 'EARNINGS')
      return `Watch next earnings to ${{dir === 'NEGATIVE' ? 'confirm stabilization' : 'confirm improvement'}}`;
    if (et === 'GUIDANCE_CHANGE')
      return `Watch ${{horizon === 'immediate' ? 'imminent' : 'next'}} management commentary to validate guidance`;
    if (et === 'DEMAND')
      return `Track ${{ev.affected_metric || 'revenue trajectory'}} over ${{horizon}} horizon`;
    if (et === 'REGULATORY' || et === 'LITIGATION')
      return `Monitor regulatory/legal timeline — ${{horizon}} resolution expected`;
    if (trend === 'ACCELERATING')
      return 'Monitor for further acceleration — trend is strengthening';
    if (trend === 'REVERSING')
      return 'Confirm reversal holds over next 30 days';
    if (trend === 'FADING' || trend === 'RESOLVED')
      return 'No follow-up expected unless concern resurfaces';
    return `Monitor ${{et.replace(/_/g,' ').toLowerCase()}} development over ${{horizon}} horizon`;
  }}

  function _renderIntelCard(ticker, ev, summary, bt) {{
    const dir    = ev.direction || 'NEUTRAL';
    const trend  = ev.trend_status || 'NEW';
    const conf   = ev.confirmation_class || 'NEWS_ONLY';
    const sig    = ev.signal_strength || 0;
    const pp     = ev.portfolio_priority || 0;
    const pillar = ev.pillar_name || ev.risk_name || '';
    const hasThesis = Boolean(pillar) || Boolean(ev.thesis_relevance > 0.25);
    // Classify by signal_strength, not portfolio_priority (0588 fix)
    const bucket = _bucketClass(dir, hasThesis, sig, ev.event_trigger_proximity || ev.trigger_proximity || 0);
    const cardClass = _sigClass(dir) + (bucket === 'thesis' ? ' thesis-card' : '');

    let dirBadge = '';
    if (dir === 'NEGATIVE')     dirBadge = `<span class="news-badge badge-risk">RISK</span>`;
    else if (dir === 'POSITIVE') dirBadge = `<span class="news-badge badge-opp">OPP</span>`;
    else                         dirBadge = `<span class="news-badge badge-watch">${{dir}}</span>`;

    const evTypeLabel = (ev.event_type||'').replace(/_/g,' ');
    const evId = 'ni-' + ticker + '-' + (ev.event_type||'') + '-' + Math.random().toString(36).slice(2,6);

    // Prose summary from existing format
    const s = summary || {{}};
    const _v = x => x && x !== 'null' && x !== 'None' ? x : null;
    const prosSummary = _v(s.news) || '';

    // Evidence (article titles)
    const titleList = ev.titles || ev.source_titles || [];
    const titles    = Array.isArray(titleList) ? titleList : (typeof titleList==='string' ? JSON.parse(titleList||'[]') : []);

    // Confirmation note
    const confirmSigs = ev.confirmation_signals || {{}};
    let confirmNote = '';
    const alpha1d = confirmSigs.alpha_1d;
    const alpha5d = confirmSigs.alpha_5d;
    if (alpha1d != null || alpha5d != null) {{
      confirmNote = `Alpha: 1d=${{alpha1d!=null?((alpha1d>0?'+':'')+alpha1d.toFixed(1)+'%'):'—'}} 5d=${{alpha5d!=null?((alpha5d>0?'+':'')+alpha5d.toFixed(1)+'%'):'—'}}`;
    }}
    if (confirmSigs.thesis_health != null) {{
      confirmNote += (confirmNote?' · ':'') + `Thesis health: ${{confirmSigs.thesis_health.toFixed(0)}}/100`;
    }}

    let html = `<div class="news-intel-card ${{cardClass}}" id="${{evId}}">`;
    html += `<div class="news-intel-header" onclick="this.parentNode.querySelector('.news-intel-body').style.display=this.parentNode.querySelector('.news-intel-body').style.display==='none'?'block':'none'">`;
    html += `<div style="display:flex;align-items:center;gap:6px;">`;
    html += `<span class="news-intel-ticker">${{ticker}}</span>`;
    html += `<div class="news-intel-badges">${{dirBadge}}${{_trendBadge(trend)}}${{_confirmBadge(conf)}}</div>`;
    if (pillar) html += `<span style="font-size:9px;color:#f6ad55;" title="Thesis pillar/risk">⚡${{pillar}}</span>`;
    html += `</div>`;
    html += `<span class="news-signal-bar" title="Signal strength / Portfolio priority">sig ${{sig.toFixed(0)}} · pp ${{pp.toFixed(0)}}</span>`;
    html += `</div>`;

    html += `<div class="news-intel-body" style="display:none">`;

    if (ev.evidence) {{
      html += `<div class="news-intel-section">`;
      html += `<div class="news-intel-section-label">What Changed</div>`;
      html += `<div class="news-intel-section-body">${{ev.evidence}}</div>`;
      html += `</div>`;
    }}
    if (prosSummary) {{
      html += `<div class="news-intel-section">`;
      html += `<div class="news-intel-section-label">Analysis</div>`;
      html += `<div class="news-intel-section-body">${{prosSummary}}</div>`;
      html += `</div>`;
    }}
    if (pillar || ev.catalyst_name) {{
      const impactTarget = pillar || ev.catalyst_name || '';
      html += `<div class="news-intel-section">`;
      html += `<div class="news-intel-section-label">Thesis Impact</div>`;
      html += `<div class="news-intel-section-body news-intel-thesis">${{evTypeLabel}} ${{dir.toLowerCase()}} → ${{impactTarget}}</div>`;
      html += `</div>`;
    }}
    html += `<div class="news-intel-section">`;
    html += `<div class="news-intel-section-label">Why It Matters</div>`;
    const occLabel = ev.occurrence_count_30d > 1 ? ` · ${{ev.occurrence_count_30d}}× in 30d` : '';
    html += `<div class="news-intel-section-body">`;
    html += `${{evTypeLabel}} · ${{ev.magnitude||'MEDIUM'}} magnitude · ${{(ev.expected_horizon||ev.horizon||'SHORT').toLowerCase()}} horizon${{occLabel}}`;
    html += `</div></div>`;

    if (confirmNote || conf !== 'NEWS_ONLY') {{
      const cnClass = conf==='MULTI_SIGNAL_CONFIRMATION'?'news-intel-confirm-multi':conf==='CONTRADICTED'?'news-intel-confirm-contra':'';
      html += `<div class="news-intel-section">`;
      html += `<div class="news-intel-section-label">Confirmation</div>`;
      html += `<div class="news-intel-section-body ${{cnClass}}">${{conf.replace(/_/g,' ')}}${{confirmNote?' · '+confirmNote:''}}`;
      if (ev.skepticism_note) html += ` — ${{ev.skepticism_note}}`;
      html += `</div></div>`;
    }}

    const extraFactors = [
      _v(s.rates) ? ['📈 Rates', s.rates] : null,
      _v(s.trade) ? ['🌐 Trade', s.trade] : null,
      _v(s.environment) ? ['🏛 Environment', s.environment] : null,
      _v(s.leg_risk) ? ['🔴 Legislative Risk', s.leg_risk] : null,
      _v(s.leg_opp) ? ['🟢 Legislative Opp', s.leg_opp] : null,
      _v(s.tax_angle) ? ['⚖ Tax', s.tax_angle] : null,
    ].filter(Boolean);
    for (const [label, val] of extraFactors) {{
      html += `<div class="ai-news-factor"><span class="ai-news-factor-label">${{label}}</span>${{val}}</div>`;
    }}

    // Watch Next (0588)
    const watchText = _watchNextText(ev);
    if (watchText) {{
      html += `<div class="news-intel-section">`;
      html += `<div class="news-intel-section-label">Watch Next</div>`;
      html += `<div class="news-intel-section-body" style="font-style:italic;color:#a0aec0;">${{watchText}}</div>`;
      html += `</div>`;
    }}

    if (titles.length) {{
      const listId = evId + '-ev';
      html += `<span class="news-evidence-toggle" onclick="document.getElementById('${{listId}}').classList.toggle('open');this.textContent=document.getElementById('${{listId}}').classList.contains('open')?'▲ Hide sources':'▼ ${{titles.length}} source${{titles.length>1?'s':''}}">▼ ${{titles.length}} source${{titles.length>1?'s':''}}</span>`;
      html += `<div class="news-evidence-list" id="${{listId}}">`;
      for (const t of titles) {{
        html += `<div class="news-evidence-item">· ${{t}}</div>`;
      }}
      html += `</div>`;
    }}

    html += `</div></div>`;
    return {{ html, bucket, pp }};
  }}

  function _newsEscape(value) {{
    return String(value == null ? '' : value).replace(/[&<>"']/g, c => ({{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}}[c]));
  }}

  function _renderPortfolioAnalysis(analysis) {{
    const esc = _newsEscape;
    const sources = analysis.sources || {{}};
    let html = '<div style="margin-bottom:14px;color:#cbd5e0;font-size:12px;">What deserves attention in your portfolio</div>';
    for (const [kind, label, color] of [['risk','Risks','#fc8181'],['opportunity','Opportunities','#68d391'],['policy','Legislative & policy watch','#c4b5fd']]) {{
      const items = (analysis.insights || []).filter(item => item.kind === kind);
      html += `<section style="margin-bottom:20px"><h3 style="color:${{color}};font-size:14px;margin:0 0 10px">${{label}}</h3>`;
      if (!items.length) {{
        const available = analysis.context_status && analysis.context_status.policy_count;
        const text = kind === 'policy' ? (available ? 'Official records reviewed; no material portfolio connection established in this briefing.' : 'No current, sufficiently relevant official policy evidence is available for this briefing.') : 'No additional material '+(kind === 'risk' ? 'risk' : 'opportunity')+' established from the reviewed evidence.';
        html += `<div style="font-size:12px;color:#94a3b8">${{text}}</div>`;
      }}
      for (const item of items) {{
        const exposure = item.exposure_pct == null ? '' : ` · ${{Number(item.exposure_pct).toFixed(1)}}% of portfolio`;
        html += `<article style="border-left:3px solid ${{color}};background:rgba(255,255,255,.035);padding:12px 14px;margin-bottom:10px;border-radius:5px">`;
        html += `<div style="font-weight:700;color:#e2e8f0;margin-bottom:5px">${{esc(item.title)}}</div>`;
        html += `<div style="font-size:11px;color:${{color}};margin-bottom:8px">${{esc((item.tickers || []).join(', '))}}${{esc(exposure)}}</div>`;
        html += `<p style="font-size:12px;color:#cbd5e0;line-height:1.6;margin:6px 0">${{esc(item.what_changed)}}</p>`;
        html += `<p style="font-size:13px;color:#e2e8f0;line-height:1.6;margin:8px 0">${{esc(item.portfolio_impact)}}</p>`;
        html += `<p style="font-size:12px;line-height:1.6;margin:8px 0"><strong>What to do or watch:</strong> ${{esc(item.watch_or_action)}}</p>`;
        const links = (item.source_ids || []).map(id => {{
          const source = sources[id];
          if (!source) return '';
          const url = String(source.url || '');
          return url.startsWith('https://') || url.startsWith('http://') ? `<a class="ai-news-link" href="${{esc(url)}}" target="_blank" rel="noopener noreferrer">${{esc(source.title)}}</a>` : esc(source.title);
        }}).filter(Boolean);
        html += `<div style="font-size:10px;color:#94a3b8;margin-top:8px">${{esc(item.evidence_level)}}<div style="margin-top:5px">${{links.join(' · ')}}</div></div></article>`;
      }}
      html += '</section>';
    }}
    const limits = (analysis.context_status || {{}}).limitations || [];
    if (limits.length) html += `<details style="font-size:11px;color:#94a3b8;margin-bottom:14px"><summary>Coverage and data limits</summary>${{limits.map(t => '<p>'+esc(t)+'</p>').join('')}}</details>`;
    return html;
  }}

  function _renderBrief(summaries) {{
    const esc = _newsEscape;
    const coverage = summaries._coverage || {{}};
    const articles = summaries._by_ticker || {{}};
    let html = '';
    const digest = summaries._digest || [];
    if (digest.length && !summaries._analysis) {{
      html += '<div class="news-outlook-panel" style="display:block"><strong>Portfolio developments</strong>';
      for (const ticker of digest) {{
        const s = summaries[ticker];
        if (s) html += `<p><strong>${{esc(ticker)}}</strong> — ${{esc(s.why_it_matters)}}</p>`;
      }}
      html += '</div>';
    }}
    const statuses = {{reviewed:'Reviewed — no separate priority conclusion', no_material_change:'No material development in reviewed coverage', no_recent_articles:'No recent matching articles', unavailable:'Coverage unavailable'}};
    const quiet = [];
    for (const [ticker, status] of Object.entries(coverage)) {{
      const s = summaries[ticker];
      if (!s || status !== 'material') {{
        const links = (articles[ticker] || []).map(a => {{
          const url = String(a.url || '');
          return url.startsWith('https://') || url.startsWith('http://') ? `<a href="${{esc(url)}}" target="_blank" rel="noopener noreferrer">${{esc(a.source || 'Source')}}</a>` : '';
        }}).filter(Boolean).join(' · ');
        quiet.push(`<div style="margin:8px 0"><strong>${{esc(ticker)}}</strong> — ${{esc(statuses[status] || 'Analysis incomplete')}}${{s ? ': '+esc(s.news) : ''}} ${{links}}</div>`);
        continue;
      }}
      html += `<div class="ai-news-ticker"><div class="ai-news-ticker-label">${{esc(ticker)}}</div>`;
      html += `<div class="ai-news-summary">${{esc(s.news)}}</div>`;
      if (!summaries._analysis) {{
        html += `<div class="ai-news-factor"><strong>Portfolio impact:</strong> ${{esc(s.why_it_matters)}}</div>`;
        html += `<div class="ai-news-factor"><strong>Watch next:</strong> ${{esc(s.watch_next)}}</div>`;
      }}
      for (const a of articles[ticker] || []) {{
        const url = String(a.url || '');
        if (url.startsWith('https://') || url.startsWith('http://')) html += `<div class="ai-news-item"><a class="ai-news-link" href="${{esc(url)}}" target="_blank" rel="noopener noreferrer">${{esc(a.title)}}</a><span class="ai-news-source">${{esc(a.source)}} · ${{esc(a.pub_date)}}</span></div>`;
      }}
      html += '</div>';
    }}
    if (quiet.length) html += `<details style="padding:10px"><summary>Other holdings · ${{quiet.length}}</summary>${{quiet.join('')}}</details>`;
    if (summaries._analysis) return _renderPortfolioAnalysis(summaries._analysis) + `<details style="margin-top:16px"><summary style="cursor:pointer;color:#a0aec0">Holding-by-holding news and sources</summary><div style="margin-top:12px">${{html}}</div></details>`;
    return html || '<span>No holdings to review.</span>';
  }}

  function _renderNewsBody(bt, summaries, generating, events, themes) {{
    if (summaries && summaries._brief_version) return _renderBrief(summaries);
    const tickers = Object.keys(bt);
    if (!tickers.length) {{
      return '<span id="ai-news-loading" style="color:#718096;font-size:12px;">No holding-specific news found.</span>';
    }}

    const eventsMap  = (events && typeof events === 'object') ? events : {{}};
    const themesList = Array.isArray(themes) ? themes : [];
    let html = '';

    // Portfolio-level outlook panel (existing)
    const outlook = summaries && summaries._outlook;
    if (outlook) {{
      let panelHtml = '<div class="news-outlook-panel">';
      if (outlook.top_risk)        panelHtml += `<div class="news-outlook-cell news-outlook-risk"><div class="news-outlook-cell-label">🔴 Top Risk</div><div class="news-outlook-cell-body">${{outlook.top_risk}}</div></div>`;
      if (outlook.top_opportunity) panelHtml += `<div class="news-outlook-cell news-outlook-opp"><div class="news-outlook-cell-label">🟢 Opportunity</div><div class="news-outlook-cell-body">${{outlook.top_opportunity}}</div></div>`;
      if (outlook.tax_watch)       panelHtml += `<div class="news-outlook-cell news-outlook-tax"><div class="news-outlook-cell-label">⚖ Tax Watch</div><div class="news-outlook-cell-body">${{outlook.tax_watch}}</div></div>`;
      panelHtml += '</div>';
      if (outlook.action_items && outlook.action_items.length) {{
        panelHtml += '<div class="news-action-list"><div class="news-action-list-label">📋 Action Items</div>';
        for (const item of outlook.action_items) {{
          panelHtml += `<div class="news-action-item">▸ ${{item}}</div>`;
        }}
        panelHtml += '</div>';
      }}
      html += `<div class="legislative-outlook-banner">${{panelHtml}}</div>`;
    }} else if (summaries && summaries._legislative_outlook) {{
      html += `<div class="legislative-outlook-banner"><span class="legislative-outlook-label">⚖ Legislative Watch</span><div class="legislative-outlook-body">${{summaries._legislative_outlook}}</div></div>`;
    }}

    // Portfolio theme alerts (0585)
    if (themesList.length) {{
      for (const th of themesList) {{
        const tks = Array.isArray(th.affected_tickers) ? th.affected_tickers.join(', ') : '';
        html += `<div class="news-portfolio-theme">`;
        html += `<div class="news-portfolio-theme-label">⚡ Portfolio Theme: ${{th.event_type.replace(/_/g,' ')}} (${{th.direction}})</div>`;
        html += `<div class="news-portfolio-theme-body">${{th.description}} — ${{tks}}</div>`;
        html += `</div>`;
      }}
    }}

    // If we have structured events, render 4-bucket layout (0587)
    const hasIntelData = Object.keys(eventsMap).length > 0;
    if (hasIntelData) {{
      const buckets = {{ risk: [], opp: [], thesis: [], watch: [] }};
      const nothingTickers = [];

      // Build cards: up to 3 events per ticker; each bucketed by its own direction+signal (0600)
      for (const ticker of tickers) {{
        const tickerEvents = eventsMap[ticker] || [];
        const s = summaries && summaries[ticker];
        if (!tickerEvents.length) {{
          nothingTickers.push(ticker);
          continue;
        }}
        for (let i = 0; i < Math.min(3, tickerEvents.length); i++) {{
          const ev = tickerEvents[i];
          const r = _renderIntelCard(ticker, ev, s, bt);
          buckets[r.bucket].push({{ html: r.html, pp: r.pp, ticker }});
        }}
      }}

      const BUCKET_CONFIG = [
        {{ key: 'risk',   label: '🔴 Emerging Risks',        cls: '' }},
        {{ key: 'opp',    label: '🟢 Emerging Opportunities', cls: '' }},
        {{ key: 'thesis', label: '⚡ Thesis Changes',         cls: '' }},
        {{ key: 'watch',  label: '🔵 Watch',                  cls: '' }},
      ];

      for (const {{ key, label, cls }} of BUCKET_CONFIG) {{
        const items = buckets[key].sort((a,b) => b.pp - a.pp);
        if (!items.length) continue;
        html += `<div class="news-bucket ${{cls}}">`;
        html += `<div class="news-bucket-header">${{label}}<span class="news-bucket-count">${{items.length}}</span></div>`;
        html += `<div class="news-bucket-body">`;
        for (const item of items) html += item.html;
        html += `</div></div>`;
      }}

      // Nothing Material Changed bucket — starts collapsed (0588 fix)
      if (nothingTickers.length) {{
        const nmId = 'nm-bucket-' + Math.random().toString(36).slice(2,6);
        html += `<div class="news-bucket news-bucket-nothing collapsed" id="${{nmId}}">`;
        html += `<div class="news-bucket-header" onclick="document.getElementById('${{nmId}}').classList.toggle('collapsed')">`;
        html += `⬜ Nothing Material Changed<span class="news-bucket-count">${{nothingTickers.length}}</span>`;
        html += `</div>`;
        html += `<div class="news-bucket-body" style="font-size:11px;color:#4a5568;padding:4px 0;">`;
        html += nothingTickers.join(', ');
        html += `</div></div>`;
      }}

    }} else {{
      // Legacy fallback: simple ticker list if no structured events
      for (const ticker of tickers) {{
        const items = bt[ticker];
        if (!items || !items.length) continue;
        const s = summaries && summaries[ticker];
        let tickerHtml = '';
        if (s) {{
          if (s.news) {{
            tickerHtml += `<div class="ai-news-summary">${{s.news}}</div>`;
            const _v = x => x && x !== 'null' && x !== 'None' ? x : null;
            if (_v(s.rates))       tickerHtml += `<div class="ai-news-factor"><span class="ai-news-factor-label">📈 Rates</span>${{_v(s.rates)}}</div>`;
            if (_v(s.trade))       tickerHtml += `<div class="ai-news-factor"><span class="ai-news-factor-label">🌐 Trade</span>${{_v(s.trade)}}</div>`;
            if (_v(s.environment)) tickerHtml += `<div class="ai-news-factor"><span class="ai-news-factor-label">🏛 Environment</span>${{_v(s.environment)}}</div>`;
            if (_v(s.leg_risk))    tickerHtml += `<div class="ai-news-factor ai-news-leg-risk"><span class="ai-news-factor-label">🔴 Legislative Risk</span>${{_v(s.leg_risk)}}</div>`;
            if (_v(s.leg_opp))     tickerHtml += `<div class="ai-news-factor ai-news-leg-opp"><span class="ai-news-factor-label">🟢 Legislative Opp</span>${{_v(s.leg_opp)}}</div>`;
            if (_v(s.tax_angle))   tickerHtml += `<div class="ai-news-factor ai-news-tax"><span class="ai-news-factor-label">⚖ Tax Angle</span>${{_v(s.tax_angle)}}</div>`;
            if (_v(s.legislation) && !_v(s.leg_risk) && !_v(s.leg_opp)) tickerHtml += `<div class="ai-news-factor"><span class="ai-news-factor-label">⚖ Legislation</span>${{_v(s.legislation)}}</div>`;
          }} else if (s.summary) {{
            tickerHtml += `<div class="ai-news-summary">${{s.summary}}</div>`;
            if (s.macro_angle) tickerHtml += `<div class="ai-news-macro">📊 ${{s.macro_angle}}</div>`;
          }}
        }} else if (generating) {{
          tickerHtml += `<div style="font-size:11px;color:#4a5568;font-style:italic;padding:2px 0 4px;">Analyzing…</div>`;
          for (const item of items.slice(0, 3)) {{
            const title = _newsEscape(item.title || '');
            const rawUrl = String(item.url || '');
            const url = rawUrl.startsWith('https://') || rawUrl.startsWith('http://') ? _newsEscape(rawUrl) : '';
            const src = _newsEscape(item.source || '');
            const link  = url
              ? `<a class="ai-news-link" href="${{url}}" target="_blank" rel="noopener">${{title}}</a>`
              : `<span class="ai-news-link" style="color:#a0aec0">${{title}}</span>`;
            tickerHtml += `<div class="ai-news-item">${{link}}<span class="ai-news-source">${{src}}</span></div>`;
          }}
        }}
        if (tickerHtml) html += `<div class="ai-news-ticker"><div class="ai-news-ticker-label">${{ticker}}</div>${{tickerHtml}}</div>`;
      }}
    }}

    return html || '<span id="ai-news-loading" style="color:#718096;font-size:12px;">No holding-specific news found.</span>';
  }}

  let _newsStarted = 0;
  let _newsRequest = 0;
  function _newsBusy(busy) {{
    const button = document.getElementById('ai-news-refresh');
    if (button) {{ button.disabled = busy; button.textContent = busy ? 'Analyzing…' : '↻ Refresh'; }}
  }}
  function _applyNewsResponse(data) {{
    const body = document.getElementById('ai-news-body');
    const generating = data.status === 'generating';
    _newsBusy(generating);
    if (body && (data.summaries || Object.keys(data.by_ticker || {{}}).length)) {{
      body.innerHTML = _renderNewsBody(data.by_ticker || {{}}, data.summaries, true, data.events, data.themes);
    }}
    const ts = document.getElementById('ai-news-timestamp');
    if (ts && data.generated_at) ts.textContent = _fmtTimestamp(data.generated_at, data.generated_at_et) + (data.stale ? ' · previous brief' : '');
    if (generating) _setNewsStatus('Reviewing risks, opportunities and policy… '+Math.round((Date.now()-_newsStarted)/1000)+'s elapsed. The previous brief remains visible.');
    else if (data.error) _setNewsStatus('Refresh incomplete: ' + data.error);
    else _clearNewsStatus();
    return generating;
  }}

  async function _fetchNews(force, request) {{
    try {{
      const response = await fetch('/api/news-summary' + (force ? '?force=1' : ''), {{signal: AbortSignal.timeout(5000)}});
      if (!response.ok) throw new Error('News service unavailable');
      const data = await response.json();
      if (request !== _newsRequest) return;
      const generating = _applyNewsResponse(data);
      if (generating && Date.now() - _newsStarted < 185000) {{
        _newsSummaryPollTimer = setTimeout(() => _fetchNews(false, request), 1000);
      }} else if (generating) {{
        _newsBusy(false);
        _setNewsStatus('Analysis could not finish within 3 minutes; previous brief retained. Refresh to retry.');
      }}
    }} catch (e) {{
      if (request === _newsRequest) {{ _newsBusy(false); _setNewsStatus('News refresh unavailable; previous brief retained.'); }}
    }}
  }}

  window.loadHoldingNews = function(force=false) {{
    if (_newsSummaryPollTimer) clearTimeout(_newsSummaryPollTimer);
    _newsStarted = Date.now();
    _newsRequest++;
    if (force) {{
      const card = document.getElementById('ai-news-card');
      if (card) card.classList.remove('collapsed');
      _newsBusy(true);
      _setNewsStatus('Starting a fresh portfolio analysis…');
    }}
    _fetchNews(force, _newsRequest);
  }};

  // ── Init ─────────────────────────────────────────────────────────────────
  loadMacroBar();
  loadAiInsight(false);
  loadHoldingNews(false);
}})();
</script>
{help_assets()}
</body>
</html>
"""
    return (html, valuation) if include_valuation else html


def _atomic_dashboard_write(path, text):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode='w',encoding='utf-8',dir=path.parent,delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(text)
        os.chmod(temporary,0o644)
        os.replace(temporary,path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def main():
    portfolio, layers, holdings = load_data()
    html, valuation = build_dashboard(portfolio, layers, holdings,include_valuation=True)
    _atomic_dashboard_write(OUT_PATH.parent/'portfolio-valuation.json',json.dumps(valuation,allow_nan=False))
    _atomic_dashboard_write(OUT_PATH,html)
    print(f"Dashboard written to: {OUT_PATH}")


if __name__ == "__main__":
    main()
