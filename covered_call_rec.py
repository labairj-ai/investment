from __future__ import annotations
#!/usr/bin/env python3
"""
Covered call recommendation engine — V2

Central question: does selling this call provide positive expected value versus
simply continuing to own the stock?  Every contract is ranked by covered-call
alpha (E[premium - upside surrendered]) rather than raw annualized yield.

Key metrics
-----------
cc_alpha          : exec_premium - E[max(S_T-K, 0)] under blended real-world drift
regret_threshold  : K + exec_premium  (stock price where CC starts trailing hold)
regret_prob       : P(S_T > K + exec_premium) under real-world model
itm_prob_rn       : N(d2)  risk-neutral probability of expiring ITM
itm_prob_real     : estimated probability of expiring ITM under real-world price drift (mu)
expected_move     : S × IV × sqrt(T)  1-sigma move over option life
z_strike          : ln(K/S) / (IV×sqrt(T))  vol-normalised distance to strike
iv_richness       : IV / HV_forecast - 1  (>0 means IV rich vs expected realised)
exec_premium      : bid + 0.25×(ask-bid)  estimated fill price
liquidity_score   : 0-100 composite (spread, OI, volume)

Profit floor (per-contract, premium counts toward floor):
  K + exec_premium >= max(C × (1 + R_MIN), S × (1 + R_FORWARD))

Usage:
  python3 covered_call_rec.py EW
  python3 covered_call_rec.py EW GRMN
  python3 covered_call_rec.py           # all holdings
"""

import csv
import math
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path

import yfinance as yf
from time_utils import now_utc, today_eastern, now_eastern
import warnings
warnings.filterwarnings("ignore")

from dataclasses import dataclass, field as _dc_field

from strategy_config import (
    CC_MIN_DTE as MIN_DTE,
    CC_MAX_DTE as MAX_DTE,
    CC_MAX_DTE_EXTENDED as MAX_DTE_EXTENDED,
    CC_R_MIN as R_MIN,
    CC_R_FORWARD as R_FORWARD,
    CC_EXEC_LAMBDA as EXEC_LAMBDA,
    CC_MIN_BID as MIN_BID,
    CC_TOP_N as TOP_N,
    CC_MAX_STRIKE_MULTIPLIER as MAX_STRIKE_MULTIPLIER,
    TAX_ST_RATE,
    TAX_LT_RATE,
    CC_ASSIGNMENT_TAX_FRICTION_THRESHOLD,
)

# ── Settings ──────────────────────────────────────────────────────────────────

RISK_FREE_RATE = 0.045

# Drift model
DRIFT_WEIGHT_60D   = 0.50
DRIFT_WEIGHT_252D  = 0.25
DRIFT_WEIGHT_MKT   = 0.25
DRIFT_MKT_LONG_RUN = 0.10
DRIFT_CAP          = 0.50

PROJECT_DIR  = Path(__file__).parent
HOLDINGS_CSV = PROJECT_DIR / "holdings.csv"


# ── Retry helper ──────────────────────────────────────────────────────────────

def _yf_retry(fn, retries=2, delay=2.0):
    for attempt in range(retries + 1):
        try:
            return fn()
        except Exception:
            if attempt < retries:
                time.sleep(delay)
            else:
                raise


# ── Math ─────────────────────────────────────────────────────────────────────

def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2)))

def _norm_pdf(x: float) -> float:
    return math.exp(-0.5 * x * x) / math.sqrt(2 * math.pi)

def _bs_d1d2(S, K, T, sigma, r=RISK_FREE_RATE, q=0.0):
    sq = sigma * math.sqrt(T)
    d1 = (math.log(S / K) + (r - q + 0.5 * sigma ** 2) * T) / sq
    return d1, d1 - sq


def call_delta(S: float, K: float, T: float, sigma: float,
               r: float = RISK_FREE_RATE, q: float = 0.0) -> float:
    if T <= 0 or sigma <= 0 or S <= 0 or K <= 0:
        return 0.0
    try:
        d1, _ = _bs_d1d2(S, K, T, sigma, r, q)
        return math.exp(-q * T) * _norm_cdf(d1)
    except (ValueError, ZeroDivisionError):
        return 0.0


def call_gamma(S: float, K: float, T: float, sigma: float,
               r: float = RISK_FREE_RATE, q: float = 0.0) -> float:
    if T <= 0 or sigma <= 0 or S <= 0 or K <= 0:
        return 0.0
    try:
        d1, _ = _bs_d1d2(S, K, T, sigma, r, q)
        return math.exp(-q * T) * _norm_pdf(d1) / (S * sigma * math.sqrt(T))
    except (ValueError, ZeroDivisionError):
        return 0.0


def bs_call_price(S: float, K: float, T: float, sigma: float,
                  r: float = RISK_FREE_RATE, q: float = 0.0) -> float:
    if T <= 0 or sigma <= 0 or S <= 0 or K <= 0:
        return max(0.0, S - K)
    try:
        d1, d2 = _bs_d1d2(S, K, T, sigma, r, q)
        return (S * math.exp(-q * T) * _norm_cdf(d1)
                - K * math.exp(-r * T) * _norm_cdf(d2))
    except (ValueError, ZeroDivisionError):
        return 0.0


def call_extrinsic(S: float, K: float, option_price: float) -> float:
    return max(0.0, option_price - max(0.0, S - K))


def itm_prob_rn(S: float, K: float, T: float, sigma: float,
                r: float = RISK_FREE_RATE, q: float = 0.0) -> float:
    """Risk-neutral probability of expiring ITM: N(d2). Lower than delta (N(d1))."""
    if T <= 0 or sigma <= 0 or S <= 0 or K <= 0:
        return 1.0 if S > K else 0.0
    try:
        _, d2 = _bs_d1d2(S, K, T, sigma, r, q)
        return _norm_cdf(d2)
    except (ValueError, ZeroDivisionError):
        return 0.0


def itm_prob_real(S: float, K: float, T: float, sigma: float,
                  mu: float = RISK_FREE_RATE, q: float = 0.0) -> float:
    """Estimated probability of expiring ITM under real-world price-return drift mu."""
    if T <= 0 or sigma <= 0 or S <= 0 or K <= 0:
        return 1.0 if S > K else 0.0
    try:
        d2_real = (math.log(S / K) + (mu - q - 0.5 * sigma ** 2) * T) / (sigma * math.sqrt(T))
        return _norm_cdf(d2_real)
    except (ValueError, ZeroDivisionError):
        return 0.0


def expected_upside_lost(S: float, K: float, T: float, sigma: float,
                          mu: float = RISK_FREE_RATE, q: float = 0.0) -> float:
    """E[max(S_T - K, 0)] under real-world lognormal with drift mu."""
    if T <= 0 or sigma <= 0 or S <= 0 or K <= 0:
        return max(0.0, S - K)
    try:
        sq = sigma * math.sqrt(T)
        d1 = (math.log(S / K) + (mu - q + 0.5 * sigma ** 2) * T) / sq
        d2 = d1 - sq
        return S * math.exp((mu - q) * T) * _norm_cdf(d1) - K * _norm_cdf(d2)
    except (ValueError, ZeroDivisionError):
        return max(0.0, S - K)


def regret_prob(S: float, K: float, P: float, T: float, sigma: float,
                mu: float = RISK_FREE_RATE, q: float = 0.0) -> float:
    """P(S_T > K + P): probability CC underperforms simply holding the stock."""
    return itm_prob_real(S, K + P, T, sigma, mu, q)


# ── Volatility model ──────────────────────────────────────────────────────────

def _estimate_drift(ret) -> float:
    """Blended real-world annualised drift from dividend-adjusted Close.pct_change().
    yfinance auto_adjust=True (default) means returns are total-return drift.
    Caller must subtract q (annual dividend yield) when computing real-world d2."""
    from covered_call_v3 import drift_model
    return drift_model(ret)['mu_center']


def compute_vol_model(hist_df) -> dict:
    """HV20/60/120, EWMA, blended forecast, and real-world drift."""
    ret = hist_df["Close"].pct_change().dropna()
    n   = len(ret)

    def hv_n(days):
        if n < days:
            return None
        v = float(ret.iloc[-days:].std() * math.sqrt(252))
        return v if math.isfinite(v) else None

    hv20  = hv_n(20)
    hv60  = hv_n(60)
    hv120 = hv_n(120)

    lam, var = 0.94, float(ret.iloc[0] ** 2) if n > 0 else 0.04
    for r in ret.iloc[1:]:
        var = lam * var + (1 - lam) * r ** 2
    _hv_ewma_raw = math.sqrt(var * 252)
    hv_ewma = _hv_ewma_raw if math.isfinite(_hv_ewma_raw) else None

    components = [x for x in [hv20, hv_ewma, hv60] if x is not None]
    w_raw      = [0.40, 0.35, 0.25][:len(components)]
    total_w    = sum(w_raw)
    hv_forecast = sum(c * w for c, w in zip(components, w_raw)) / total_w if total_w else 0.30

    return {
        "hv20":        hv20,
        "hv60":        hv60,
        "hv120":       hv120,
        "hv_ewma":     round(hv_ewma, 4) if hv_ewma is not None else None,
        "hv_forecast": round(hv_forecast, 4),
        **__import__("covered_call_v3").drift_model(ret),
    }


# ── Pricing / liquidity model ─────────────────────────────────────────────────

def _exec_premium(bid: float, ask: float) -> float:
    if bid <= 0 and ask <= 0:
        return 0.0
    if bid < MIN_BID:
        return ask * 0.50
    return bid + EXEC_LAMBDA * (ask - bid)


def _spread_pct(bid: float, ask: float) -> float:
    mid = (bid + ask) / 2
    return (ask - bid) / mid if mid > 0 else 1.0


def _safe_int(v, default=0) -> int:
    try:
        f = float(v)
        return int(f) if not math.isnan(f) else default
    except (TypeError, ValueError):
        return default


def _liquidity_score(bid: float, ask: float, volume: int, open_interest: int) -> int:
    score = 0
    sp = _spread_pct(bid, ask)
    if sp < 0.05:   score += 50
    elif sp < 0.10: score += 40
    elif sp < 0.20: score += 30
    elif sp < 0.40: score += 15
    oi = open_interest or 0
    if oi >= 1000:  score += 30
    elif oi >= 500: score += 25
    elif oi >= 100: score += 20
    elif oi >= 50:  score += 15
    elif oi >= 10:  score += 10
    vol = volume or 0
    if vol >= 500:  score += 20
    elif vol >= 100: score += 15
    elif vol >= 50:  score += 10
    elif vol >= 10:  score += 5
    return score


def _clears_profit_floor(K: float, exec_prem: float,
                          avg_cost: float, current_price: float) -> bool:
    """Premium now participates in the floor: K + P >= max(C×(1+R_MIN), S×(1+R_FORWARD))."""
    total = K + exec_prem
    return total >= max(avg_cost * (1 + R_MIN), current_price * (1 + R_FORWARD))


# ── Event model ───────────────────────────────────────────────────────────────

def _expiry_implied_move(stock, current_price: float, today) -> float:
    """ATM straddle cost as a fraction of spot for the nearest short-dated expiry.
    Reflects the market's implied move over the full expiry period, not just earnings."""
    try:
        for exp in (stock.options or []):
            ed = datetime.strptime(exp, "%Y-%m-%d").date()
            dte_this = (ed - today).days
            if not (7 <= dte_this <= 35):
                continue
            chain = stock.option_chain(exp)
            calls, puts = chain.calls, chain.puts
            atm_c = calls.iloc[(calls["strike"] - current_price).abs().argsort()[:1]]
            atm_p = puts.iloc[(puts["strike"] - current_price).abs().argsort()[:1]]
            c_mid = (float(atm_c["bid"].values[0]) + float(atm_c["ask"].values[0])) / 2
            p_mid = (float(atm_p["bid"].values[0]) + float(atm_p["ask"].values[0])) / 2
            straddle = c_mid + p_mid
            if straddle > 0.50:
                return straddle / current_price
    except Exception:
        pass
    return None


def get_risk_events(stock, current_price: float, today, exp_date,
                    strike=None,
                    option_price=None) -> list:
    """
    Returns risk events within [today, exp_date].
    Ex-div uses extrinsic/dividend economics instead of blanket avoidance.
    Earnings uses straddle-implied move vs strike distance when available.
    """
    events = []
    try:
        cal = stock.calendar or {}

        # ── earnings ──────────────────────────────────────────────────────────
        raw_earnings = cal.get("Earnings Date", [])
        if not isinstance(raw_earnings, list):
            raw_earnings = [raw_earnings]
        for ed in raw_earnings:
            if ed is None:
                continue
            ed_date = ed if hasattr(ed, "year") else datetime.strptime(str(ed), "%Y-%m-%d").date()
            if not (today < ed_date <= exp_date):
                continue
            days_to_earn = (ed_date - today).days
            implied_move = _expiry_implied_move(stock, current_price, today)
            if implied_move and strike:
                strike_dist = (strike - current_price) / current_price
                coverage = strike_dist / implied_move if implied_move > 0 else float("inf")
                move_note = (f" | strike covers {coverage:.0%} of "
                             f"expiry-implied ±{implied_move:.0%} move")
            else:
                move_note = ""
            events.append({
                "type":     "earnings",
                "severity": "avoid",
                "date":     str(ed_date),
                "label":    f"📵 AVOID — earnings {ed_date} ({days_to_earn}d){move_note}",
            })

        # ── ex-dividend ───────────────────────────────────────────────────────
        raw_ex = cal.get("Ex-Dividend Date")
        if raw_ex and hasattr(raw_ex, "year") and today < raw_ex <= exp_date:
            days_to_ex = (raw_ex - today).days
            div_amount = None
            try:
                div_amount = float(stock.info.get("lastDividendValue") or 0)
            except Exception:
                pass

            itm = strike is not None and current_price > strike
            if itm and option_price and div_amount and div_amount > 0:
                extrinsic = call_extrinsic(current_price, strike, option_price)
                ratio = div_amount / extrinsic if extrinsic > 0.01 else float("inf")
                if ratio >= 1.0:
                    severity = "avoid"
                    label = (f"📵 AVOID — ex-div {raw_ex} ({days_to_ex}d) "
                             f"div ${div_amount:.2f} ≥ extrinsic ${extrinsic:.2f} "
                             f"— early assignment very likely")
                elif ratio >= 0.50:
                    severity = "caution"
                    label = (f"⚠️ CAUTION — ex-div {raw_ex} ({days_to_ex}d) "
                             f"div ${div_amount:.2f} vs extrinsic ${extrinsic:.2f} "
                             f"({ratio:.0%}) — moderate assignment risk")
                else:
                    severity = "caution"
                    label = (f"ℹ️  ex-div {raw_ex} ({days_to_ex}d) "
                             f"div ${div_amount:.2f} vs extrinsic ${extrinsic:.2f} — low risk")
            else:
                severity = "caution"
                label = f"⚠️ ex-div {raw_ex} ({days_to_ex}d) in window"
                if div_amount:
                    label += f" (div ${div_amount:.2f})"

            events.append({
                "type":     "ex_div",
                "severity": severity,
                "date":     str(raw_ex),
                "label":    label,
            })
    except Exception:
        pass
    return events


# ── Helpers ───────────────────────────────────────────────────────────────────

def normalize_ticker(t: str) -> str:
    t = str(t).strip().upper().lstrip("$")
    if "." in t:
        left, right = t.split(".", 1)
        if right in {"A", "B", "C", "D"}:
            t = f"{left}-{right}"
    return t


def load_holdings() -> dict:
    """Load holdings from CSV using the canonical position loader.

    Returns {ticker: {shares, avg_cost, layer, purchase_date, lots}} where
    multi-lot tickers are correctly aggregated with weighted-average cost.
    The 'lots' list preserves individual (shares, purchase_date) pairs for
    dividend qualification logic.
    """
    from portfolio_positions import load_positions
    result = {}
    for ticker, pos in load_positions(HOLDINGS_CSV).items():
        result[ticker] = {
            "shares":        pos.shares,
            "avg_cost":      pos.avg_cost,
            "layer":         pos.layer,
            "purchase_date": pos.lots[0].purchase_date if pos.lots else None,
            "lots":          [(l.shares, l.purchase_date) for l in pos.lots],
        }
    return result


def _market_price(stock) -> float:
    try:
        p = float(stock.fast_info.last_price or 0)
        if p > 0:
            return p
    except Exception:
        pass
    return None


# ── Multi-factor scoring ──────────────────────────────────────────────────────

def _compute_opp_score(df) -> "pd.Series":
    """Cross-ticker comparable opportunity score using fixed absolute reference scales.

    Unlike Score (within-ticker percentile ranks), OppScore means the same thing
    across different tickers — MSFT 72 vs RIVN 72 are comparable opportunities.

    All inputs mapped to [0,1] before weighting:
      A  CCα% = cc_alpha / S            0–2.5% per contract → [0,1]
      Y  Annualized yield               0–20%/yr            → [0,1]
      V  IV richness                    −50% to +100%       → [0,1]
      L  Liquidity score                0–100               → [0,1]
      R  1 − regret_prob / 0.40         0–40% regret        → [0,1]

    Weights: A 30%, Y 20%, V 20%, L 15%, R 15%
    """
    A = (df["cc_alpha_pct"] / 0.025).clip(0, 1)
    Y = (df["annualized_ret"] / 20.0).clip(0, 1)
    V = ((df["iv_richness"].clip(-0.5, 1.0) + 0.5) / 1.5)
    L = df["liquidity_score"] / 100.0
    R = (1.0 - df["regret_prob"] / 0.40).clip(0, 1)
    return 100 * (0.30*A + 0.20*Y + 0.20*V + 0.15*L + 0.15*R)


def _compute_scores(df):
    """Add 'score' (within-ticker) and 'opp_score' (cross-ticker) columns."""
    n = len(df)
    if n == 0:
        return df

    def pct_rank(series):
        return series.rank(pct=True, method="average")

    A = pct_rank(df["cc_alpha"])                          # 25% — core metric
    Y = pct_rank(df["annualized_ret"])                       # 15% — yield
    V = pct_rank(df["iv_richness"].clip(lower=-1))        # 15% — IV richness
    L = df["liquidity_score"] / 100.0                     # 15% — liquidity (absolute)
    U = pct_rank(df["z_strike"])                          # 15% — upside room
    R = 1 - pct_rank(df["regret_prob"])                   # 15% — low regret risk

    df = df.copy()
    df["score"]     = 100 * (0.25*A + 0.15*Y + 0.15*V + 0.15*L + 0.15*U + 0.15*R)
    df["opp_score"] = _compute_opp_score(df)
    return df


# ── Core analyzer ─────────────────────────────────────────────────────────────

def analyze(ticker: str, avg_cost: float, shares: float):
    stock = yf.Ticker(ticker)

    current_price = _market_price(stock)
    if current_price is None:
        price_hist = _yf_retry(lambda: stock.history(period="2d"))
        if price_hist.empty:
            print(f"  [{ticker}] No price data — skipping.")
            return None
        current_price = float(price_hist["Close"].dropna().iloc[-1])

    hist = _yf_retry(lambda: stock.history(period="2y"))
    if hist.empty:
        week52_high    = current_price
        week52_high_dt = "n/a"
        vol_model      = {"hv20": None, "hv60": None, "hv120": None,
                          "hv_ewma": 0.40, "hv_forecast": 0.40, **__import__("covered_call_v3").drift_model([])}
        hv_rank        = None
    else:
        hist52 = hist.iloc[-252:] if len(hist) >= 252 else hist
        week52_high    = float(hist52["High"].max())
        week52_high_dt = hist52["High"].idxmax().strftime("%Y-%m-%d")
        vol_model      = compute_vol_model(hist)
        _ret = hist["Close"].pct_change().dropna()
        hv_rank = None
        if len(_ret) >= 42:
            rolling_hv     = _ret.rolling(21).std().dropna() * math.sqrt(252)
            current_21d_hv = float(rolling_hv.iloc[-1])
            hv_rank        = round(float((rolling_hv < current_21d_hv).mean() * 100), 1)

    hist_vol = vol_model["hv_forecast"]
    mu       = vol_model["mu"]
    try:
        q = float(stock.info.get("dividendYield") or 0.0)
    except Exception:
        q = 0.0
    gain_pct = (current_price - avg_cost) / avg_cost * 100
    already_at_target = current_price >= avg_cost * (1 + R_MIN)
    strike_floor      = avg_cost * (1 + R_MIN)   # kept for UI context

    today = today_eastern()

    try:
        all_options = _yf_retry(lambda: stock.options)
    except Exception:
        print(f"  [{ticker}] Could not fetch option expirations — skipping.")
        return None

    # ATM IV from nearest expiry
    atm_iv = None
    try:
        for _exp in all_options[:3]:
            _chain = stock.option_chain(_exp).calls
            _atm   = _chain.iloc[(_chain["strike"] - current_price).abs().argsort()[:1]]
            _iv    = float(_atm["impliedVolatility"].values[0])
            if _iv > 0.01:
                atm_iv = round(_iv * 100, 1)
                break
    except Exception:
        pass

    def _get_expirations(max_dte):
        min_exp = today + timedelta(days=MIN_DTE)
        max_exp = today + timedelta(days=max_dte)
        return [e for e in all_options
                if min_exp <= datetime.strptime(e, "%Y-%m-%d").date() <= max_exp]

    surface_points = []
    raw_quote_snapshot = {}
    grant_facts = {}
    # Unadjusted grant prices. Historical volatility continues using adjusted bars.
    try:
        bars = _yf_retry(lambda: stock.history(period="5d", auto_adjust=False))
        if len(bars) >= 2 and bars.index[-1].date() == today:
            prior, opening = float(bars.Close.iloc[-2]), float(bars.Open.iloc[-1])
            if all(math.isfinite(x) and x > 0 for x in (prior, opening)):
                grant_facts = dict(prior_close=prior, open=opening, listed_investor=True)
    except Exception:
        pass  # qualification remains explicitly unassessed

    def _build_rows(expirations, mid_mode):
        import pandas as pd
        rows = []
        for exp in expirations:
            exp_date = datetime.strptime(exp, "%Y-%m-%d").date()
            dte = (exp_date - today).days
            try:
                calls = _yf_retry(lambda: stock.option_chain(exp).calls)
            except Exception:
                continue

            T = dte / 365
            for _, raw in calls.iterrows():
                raw_strike=float(raw['strike'])
                raw_quote_snapshot[(exp,raw_strike)]=dict(expiration=exp,strike=raw_strike,dte=dte,
                    bid=float(raw.get('bid',0) or 0),ask=float(raw.get('ask',0) or 0),
                    impliedVolatility=float(raw.get('impliedVolatility',0) or 0),
                    openInterest=_safe_int(raw.get('openInterest',0)),volume=_safe_int(raw.get('volume',0)),
                    contract_symbol=raw.get('contractSymbol'),quote_timestamp=now_utc().isoformat(),
                    last_trade_timestamp=str(raw.get('lastTradeDate','')),raw_quote_only=True)

            if mid_mode == "live":
                calls = calls[calls["bid"] >= MIN_BID].copy()
                if calls.empty:
                    continue
                calls["mid"] = (calls["bid"] + calls["ask"]) / 2

            elif mid_mode == "ask_proxy":
                calls = calls[calls["ask"] >= MIN_BID * 2].copy()
                if calls.empty:
                    continue
                calls["mid"] = calls.apply(
                    lambda r: (r["bid"] + r["ask"]) / 2 if r["bid"] >= MIN_BID
                              else r["ask"] * 0.50, axis=1)

            elif mid_mode == "theoretical":
                def _eff_iv_bs(chain_iv):
                    iv = float(chain_iv) if chain_iv and float(chain_iv) > 0.01 else 0.0
                    return max(iv, hist_vol * 0.80)
                calls["bs_mid"] = calls.apply(
                    lambda r: bs_call_price(current_price, r["strike"], T,
                                            _eff_iv_bs(r["impliedVolatility"])), axis=1)
                calls = calls[calls["bs_mid"] >= MIN_BID].copy()
                if calls.empty:
                    continue
                calls["mid"] = calls["bs_mid"]

            if calls.empty:
                continue

            risk_for_exp = get_risk_events(stock, current_price, today, exp_date)
            # Surface neighbors include ATM/ITM calls even though entry is OTM-only.
            for _, point in calls.iterrows():
                raw_iv = float(point.get('impliedVolatility', 0) or 0)
                if raw_iv > .01:
                    surface_points.append(dict(expiration=exp, dte=dte, strike=float(point['strike']),
                        bid=float(point.get('bid',0) or 0), ask=float(point.get('ask',0) or 0),
                        impliedVolatility=raw_iv, delta=call_delta(current_price,float(point['strike']),T,raw_iv),
                        quote_timestamp=now_utc().isoformat(), iv_source='chain',risk_events=risk_for_exp))
            calls = calls[calls["strike"] >  current_price].copy()  # OTM only
            calls = calls[calls["strike"] <= current_price * MAX_STRIKE_MULTIPLIER].copy()
            # Calendar/earnings fetched once per expiry above.
            metrics = []
            for _, row in calls.iterrows():
                K   = float(row["strike"])
                bid = float(row.get("bid", 0) or 0)
                ask = float(row.get("ask", 0) or 0)
                mid = float(row["mid"])
                iv  = float(row.get("impliedVolatility", 0) or 0)
                oi  = _safe_int(row.get("openInterest", 0))
                vol = _safe_int(row.get("volume", 0))

                eff_iv    = iv if iv > 0.01 else hist_vol
                exec_prem = _exec_premium(bid, ask) if mid_mode != "theoretical" else mid

                passes    = _clears_profit_floor(K, exec_prem, avg_cost, current_price)

                delta_val = call_delta(current_price, K, T, eff_iv)
                gamma_val = call_gamma(current_price, K, T, eff_iv)
                itm_rn    = itm_prob_rn(current_price, K, T, eff_iv)
                itm_real  = itm_prob_real(current_price, K, T, eff_iv, mu, q)
                reg_p     = regret_prob(current_price, K, exec_prem, T, eff_iv, mu, q)
                up_lost   = expected_upside_lost(current_price, K, T, eff_iv, mu, q)
                cc_alpha  = exec_prem - up_lost
                exp_move  = current_price * eff_iv * math.sqrt(T)
                z_k       = (math.log(K / current_price) / (eff_iv * math.sqrt(T))
                             if eff_iv > 0 and T > 0 else 0.0)
                iv_rich   = (eff_iv / hist_vol - 1) if hist_vol > 0 else 0.0
                liq       = _liquidity_score(bid, ask, vol, oi)
                risk      = risk_for_exp

                metrics.append({
                    "expiration":        exp,
                    "contract_symbol": row.get("contractSymbol"),
                    "quote_timestamp": now_utc().isoformat(),
                    "quote_time_source": "CAPTURE_TIME_NOT_EXCHANGE",
                    "last_trade_timestamp": str(row.get("lastTradeDate", "")),
                    "iv_source": "chain" if iv > .01 else "historical_fallback",
                    "theta": -current_price * _norm_pdf(_bs_d1d2(current_price,K,T,eff_iv)[0]) * eff_iv / (2*math.sqrt(T)*365),
                    "vega": current_price * _norm_pdf(_bs_d1d2(current_price,K,T,eff_iv)[0]) * math.sqrt(T) / 100,
                    "strike":            K,
                    "dte":               dte,
                    "bid":               bid,
                    "ask":               ask,
                    "mid":               mid,
                    "exec_premium":      exec_prem,
                    "premium_pct":       exec_prem / current_price * 100,
                    "annualized_ret":    exec_prem / current_price * 100 * (365 / dte),
                    "profit_if_called":  (K + exec_prem - avg_cost) / avg_cost * 100,
                    "delta":             delta_val,
                    "gamma":             gamma_val,
                    "itm_prob_rn":       itm_rn,
                    "itm_prob_real":     itm_real,
                    "regret_prob":       reg_p,
                    "regret_threshold":  K + exec_prem,
                    "cc_alpha":          cc_alpha,
                    "cc_alpha_pct":      cc_alpha / current_price,
                    "upside_lost":       up_lost,
                    "expected_move":     exp_move,
                    "z_strike":          z_k,
                    "iv_richness":       iv_rich,
                    "liquidity_score":   liq,
                    "openInterest":      oi,
                    "volume":            vol,
                    "impliedVolatility": eff_iv,
                    "risk_events":       risk,
                    "has_avoid":         any(e["severity"] == "avoid"   for e in risk),
                    "has_caution":       any(e["severity"] == "caution" for e in risk),
                    "passes_floor":      passes,
                    "spread_width":      ask - bid,
                })

            if metrics:
                rows.append(pd.DataFrame(metrics))
        return rows

    # ── Tiered data collection ─────────────────────────────────────────────────
    exps      = _get_expirations(MAX_DTE)
    note      = None
    data_mode = "live"
    dte_extended = False

    rows = _build_rows(exps, "live") if exps else []

    if not rows and exps:
        rows = _build_rows(exps, "ask_proxy")
        if rows:
            data_mode = "ask_proxy"
            note = ("⚠️  No live bids — market may be closed or options illiquid. "
                    "Exec premiums estimated at 50% of ask. Verify before trading.")

    if not rows and exps:
        rows = _build_rows(exps, "theoretical")
        if rows:
            data_mode = "theoretical"
            note = ("⚠️  No market quotes (bid=ask=0). Premiums are Black-Scholes "
                    "estimates from IV — reference only. Verify when market opens.")

    if not rows:
        exps_ext = _get_expirations(MAX_DTE_EXTENDED)
        new_exps = [e for e in exps_ext if e not in exps]
        if new_exps:
            for mode in ("live", "ask_proxy", "theoretical"):
                rows = _build_rows(new_exps, mode)
                if rows:
                    data_mode    = mode
                    dte_extended = True
                    suffix = {"live": "", "ask_proxy": " Premiums at 50% of ask.",
                              "theoretical": " Premiums are BS estimates."}[mode]
                    note = (f"No contracts in standard 21–60 DTE window — "
                            f"showing 61–{MAX_DTE_EXTENDED} DTE.{suffix}")
                    break

    if not exps and not _get_expirations(MAX_DTE_EXTENDED):
        print(f"  [{ticker}] No expirations in {MIN_DTE}–{MAX_DTE_EXTENDED} DTE window.")
        return None

    if not rows:
        print(f"  [{ticker}] No option contracts found "
              f"(tried live, ask-proxy, and theoretical modes).")
        return None

    import pandas as pd
    all_calls = pd.concat(rows, ignore_index=True)
    all_calls = _compute_scores(all_calls)

    # Floor-passing contracts ranked by within-ticker score (shown in "All" view)
    recs_df  = all_calls[all_calls["passes_floor"]].sort_values(
                    "opp_score", ascending=False)
    # Floor-failing contracts (below-floor accordion in "All" view)
    floor_fail_df = all_calls[~all_calls["passes_floor"]].sort_values(
                    "score", ascending=False).head(10)
    # Tight-spread contracts ranked by cross-ticker OppScore (shown in "Tight" view)
    # Includes floor-failing contracts so the user sees what's available regardless
    tight_df = all_calls[all_calls["spread_width"] <= 0.25].sort_values(
                    "opp_score", ascending=False)

    if recs_df.empty:
        print(f"  [{ticker}] No contracts meet profit floor — "
              f"{len(tight_df)} tight-spread contract(s) available in filtered view.")

    # 0087: persist option quote snapshots for top 3 contracts + open positions
    try:
        import agent_db as _adb
        for _, _row in recs_df.head(3).iterrows():
            _bid  = float(_row.get("bid", 0) or 0)
            _ask  = float(_row.get("ask", 0) or 0)
            _iv   = float(_row.get("impliedVolatility", 0) or 0)
            _sp   = float(_row.get("spread_width", 0) or 0)
            _sp_pct = (_sp / _ask) if _ask > 0 else None
            _adb.upsert_option_quote_snapshot(
                ticker=ticker,
                strike=float(_row["strike"]),
                expiration=str(_row["expiration"]),
                iv=_iv if _iv > 0 else None,
                bid=_bid if _bid > 0 else None,
                ask=_ask if _ask > 0 else None,
                spread_pct=round(_sp_pct, 4) if _sp_pct is not None else None,
            )
    except Exception as _e:
        print(f"  [{ticker}] option snapshot write failed: {_e}")

    return {
        "all_calls":         all_calls,
        "surface_points": surface_points,
        "grant_facts": grant_facts,
        "strike_ladders": {exp: sorted(s for e,s in raw_quote_snapshot if e == exp)
                           for exp in {e for e,_ in raw_quote_snapshot}},
        "raw_rejected_quotes": [raw for key,raw in raw_quote_snapshot.items()
            if key not in {(r['expiration'],float(r['strike'])) for r in all_calls.to_dict('records')}],
        "snapshot_timestamp": now_utc().isoformat(),
        "dividend_yield": q,
        "regime": __import__("covered_call_v3").regime_model(hist["Close"].tolist() if not hist.empty else [], {}),
        "ticker":            ticker,
        "current_price":     current_price,
        "avg_cost":          avg_cost,
        "shares":            shares,
        "gain_pct":          gain_pct,
        "already_at_target": already_at_target,
        "strike_floor":      strike_floor,
        "week52_high":       week52_high,
        "week52_high_dt":    week52_high_dt,
        "recs":              recs_df,
        "floor_fail_recs":   floor_fail_df,
        "tight_recs":        tight_df,
        "data_mode":         data_mode,
        "dte_extended":      dte_extended,
        "note":              note,
        "hv_rank":           hv_rank,
        "atm_iv":            atm_iv,
        "vol_model":         vol_model,
        "mu":                mu,
    }


# ── Report printer ────────────────────────────────────────────────────────────

def print_report(r: dict) -> None:
    t     = r["ticker"]
    price = r["current_price"]
    cost  = r["avg_cost"]
    gain  = r["gain_pct"]
    floor = r["strike_floor"]
    w52   = r["week52_high"]
    w52d  = r["week52_high_dt"]
    mu    = r.get("mu", RISK_FREE_RATE)
    vm    = r.get("vol_model", {})

    print()
    print("=" * 76)
    print(f"  {t}  —  current ${price:.2f}  |  avg cost ${cost:.2f}  |  "
          f"gain {gain:+.1f}%  |  52w high ${w52:.2f} ({w52d})")

    hv_rank = r.get("hv_rank")
    atm_iv  = r.get("atm_iv")
    hv20    = vm.get("hv20")
    hv_fc   = vm.get("hv_forecast")
    if atm_iv and hv_fc:
        iv_rich_pct = (atm_iv / 100 / hv_fc - 1) * 100
        rich_label  = ("rich" if iv_rich_pct > 10 else
                       "fair" if iv_rich_pct > -5 else "cheap")
        print(f"  IV {atm_iv:.1f}%  |  HV20 {hv20*100:.1f}%  |  HV_fc {hv_fc*100:.1f}%  "
              f"|  IV richness {iv_rich_pct:+.1f}% ({rich_label})"
              + (f"  |  HV rank {hv_rank:.0f}th pct" if hv_rank is not None else ""))
    elif hv_rank is not None:
        print(f"  HV rank: {hv_rank:.0f}th percentile"
              + (f"  |  ATM IV: {atm_iv:.1f}%" if atm_iv else ""))

    print(f"  Drift (blended real-world μ): {mu*100:+.1f}%/yr  "
          f"|  Floor: K + exec_prem ≥ max(cost×{1+R_MIN:.2f}, price×{1+R_FORWARD:.2f})")
    print(f"  Best call competes against: DO NOTHING (cc_alpha=0)\n")

    print(f"  {'Expiry':<12} {'Strike':>7} {'DTE':>4} {'Bid':>5} {'Ask':>5} {'Exec':>5} "
          f"{'Prem%':>6} {'Ann%':>6} {'P/L':>6} {'Delta':>6} {'eITM%':>6} "
          f"{'Rgrt%':>6} {'CCα$':>6} {'Liq':>4} {'Scr':>4}")
    print("  " + "-" * 110)

    for _, row in r["recs"].iterrows():
        avoid_tag   = " 📵" if row.get("has_avoid")   else ""
        caution_tag = " ⚠️" if row.get("has_caution") else ""
        cc_alpha    = float(row.get("cc_alpha", 0))
        alpha_str   = f"{cc_alpha:+.2f}"
        print(
            f"  {row['expiration']:<12}"
            f"${row['strike']:>6.2f} "
            f"{int(row['dte']):>4}d"
            f" ${float(row['bid']):>4.2f}"
            f" ${float(row['ask']):>4.2f}"
            f" ${float(row.get('exec_premium', row['mid'])):>4.2f}"
            f" {float(row['premium_pct']):>5.1f}%"
            f" {float(row['annualized_ret']):>5.1f}%"
            f" {float(row['profit_if_called']):>+5.1f}%"
            f"  {float(row['delta'])*100:>4.1f}%"
            f"  {float(row.get('itm_prob_real', row['delta']))*100:>4.1f}%"
            f"  {float(row.get('regret_prob', 0))*100:>5.1f}%"
            f"  {alpha_str:>6}"
            f"  {int(row.get('liquidity_score', 0)):>3}"
            f" {float(row.get('score', 0)):>4.0f}"
            f"{avoid_tag}{caution_tag}"
        )
        for event in (row.get("risk_events") or []):
            print(f"    {event['label']}")

    # NO CALL comparison
    best_alpha = float(r["recs"].iloc[0].get("cc_alpha", 0)) if len(r["recs"]) else 0
    best_exp   = r["recs"].iloc[0].get("expected_move", None) if len(r["recs"]) else None
    if best_alpha < 0:
        print(f"\n  *** Best contract has cc_alpha={best_alpha:+.2f}  "
              f"→  DO NOTHING may be the better choice ***")
    print()


# ── Open position evaluator ───────────────────────────────────────────────────

# ── ManagementPolicyContext (0162) ───────────────────────────────────────────

@dataclass
class TaxFrictionDetail:
    """Structured result from _lot_tax_friction() (0169).

    Carries both the scalar used by gates and the per-lot breakdown for the dashboard.
    """
    total_friction: float
    reason: str
    available: bool = True   # False when lot data could not be fetched (0171)
    lot_schedule: list = _dc_field(default_factory=list)
    # Each lot_schedule entry: {purchase_date, allocated_shares, lt_date, friction_contribution}


@dataclass
class ManagementPolicyContext:
    """Pre-assembled inputs for evaluate_cc_management_state() — pure, no DB calls needed.

    The agent (_analyze_roll) assembles this from live sources before calling the engine.
    The dashboard path uses _build_mgmt_context_from_db() as a backward-compat shim.
    """
    ticker: str
    current_price: float
    strike: float
    dte: int
    delta: "float | None" = None
    remaining_extrinsic: "float | None" = None
    pct_captured: "float | None" = None
    has_avoid: bool = False
    risk_events: list = _dc_field(default_factory=list)
    contracts: int = 1

    # From cc_policy
    assignment_price_floor: "float | None" = None
    assignment_policy: dict = _dc_field(default_factory=dict)

    # Live portfolio state (from AgentContext.snapshot; None = not provided → gate skipped)
    current_weight_pct: "float | None" = None
    max_position_pct: "float | None" = None

    # Thesis state (pre-fetched; None = unavailable → conservative gate behaviour)
    conviction: "int | None" = None
    thesis_health: "float | None" = None

    # Tax friction (pre-computed by caller via _lot_tax_friction())
    assignment_tax_friction: float = 0.0
    tax_friction_reason: str = ""
    tax_friction_available: bool = True          # False → data error, fail closed (0171)
    tax_friction_detail: "TaxFrictionDetail | None" = None   # per-lot breakdown (0169)

    # Call expiry date — used to classify lots at disposal time, not today (0168)
    expiry_date: "date | None" = None


def _lot_tax_friction(
    ticker: str,
    assignment_price: float,            # = strike, not current market price (0157)
    shares_to_assign: int,              # contracts × 100 (0158)
    disposal_date: "date | None" = None,  # when assignment happens (0168); defaults to today
) -> "TaxFrictionDetail":
    """Compute avoidable tax cost using strike-based FIFO lot analysis (0157–0159, 0168–0171).

    Returns TaxFrictionDetail with total_friction, reason, availability flag, and per-lot
    schedule (0169). disposal_date should be the call's expiry so lots that cross the LT
    threshold before assignment are not mis-classified as short-term (0168).
    Empty lot list signals a data error — available=False so Gate 4 fails closed (0171).
    """
    from tax_utils import is_long_term as _is_lt, days_until_lt as _days_lt, lt_threshold as _lt_thresh
    try:
        import agent_db as _adb_tax
        fifo_result = _adb_tax.select_fifo_lots(ticker, shares_to_assign)
        fifo_lots = fifo_result["lots"]

        if not fifo_lots:
            return TaxFrictionDetail(total_friction=0.0, reason="no lots found", available=False)

        # 0176: incomplete lot coverage understates friction — treat as data error
        if not fifo_result["complete"]:
            covered = fifo_result["shares_selected"]
            return TaxFrictionDetail(
                total_friction=0.0,
                reason=f"incomplete lot coverage: {covered:.0f}/{shares_to_assign} shares in cost_lots",
                available=False,
            )

        disposal = disposal_date if disposal_date is not None else today_eastern()
        st_gain = 0.0
        soonest_lt_days: "int | None" = None
        lot_schedule: list = []

        for lot in fifo_lots:
            purchase_date = date.fromisoformat(lot["purchase_date"])
            allocated     = lot["allocated"]
            cost_ps       = lot["cost_per_share"]
            gain = allocated * (assignment_price - cost_ps)
            lt_date = _lt_thresh(purchase_date)
            is_lt = _is_lt(purchase_date, disposal)
            friction_contribution = 0.0

            if gain > 0 and not is_lt:
                st_gain += gain
                d = _days_lt(purchase_date, disposal)
                if soonest_lt_days is None or d < soonest_lt_days:
                    soonest_lt_days = d
                friction_contribution = gain * (TAX_ST_RATE - TAX_LT_RATE)

            lot_schedule.append({
                "purchase_date": lot["purchase_date"],
                "allocated_shares": allocated,
                "cost_per_share": cost_ps,          # 0178: needed for roll-expiry friction calc
                "lt_date": lt_date.isoformat(),
                "friction_contribution": round(friction_contribution, 2),
            })

        if st_gain <= 0 or soonest_lt_days is None:
            return TaxFrictionDetail(total_friction=0.0, reason="", available=True, lot_schedule=lot_schedule)

        avoidable_tax = st_gain * (TAX_ST_RATE - TAX_LT_RATE)
        if avoidable_tax < CC_ASSIGNMENT_TAX_FRICTION_THRESHOLD:
            return TaxFrictionDetail(total_friction=0.0, reason="", available=True, lot_schedule=lot_schedule)

        if soonest_lt_days > 90:
            return TaxFrictionDetail(total_friction=0.0, reason="", available=True, lot_schedule=lot_schedule)

        reason = (
            f"ST tax friction: ${avoidable_tax:,.0f} avoidable tax on ${st_gain:,.0f} "
            f"ST gain at strike; nearest LT crossover in {soonest_lt_days}d — roll to defer"
        )
        return TaxFrictionDetail(
            total_friction=avoidable_tax,
            reason=reason,
            available=True,
            lot_schedule=lot_schedule,
        )
    except Exception as exc:
        # 0175: any exception (DB failure, missing table, import error) must fail closed
        return TaxFrictionDetail(
            total_friction=0.0,
            reason=f"tax lot data unavailable: {type(exc).__name__}",
            available=False,
        )


def _check_assignment_eligible(ctx: "ManagementPolicyContext") -> "tuple[bool, str]":
    """Pure gate checks for ALLOW_ASSIGNMENT. All inputs come from ctx — no DB calls."""
    # Gate 1: ITM probability via delta proxy
    itm_threshold = 0.90 if ctx.has_avoid else 0.80
    if ctx.delta is None or ctx.delta < itm_threshold:
        return False, f"delta {(ctx.delta or 0):.2f} below ITM threshold {itm_threshold:.2f}"

    # Gate 2: minimal extrinsic remaining
    if ctx.remaining_extrinsic is not None and ctx.current_price > 0:
        ext_pct = ctx.remaining_extrinsic / ctx.current_price
        if ext_pct >= 0.01:
            return False, f"extrinsic {ctx.remaining_extrinsic:.2f} ({ext_pct:.1%}) still substantial"

    # Gate 3: acceptable assignment floor — compare STRIKE (0151), not current_price
    if ctx.assignment_price_floor is not None:
        if ctx.strike < ctx.assignment_price_floor:
            return False, (
                f"strike {ctx.strike:.2f} below acceptable assignment floor "
                f"{ctx.assignment_price_floor:.2f}"
            )

    # Gate 4: lot-specific tax friction (0157, 0158, 0171) — pre-computed by caller
    if not ctx.tax_friction_available:
        return False, "tax_data_unavailable: lot data missing, cannot assess friction"
    if ctx.assignment_tax_friction > 0 and ctx.tax_friction_reason:
        return False, ctx.tax_friction_reason

    # Gate 5: thesis/portfolio eligibility (0154) — pre-fetched by caller
    asgn_policy = ctx.assignment_policy or {}

    if asgn_policy.get("allowed") is False:
        return False, "assignment disabled by thesis policy"

    if asgn_policy.get("preserve_high_conviction", False):
        min_conv   = int(asgn_policy.get("min_conviction_to_preserve", 4))
        min_health = float(asgn_policy.get("min_thesis_health_for_preservation", 80))
        # 0161: fail-safe — unavailable thesis data → conservative (block assignment)
        if ctx.conviction is None or ctx.thesis_health is None:
            return False, "preserve_high_conviction: thesis health unavailable — deferring to ROLL"
        if ctx.conviction >= min_conv and ctx.thesis_health >= min_health:
            return False, (
                f"high-conviction healthy position (conviction={ctx.conviction}, "
                f"health={ctx.thesis_health:.1f}) — assignment would exit a deliberate hold"
            )

    if asgn_policy.get("only_if_overweight", False):
        # 0160/0170/0177: both values required; either missing → fail closed
        if ctx.current_weight_pct is None:
            return False, "weight_data_unavailable: cannot assess overweight status"
        if ctx.max_position_pct is None:
            return False, "max_position_pct_unavailable: cannot assess overweight status"
        if ctx.current_weight_pct <= ctx.max_position_pct:
            return False, (
                f"not overweight ({ctx.current_weight_pct:.1f}% vs "
                f"{ctx.max_position_pct:.1f}% max) — assignment would reduce below target"
            )

    return True, "assignment eligible: ITM probability sufficient, extrinsic near zero"


def _build_mgmt_context_from_db(
    ticker: str,
    current_price: float,
    strike: float,
    dte: int,
    *,
    delta=None,
    pct_captured=None,
    has_avoid: bool = False,
    remaining_extrinsic=None,
    risk_events=None,
    policy=None,
    contracts: int = 1,
    expiry: "str | None" = None,         # ISO date string; used as disposal_date (0168)
    live_price: "float | None" = None,   # override current_price with fresh quote (0172)
) -> "ManagementPolicyContext":
    """Backward-compat shim: assembles ManagementPolicyContext from DB for the dashboard path.

    The agent path skips this and assembles the context from live snapshot data instead.
    Pass expiry so tax friction uses the call's disposal date, not today (0168).
    Pass live_price to override the stale DB price with a fresh market quote (0172).
    """
    effective_price = live_price if live_price is not None else current_price
    _policy      = policy or {}
    asgn_policy  = _policy.get("assignment_policy") or {}
    price_floor  = _policy.get("acceptable_assignment_min_price")
    try:
        if price_floor is not None:
            price_floor = float(price_floor)
    except (TypeError, ValueError):
        price_floor = None

    # Parse expiry string to date for disposal_date (0168)
    _expiry_date: "date | None" = None
    if expiry:
        try:
            _expiry_date = date.fromisoformat(expiry)
        except (TypeError, ValueError):
            pass

    # Tax friction (0157, 0158, 0168, 0169, 0171)
    _tax_detail = _lot_tax_friction(ticker, strike, contracts * 100, disposal_date=_expiry_date)

    # Thesis fields (pre-fetch for gate 5 / 0161)
    conviction   = None
    thesis_health = None
    max_pct       = None
    try:
        import agent_db as _adb_ctx
        thesis = _adb_ctx.get_active_thesis(ticker)
        if thesis is not None:
            conviction = thesis.get("conviction")
            if conviction is not None:
                conviction = int(conviction)
            max_pct_raw = thesis.get("max_position_pct")
            max_pct = float(max_pct_raw) if max_pct_raw is not None else None
            pillars = thesis.get("pillars") or []
            scored  = [p for p in pillars if p.get("score") is not None]
            if scored:
                total_w = sum(p["importance"] for p in scored)
                if total_w > 0:
                    thesis_health = sum(p["importance"] * p["score"] for p in scored) / total_w
    except Exception:
        pass

    # Portfolio weight — 0184+0186: live numerator (cost_lots shares × effective_price);
    # live-ish denominator rebuilt from cost_lots × latest per-ticker price (live for
    # current ticker, EOD for others). Falls back to portfolio_day.total_value when
    # cost_lots is empty.
    current_weight_pct = None
    try:
        import agent_db as _adb_w
        conn_w = _adb_w._connect()
        try:
            # 0186: rebuild denominator from cost_lots × per-ticker price
            ticker_rows = conn_w.execute(
                "SELECT DISTINCT ticker FROM cost_lots"
            ).fetchall()
            port_total = 0.0
            for _tr in ticker_rows:
                _t = _tr["ticker"]
                _sh = conn_w.execute(
                    "SELECT SUM(shares) AS s FROM cost_lots WHERE ticker=?", (_t,)
                ).fetchone()
                if not _sh or not _sh["s"]:
                    continue
                if _t == ticker:
                    port_total += float(_sh["s"]) * effective_price
                else:
                    _pr = conn_w.execute(
                        "SELECT price FROM holding_day WHERE ticker=? ORDER BY day DESC LIMIT 1",
                        (_t,),
                    ).fetchone()
                    if _pr and _pr["price"]:
                        port_total += float(_sh["s"]) * float(_pr["price"])

            if port_total <= 0:
                # Fallback: portfolio_day snapshot
                _pt_row = conn_w.execute(
                    "SELECT total_value FROM portfolio_day ORDER BY day DESC LIMIT 1"
                ).fetchone()
                if _pt_row and _pt_row["total_value"]:
                    port_total = float(_pt_row["total_value"])

            if port_total > 0:
                shares_row = conn_w.execute(
                    "SELECT SUM(shares) AS total_shares FROM cost_lots WHERE ticker=?",
                    (ticker,),
                ).fetchone()
                if shares_row and shares_row["total_shares"]:
                    live_value = float(shares_row["total_shares"]) * effective_price
                    current_weight_pct = live_value / port_total * 100
                else:
                    hold_row = conn_w.execute(
                        "SELECT value FROM holding_day WHERE ticker=? ORDER BY day DESC LIMIT 1",
                        (ticker,),
                    ).fetchone()
                    if hold_row:
                        current_weight_pct = float(hold_row["value"]) / port_total * 100
        finally:
            conn_w.close()
    except Exception:
        pass

    return ManagementPolicyContext(
        ticker=ticker,
        current_price=effective_price,
        strike=strike,
        dte=dte,
        delta=delta,
        remaining_extrinsic=remaining_extrinsic,
        pct_captured=pct_captured,
        has_avoid=has_avoid,
        risk_events=risk_events or [],
        contracts=contracts,
        assignment_price_floor=price_floor,
        assignment_policy=asgn_policy,
        current_weight_pct=current_weight_pct,
        max_position_pct=max_pct,
        conviction=conviction,
        thesis_health=thesis_health,
        assignment_tax_friction=_tax_detail.total_friction,
        tax_friction_reason=_tax_detail.reason,
        tax_friction_available=_tax_detail.available,
        tax_friction_detail=_tax_detail,
        expiry_date=_expiry_date,
    )


def evaluate_cc_management_state(ctx: "ManagementPolicyContext") -> "tuple[str, str]":
    """Single canonical CC management decision function — pure, no DB calls (0152, 0162).

    Returns (action, reason) where action is one of:
      BUY_TO_CLOSE | ALLOW_ASSIGNMENT | ROLL_OUT | ROLL_UP_AND_OUT | ROLL_UP | HOLD_CALL

    Both the agent (_analyze_roll) and the dashboard (evaluate_open_position) route
    through here so advice is always consistent regardless of call path.
    """
    is_itm     = ctx.current_price >= ctx.strike
    near_money = ctx.current_price >= ctx.strike * 0.97
    cap        = ctx.pct_captured or 0.0

    # Step 1: premium mostly captured → close
    if cap >= 80:
        return "BUY_TO_CLOSE", f"{cap:.0f}% premium captured — cost to close is minimal, redeploy"

    # Step 2: assignment eligibility
    _assign_ok, _assign_reason = _check_assignment_eligible(ctx)
    if _assign_ok:
        return "ALLOW_ASSIGNMENT", _assign_reason

    # Step 3: risk event → roll past it
    if ctx.has_avoid:
        label = next(
            (e["label"] for e in ctx.risk_events if e["severity"] == "avoid"),
            "risk event",
        )
        return "ROLL_OUT", f"Risk event approaching — extend past: {label.replace('📵 AVOID — ', '')}"

    # Step 4: expires worthless very soon → hold
    if ctx.dte is not None and ctx.dte <= 7 and not is_itm:
        return "HOLD_CALL", f"Expires worthless in {ctx.dte} days — hold"

    # Step 5: deep ITM (delta ≥ 0.70) near expiry → roll up and out
    if ctx.delta is not None and ctx.delta >= 0.70 and ctx.dte is not None and ctx.dte <= 21:
        return "ROLL_UP_AND_OUT", (
            f"Deep ITM (delta {ctx.delta:.2f}) with {ctx.dte}d left — roll up and out"
        )

    # Step 6: any ITM/near-money → defensive roll up and out
    if is_itm or near_money:
        return "ROLL_UP_AND_OUT", (
            f"Stock ${ctx.current_price:.2f} {'above' if is_itm else 'within 3% of'} "
            f"strike ${ctx.strike:.2f} — roll up and out"
        )

    # Step 7: elevated delta → raise strike
    if ctx.delta is not None and ctx.delta >= 0.30:
        return "ROLL_UP", f"Delta {ctx.delta:.2f} elevated — raise strike to reduce assignment risk"

    return "HOLD_CALL", "Position well OTM — let theta decay work"


def evaluate_cc_roll_chain(
    ctx: "ManagementPolicyContext",
    candidate_contexts: "list[ManagementPolicyContext]",
    max_hops: int = 3,
) -> "list[tuple[str, str, ManagementPolicyContext]]":
    """Resolve a multi-hop roll chain — pure, no DB calls (0173).

    Starting from ctx, evaluates each subsequent candidate context until an
    ALLOW_ASSIGNMENT or non-ROLL action is reached, or max_hops is exhausted.
    The caller must pre-assemble candidate_contexts (one per potential roll target)
    so this function stays pure.

    Returns a list of (action, reason, ctx) for each hop evaluated, including
    the initial position. The final entry is the terminal action.
    """
    _roll_prefixes = ("ROLL_OUT", "ROLL_UP_AND_OUT", "ROLL_UP")
    chain: list = []
    current = ctx
    for i, candidate in enumerate(candidate_contexts):
        if i >= max_hops:
            break
        action, reason = evaluate_cc_management_state(current)
        chain.append((action, reason, current))
        if not any(action.startswith(p) for p in _roll_prefixes):
            return chain
        current = candidate
    # Evaluate terminal hop
    action, reason = evaluate_cc_management_state(current)
    chain.append((action, reason, current))
    return chain


def _remaining_call_alpha(
    current_price: float,
    existing_strike: float,
    existing_expiry_date,
    sigma: float,
    mu: float,
    *, as_of=None,
) -> float:
    """Expected alpha of the existing short call from today to its expiry.

    existing_alpha = existing_call_mark - E[max(S_T - K_old, 0)]
    Returns the expected payoff (caller computes: mark - return value = existing_alpha).
    Negative existing_alpha (deep ITM: expected payoff > mark) makes rolling more attractive
    because the existing call is a growing liability, not a retained asset.
    """
    T_old = max((existing_expiry_date - (as_of or today_eastern())).days, 0) / 365
    if T_old <= 0:
        return max(0.0, current_price - existing_strike)
    return expected_upside_lost(current_price, existing_strike, T_old, sigma, mu)


def _friction_at_expiry(
    lot_schedule: "list[dict]",
    assignment_price: float,
    candidate_expiry: "date",
) -> float:
    """Return avoidable tax dollars if assignment occurs at candidate_expiry (0178).

    Uses lot_schedule entries produced by _lot_tax_friction() — requires cost_per_share
    to be present in each entry (added in 0178). Returns 0.0 on missing data.
    """
    from tax_utils import is_long_term as _is_lt
    st_gain = 0.0
    for entry in lot_schedule:
        try:
            purchase_date = date.fromisoformat(entry["purchase_date"])
            allocated     = float(entry["allocated_shares"])
            cost_ps       = float(entry["cost_per_share"])
            gain = allocated * (assignment_price - cost_ps)
            if gain > 0 and not _is_lt(purchase_date, candidate_expiry):
                st_gain += gain
        except (KeyError, ValueError):
            continue
    return st_gain * (TAX_ST_RATE - TAX_LT_RATE)


def _suggest_next_call(
    stock,
    min_strike: float,
    current_price: float,
    *,
    hv_forecast: float = 0.30,
    mu: float = RISK_FREE_RATE,
    existing_call_mark: float = 0.0,
    roll_type: str | None = None,
    risk_event_date=None,
    existing_expiry_date=None,
    existing_strike: float | None = None,
    lot_schedule: "list[dict] | None" = None,   # 0179: per-lot friction schedule
    current_tax_friction: float = 0.0,          # 0179: friction at current expiry
    assignment_price: "float | None" = None,    # 0179: strike used for tax gain calc
    as_of=None,                              # explicit replay date; live default unchanged
    quote_collector=None,                     # observe quotes already fetched; no extra requests
) -> dict | None:
    """Suggest the best replacement contract, ranked by incremental roll alpha.

    incremental_roll_alpha = (new_cc_alpha - existing_alpha) / nav
    where existing_alpha = existing_call_mark - E[max(S_T-K_old, 0)] under real-world drift.
    When the existing call is deep ITM (expected payoff > mark), existing_alpha is negative
    and rolling becomes more attractive — the formula correctly handles this.

    Hard eligibility per roll_type:
      ROLL_OUT        : candidate expiry must be > risk_event_date (or > existing_expiry)
      ROLL_UP         : candidate expiry must be within ±14 days of existing_expiry;
                        candidate strike must be strictly > existing_strike (0156)
      ROLL_UP_AND_OUT : candidate expiry must be strictly > existing_expiry;
                        candidate strike must be strictly > existing_strike (0156)
    Contracts failing the hard rule are excluded entirely (not just penalised).
    When roll_type is None a generic 14-75 DTE window is used.
    """
    today = as_of or today_eastern()
    nav   = current_price - existing_call_mark
    best  = None
    try:
        expirations = _yf_retry(lambda: stock.options)
        for exp in expirations:
            exp_date      = datetime.strptime(exp, "%Y-%m-%d").date()
            dte_candidate = (exp_date - today).days

            # ── Hard eligibility by roll type ────────────────────────────────
            if roll_type == "ROLL_OUT":
                # Must clear past both the risk event AND the existing expiry
                floors = [x for x in [risk_event_date, existing_expiry_date] if x is not None]
                floor = max(floors) if floors else None
                if floor and exp_date <= floor:
                    continue
                if dte_candidate < 7:
                    continue
            elif roll_type == "ROLL_UP" and existing_expiry_date:
                if abs((exp_date - existing_expiry_date).days) > 14:
                    continue  # must stay in same expiry cycle
            elif roll_type == "ROLL_UP_AND_OUT":
                if existing_expiry_date and exp_date <= existing_expiry_date:
                    continue  # must push out expiry
                if dte_candidate < 7:
                    continue
            else:
                if dte_candidate < 14 or dte_candidate > 75:
                    continue

            if dte_candidate > 180:  # cap at ~6 months regardless of roll type
                continue

            try:
                calls = _yf_retry(lambda: stock.option_chain(exp).calls)
                if quote_collector is not None:_capture_quote_rows(calls,exp,quote_collector)
                calls = calls[calls["strike"] >= min_strike]
                calls = calls[(calls["bid"] > 0) & (calls["ask"] > 0)]
                if calls.empty:
                    continue
                for _, row in calls.iterrows():
                    s   = float(row["strike"])
                    # Exclude legacy pre-split contracts (inflated IV distorts delta/alpha)
                    if s > current_price * MAX_STRIKE_MULTIPLIER:
                        continue
                    # 0156: ROLL_UP and ROLL_UP_AND_OUT must move to a strictly higher strike
                    if roll_type in ("ROLL_UP", "ROLL_UP_AND_OUT") and existing_strike is not None:
                        if s <= existing_strike:
                            continue
                    bid = float(row["bid"])
                    ask = float(row["ask"])
                    iv  = float(row.get("impliedVolatility", 0) or 0)
                    d   = None
                    if iv > 0.01 and dte_candidate > 0:
                        d = call_delta(current_price, s, dte_candidate / 365, iv)
                    if d is None or not (0.15 <= d <= 0.40):
                        continue
                    exec_prem = _exec_premium(bid, ask)
                    if exec_prem < 0.20:
                        continue

                    # ── Incremental roll alpha ────────────────────────────────
                    T        = dte_candidate / 365
                    sigma    = iv if iv > 0.01 else hv_forecast
                    up_lost  = expected_upside_lost(current_price, s, T, sigma, mu, 0.0)
                    cc_alpha = exec_prem - up_lost
                    # Don't hard-gate on cc_alpha > 0 — when all roll candidates have
                    # negative alpha (high-IV environment), we still need to suggest the
                    # least-bad option. The score function picks the best available.

                    # 0153: compare vs remaining expected alpha of existing call, not just its mark.
                    # existing_alpha = mark - E[max(S_T-K_old,0)]; negative when deep ITM (liability).
                    if existing_strike is not None and existing_expiry_date is not None:
                        _old_exp_payoff = _remaining_call_alpha(
                            current_price, existing_strike, existing_expiry_date, sigma, mu, **({"as_of": as_of} if as_of is not None else {})
                        )
                        _existing_alpha = existing_call_mark - _old_exp_payoff
                    else:
                        _existing_alpha = existing_call_mark
                    # 0181: use candidate strike s (not existing assignment_price) for friction calc
                    # 0182: normalize tax benefit to per-share prob-weighted units, add to score
                    # 0187: use real-world ITM probability instead of risk-neutral delta
                    tax_benefit = 0.0
                    tax_component = 0.0
                    if lot_schedule:
                        roll_friction = _friction_at_expiry(lot_schedule, s, exp_date)  # 0181: s not assignment_price
                        tax_benefit = max(0.0, current_tax_friction - roll_friction)
                        if tax_benefit > 0.0 and nav > 0.01:
                            total_shares = sum(float(e.get("allocated_shares", 0)) for e in lot_schedule) or 1.0
                            tax_benefit_per_share = tax_benefit / total_shares
                            rw_prob = itm_prob_real(current_price, s, T, sigma, mu)  # 0187: real-world measure
                            tax_component = tax_benefit_per_share * rw_prob / nav

                    score = (cc_alpha - _existing_alpha) / nav + tax_component if nav > 0.01 else cc_alpha - _existing_alpha

                    if best is None or score > best["_score"]:
                        best = {
                            "expiry":              exp,
                            "strike":              round(s, 2),
                            "dte":                 dte_candidate,
                            "mid":                 round((bid + ask) / 2, 2),
                            "exec":                round(exec_prem, 2),
                            "delta":               round(d, 3),
                            "premium_pct":         round(exec_prem / current_price * 100, 2),
                            "cc_alpha":            round(cc_alpha, 3),
                            "tax_benefit_at_expiry": round(tax_benefit, 2),
                            "_score":              score,
                        }
            except Exception:
                continue
    except Exception:
        pass
    if best:
        best.pop("_score", None)
    return best


def _capture_quote_rows(frame,expiration,collector):
    """Observation of already-fetched quotes; invalid rows remain unusable."""
    observed=now_utc().isoformat()
    for _,raw in frame.iterrows():
        try:
            values={key:float(raw.get(key,0) or 0) for key in ('strike','bid','ask','impliedVolatility')}
            if all(math.isfinite(v) for v in values.values()):
                collector.append(dict(values,expiration=expiration,observed_at=observed,available_at=observed))
        except (TypeError,ValueError):continue


def evaluate_open_position(ticker: str, strike: float, expiry: str,
                            original_premium: float, current_mark,
                            contracts: int = 1) -> dict:
    """
    Evaluate an open covered call using economic comparisons rather than
    rule-based priority ladders.
    Returns metrics + recommendation: 'hold' | 'roll' | 'buy_back'.
    Pass contracts so tax friction is computed for the actual position size (0174).
    """
    stock = yf.Ticker(ticker)

    live_price = _market_price(stock)
    if live_price is None:
        price_hist = _yf_retry(lambda: stock.history(period="2d"))
        if price_hist.empty:
            raise ValueError(f"No price data for {ticker}")
        live_price = float(price_hist["Close"].dropna().iloc[-1])
    current_price = live_price
    _observed_underlying_at=now_utc().isoformat()
    _captured_options=[]

    today    = today_eastern()
    exp_date = datetime.strptime(expiry, "%Y-%m-%d").date()
    dte      = (exp_date - today).days

    # Vol model for incremental roll alpha scoring in _suggest_next_call
    hv_forecast = 0.30
    mu_drift    = RISK_FREE_RATE
    try:
        _hist_full = _yf_retry(lambda: stock.history(period="1y"))
        if not _hist_full.empty:
            _vm      = compute_vol_model(_hist_full)
            hv_forecast = _vm.get("hv_forecast", 0.30)
            mu_drift    = _vm.get("mu", RISK_FREE_RATE)
    except Exception:
        pass

    delta     = None
    gamma     = None
    live_mark = current_mark
    try:
        chain = _yf_retry(lambda: stock.option_chain(expiry).calls)
        _capture_quote_rows(chain,expiry,_captured_options)
        exact = chain[abs(chain["strike"] - strike) < 0.01]
        row   = exact if not exact.empty else chain.iloc[(chain["strike"] - strike).abs().argsort()[:1]]
        if not row.empty:
            bid = float(row["bid"].values[0])
            ask = float(row["ask"].values[0])
            if bid > 0 or ask > 0:
                live_mark = (bid + ask) / 2
            iv = float(row["impliedVolatility"].values[0])
            if iv > 0.01 and dte > 0:
                T     = dte / 365
                delta = call_delta(current_price, strike, T, iv)
                gamma = call_gamma(current_price, strike, T, iv)
    except Exception:
        pass

    risk_events = get_risk_events(stock, current_price, today, exp_date, strike, live_mark)
    _events_known_at=now_utc().isoformat()
    has_avoid   = any(e["severity"] == "avoid" for e in risk_events)

    # Earliest avoid-event date (used as ROLL_OUT expiry floor)
    _risk_event_date = None
    for _e in risk_events:
        if _e.get("severity") == "avoid":
            try:
                _risk_event_date = datetime.strptime(_e["date"], "%Y-%m-%d").date()
                break
            except Exception:
                pass

    pct_captured = None
    if live_mark is not None and original_premium > 0:
        pct_captured = max(0.0, (original_premium - live_mark) / original_premium * 100)

    # Extrinsic value remaining — only this portion has time-decay value.
    # Intrinsic (S - K for ITM calls) contributes nothing to decay-based yield.
    remaining_intrinsic     = max(current_price - strike, 0.0)
    remaining_extrinsic     = max(live_mark - remaining_intrinsic, 0.0) if live_mark is not None else None
    remaining_extrinsic_yield     = (remaining_extrinsic / current_price * 100
                                     if remaining_extrinsic is not None and current_price > 0
                                     else None)
    remaining_extrinsic_ann_yield = (remaining_extrinsic_yield * 365 / dte
                                     if remaining_extrinsic_yield is not None and dte > 0
                                     else None)

    # 0174: load per-ticker CC policy so dashboard applies same assignment gates as agent
    _policy: dict = {}
    try:
        import json as _json
        import agent_db as _adb_dash
        _conn_p = _adb_dash._connect()
        try:
            _prow = _conn_p.execute(
                "SELECT cc_policy FROM investment_theses "
                "WHERE ticker=? AND UPPER(status)='ACTIVE' ORDER BY version DESC LIMIT 1",
                (ticker,),
            ).fetchone()
            _active_count = _conn_p.execute("SELECT COUNT(*) FROM investment_theses WHERE ticker=? AND UPPER(status)='ACTIVE'", (ticker,)).fetchone()[0]
            if _active_count > 1:
                _policy = {'strategy':'NONE','assignment_policy':{'allowed':False}}
            elif _prow and _prow["cc_policy"]:
                _policy = _json.loads(_prow["cc_policy"])
        finally:
            _conn_p.close()
    except Exception:
        pass

    # 0152/0162/0174: build context from DB — now passes expiry, contracts, and policy
    _mgmt_ctx = _build_mgmt_context_from_db(
        ticker=ticker,
        current_price=current_price,
        strike=strike,
        dte=dte,
        delta=delta,
        pct_captured=pct_captured,
        has_avoid=has_avoid,
        remaining_extrinsic=remaining_extrinsic,
        risk_events=risk_events,
        policy=_policy,
        contracts=contracts,
        expiry=expiry,
    )
    action, reason = evaluate_cc_management_state(_mgmt_ctx)

    # 0178/0179: extract lot schedule for tax-benefit roll ranking
    _lot_sched = (
        _mgmt_ctx.tax_friction_detail.lot_schedule
        if _mgmt_ctx.tax_friction_detail else []
    )
    _current_friction = _mgmt_ctx.assignment_tax_friction

    _ROLL_ACTIONS = {"ROLL_OUT", "ROLL_UP", "ROLL_UP_AND_OUT"}
    next_contract = None
    _existing_mark = live_mark if live_mark is not None else 0.0
    if action in _ROLL_ACTIONS:
        if action == "ROLL_OUT":
            next_contract = _suggest_next_call(
                stock, current_price * 1.03, current_price,
                hv_forecast=hv_forecast,
                mu=mu_drift,
                existing_call_mark=_existing_mark,
                roll_type="ROLL_OUT",
                risk_event_date=_risk_event_date,
                existing_expiry_date=exp_date,
                existing_strike=strike,
                lot_schedule=_lot_sched,
                current_tax_friction=_current_friction,
                assignment_price=strike,
                quote_collector=_captured_options,
            )
        else:
            min_s = max(strike, current_price * 1.01)
            next_contract = _suggest_next_call(
                stock, min_s, current_price,
                hv_forecast=hv_forecast,
                mu=mu_drift,
                existing_call_mark=_existing_mark,
                roll_type=action,
                existing_expiry_date=exp_date,
                existing_strike=strike,
                lot_schedule=_lot_sched,
                current_tax_friction=_current_friction,
                assignment_price=strike,
                quote_collector=_captured_options,
            )
    elif action == "BUY_TO_CLOSE":
        # Suggest a fresh replacement call after closing
        next_contract = _suggest_next_call(
            stock, current_price * 1.03, current_price,
            hv_forecast=hv_forecast,
            mu=mu_drift,
            existing_call_mark=_existing_mark,
            quote_collector=_captured_options,
        )

    _snapshot_available_at=now_utc().isoformat()
    return {
        "management_market_snapshot":dict(ticker=ticker,spot=round(current_price,2),
            underlying_timestamp=_observed_underlying_at,captured_at=_observed_underlying_at,
            available_at=_snapshot_available_at,options=_captured_options,
            hv_forecast=hv_forecast,mu_center=mu_drift,forecast_available_at=_snapshot_available_at,
            events=[dict(e,known_at=_events_known_at) for e in risk_events],
            coverage_verified=bool(_captured_options),quote_timing_verified=True,
            provider_quote_timestamp_verified=False,quote_time_source='CAPTURE_TIME_NOT_EXCHANGE'),
        "current_price":              round(current_price, 2),
        "current_mark":               round(live_mark, 2) if live_mark is not None else None,
        "delta":                      round(delta, 3) if delta is not None else None,
        "gamma":                      round(gamma, 4) if gamma is not None else None,
        "dte":                        dte,
        "pct_captured":               round(pct_captured, 1) if pct_captured is not None else None,
        "remaining_extrinsic":        round(remaining_extrinsic, 2) if remaining_extrinsic is not None else None,
        "remaining_extrinsic_yield":  round(remaining_extrinsic_yield, 2) if remaining_extrinsic_yield is not None else None,
        "remaining_extrinsic_ann_yield": round(remaining_extrinsic_ann_yield, 1) if remaining_extrinsic_ann_yield is not None else None,
        "risk_events":                risk_events,
        "has_avoid":                  has_avoid,
        "recommendation":             action,   # 0152: canonical action string
        "reason":                     reason,
        "next_contract":              next_contract,
    }


# ── Ollama AI context builder ─────────────────────────────────────────────────

def ai_context(ticker, result, shares, layer):
    contracts_available = int(shares // 100)
    vm    = result.get("vol_model", {})
    mu    = result.get("mu", RISK_FREE_RATE)
    hv_fc = vm.get("hv_forecast", 0)
    hv20  = vm.get("hv20")
    hv60  = vm.get("hv60")
    hv_rank = result.get("hv_rank")
    atm_iv  = result.get("atm_iv")
    price   = result["current_price"]
    cost    = result["avg_cost"]

    # Pre-translate volatility context into plain English
    if atm_iv is not None and hv_fc > 0:
        iv_rich_pct = (atm_iv / 100 / hv_fc - 1) * 100
        if iv_rich_pct > 10:
            vol_env = f"options are pricing in {atm_iv:.1f}% volatility but the stock has only been moving at {hv_fc*100:.1f}% — options are expensive right now, which favors selling"
        elif iv_rich_pct < -10:
            vol_env = f"options are pricing in {atm_iv:.1f}% volatility but the stock has been moving at {hv_fc*100:.1f}% — options are cheap, sellers are getting squeezed"
        else:
            vol_env = f"options are priced at {atm_iv:.1f}% implied volatility, roughly in line with the stock's recent {hv_fc*100:.1f}% realized movement — fair premium environment"
    elif hv_fc > 0:
        vol_env = f"stock has been moving at about {hv_fc*100:.1f}% annualized volatility"
        if hv20 and hv60:
            vol_env += f" (20-day: {hv20*100:.1f}%, 60-day: {hv60*100:.1f}%)"
    else:
        vol_env = "volatility data unavailable"

    if hv_rank is not None:
        if hv_rank >= 70:
            vol_env += f"; volatility is at the {hv_rank:.0f}th percentile of its 1-year range — an elevated reading, historically a good time to sell premium"
        elif hv_rank <= 30:
            vol_env += f"; volatility is at the {hv_rank:.0f}th percentile of its 1-year range — compressed, premiums are thin"
        else:
            vol_env += f"; volatility is at the {hv_rank:.0f}th percentile of its 1-year range — moderate"

    layer_desc = {1: "core long-term hold", 2: "growth/compounder", 3: "speculative/trading"}.get(layer, f"layer {layer}")

    lines = [
        "You are a knowledgeable friend helping an investor decide whether to sell a covered call. "
        "Write in plain, conversational English — no Greek letters, no math symbols, no jargon. "
        "Translate every concept into real-money terms. "
        "'There is a 20% chance the stock closes above the strike' not 'eITM 0.20'. "
        "Every sentence must include specific dollar amounts or percentages from the data below. "
        "CRITICAL — option contract math: 1 contract = 100 shares. "
        "The 'income per contract' figure below is already the TOTAL cash collected (exec_price × 100). "
        "Never multiply it by 100 again. Never say 'or $X for 100 shares' after stating the contract income — "
        "the contract income IS the income for 100 shares. "
        "Respond with ONLY a JSON object — no markdown fences, no text outside the braces.\n",

        f"STOCK: {ticker} at ${price:.2f} | you own {shares:.0f} shares (avg cost ${cost:.2f}, "
        f"{result['gain_pct']:+.1f}% unrealized gain) | can sell {contracts_available} contract(s)",
        f"This is a {layer_desc}. 52-week high: ${result['week52_high']:.2f} ({result.get('week52_high_dt','')}).",
        f"Minimum acceptable strike: ${result['strike_floor']:.2f} (combined strike + premium must cover your cost with a small buffer).",
        f"",
        f"MARKET CONDITIONS: {vol_env}.",
        f"Stock's estimated trend: {mu*100:+.1f}%/yr (blended from recent price history).",
        f"",
    ]

    if result.get("note"):
        lines.append(f"NOTE: {result['note']}")
        lines.append("")

    lines.append("TOP OPTION CONTRACTS to consider (pre-filtered and ranked by our scoring system):")
    for i, (_, row) in enumerate(result["recs"].head(3).iterrows()):
        exec_p      = float(row.get("exec_premium", row["mid"]))
        spread      = float(row["ask"]) - float(row["bid"])
        itm_pct     = float(row.get("itm_prob_real", 0)) * 100
        regret_pct  = float(row.get("regret_prob", 0)) * 100
        regret_k    = float(row["strike"]) + exec_p
        alpha       = float(row.get("cc_alpha", 0))
        exp_move    = float(row.get("expected_move", 0))
        liq         = int(row.get("liquidity_score", 0))
        ann         = float(row["annualized_ret"])
        income_per_contract = exec_p * 100

        flags = []
        for e in (row.get("risk_events") or []):
            if e["type"] == "earnings":
                flags.append("earnings report falls within this window")
            elif e["type"] == "ex_div":
                flags.append(f"ex-dividend date in window ({e['severity']} risk of early assignment)")
        if spread > exec_p * 0.30:
            flags.append(f"wide bid-ask spread (${spread:.2f}) — use a limit order")
        if liq < 40:
            flags.append(f"thin liquidity (score {liq}/100) — be patient filling this")

        alpha_desc = (f"selling nets you ${alpha:+.2f}/share more than the expected cost of capping your upside"
                      if alpha > 0
                      else f"${abs(alpha):.2f}/share of upside you'd be giving up exceeds the premium")

        lines.append(
            f"\n  Contract #{i+1}: Sell the {row['expiration']} ${float(row['strike']):.2f} call — {int(row['dte'])} days out"
            f"\n    Collect: ${income_per_contract:.0f} total per contract (${exec_p:.2f}/share × 100 shares) — {ann:.1f}%/yr annualized"
            f"\n    Chance stock closes above strike and you get called away: ~{itm_pct:.0f}%"
            f"\n    Chance this trade leaves you worse off than just holding: ~{regret_pct:.0f}% (stock would need to close above ${regret_k:.2f})"
            f"\n    Net edge vs just holding: {alpha_desc}"
            f"\n    Expected stock move over this window: ~${exp_move:.2f}"
            f"\n    Bid ${float(row['bid']):.2f} / Ask ${float(row['ask']):.2f} — expected fill ~${exec_p:.2f} | Liquidity: {liq}/100"
            + (f"\n    FLAGS: {'; '.join(flags)}" if flags else "")
        )

    lines.append(f"""

Respond with ONLY this JSON (no markdown, no text outside the braces).
Write every field in plain English as if explaining to a smart friend — no Greek symbols, no math notation:
{{
  "recommendation": {{
    "rank": 1,
    "strike": 0.00,
    "expiration": "YYYY-MM-DD",
    "summary": "One or two sentences: which contract you'd pick and the single most important reason why, in plain dollars and cents."
  }},
  "the_trade": "Explain exactly what the investor is agreeing to: what they collect (state the total contract income once — do NOT re-multiply by 100), what they're giving up, and what has to happen for this to work out well. 2-3 sentences.",
  "market_conditions": "Is this a good or bad time to be selling options on this stock right now? Explain in terms of what the market is paying and whether that's generous or stingy. 2 sentences.",
  "what_could_go_wrong": "What is the scenario where this trade leaves the investor worse off than just holding? Give the exact stock price that flips the outcome, and your honest read on how likely that is. 2-3 sentences.",
  "risks": [
    "One specific, plain-English risk with a dollar amount or percentage",
    "A second specific risk with a dollar amount or percentage"
  ],
  "what_to_watch": "What should the investor monitor during the trade? When should they consider buying back the option early or rolling to a new strike? Give a specific price level or time trigger. 2-3 sentences."
}}""")
    return "\n".join(lines)


# ── main ──────────────────────────────────────────────────────────────────────

def main():
    holdings = load_holdings()
    tickers  = [t.upper() for t in sys.argv[1:]] or list(holdings.keys())

    print(f"\nCovered Call Recommendations  —  {now_eastern().strftime('%Y-%m-%d %H:%M %Z')}")
    print(f"Ranked by: multi-factor score (25% cc_alpha, 15% each yield/IV/liquidity/upside/regret)")
    print(f"Floor: K + exec_prem >= cost×{1+R_MIN:.2f}  |  exec = bid + {EXEC_LAMBDA:.0%}×spread")

    found = False
    for ticker in tickers:
        if ticker not in holdings:
            print(f"\n  [{ticker}] Not in holdings.csv — skipping.")
            continue
        h = holdings[ticker]
        print(f"\nAnalyzing {ticker}...")
        result = analyze(ticker, h["avg_cost"], h["shares"])
        if result:
            print_report(result)
            found = True

    if not found:
        print("\nNo recommendations generated.\n")


if __name__ == "__main__":
    main()
