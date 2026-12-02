"""Fair-value monitor for gold, silver, the Nifty 50 and the Nasdaq-100 (base projection method).

Run daily by the GitHub Action after scripts/update.py:
  1. Fetches daily USD spot-equivalent prices for gold and silver, USD/INR, and the
     Gold BeES / Silver BeES prices. Sources are tried in order and the first that
     returns sane data wins; the existing history is kept if every source fails.
  2. Projects each consolidation base (data/metals_config.json) forward at the
     long-run growth rate: projection = base_price x (1 + growth) ^ years_since_mid.
  3. Builds the fair zone and buy tiers from the included bases, converts every tier
     to a Gold BeES / Silver BeES price using today's ETF-to-metal ratio, and writes
       data/metals_daily.csv    daily history
       data/metals_state.json   today's numbers and every calculation step
       data/metals_series.json  weekly chart series
       data/metals_state.csv    field,value (for Google Sheets IMPORTDATA)
  4. Writes metals_alert.md when either metal moves into a different tier, so the
     workflow opens a GitHub issue (GitHub emails it).

Exits non-zero (after saving) when data is missing, stale or fails a sanity check.
Offline test: python scripts/metals.py --offline path/to/daily.csv
"""
import csv, io, json, math, sys, datetime as dt
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
CFG = DATA / "metals_config.json"
DAILY = DATA / "metals_daily.csv"
STATE_JSON = DATA / "metals_state.json"
STATE_CSV = DATA / "metals_state.csv"
SERIES = DATA / "metals_series.json"
ALERT = ROOT / "metals_alert.md"
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36"}
COLS = ["gold", "silver", "usdinr", "goldbees", "silverbees", "nifty", "niftybees", "nasdaq", "qqqm"]
ASSETS = [("gold", "goldbees"), ("silver", "silverbees"), ("nifty", "niftybees"), ("nasdaq", "qqqm")]
problems, notes = [], []


# ---------------------------------------------------------------- fetching
def yahoo(tickers, start):
    import yfinance as yf
    df = yf.download(tickers, start=start, interval="1d", auto_adjust=False, progress=False, threads=False)
    if df is None or df.empty:
        return {}
    close = df["Close"] if isinstance(df.columns, pd.MultiIndex) else df[["Close"]].rename(columns={"Close": tickers[0]})
    out = {}
    for t in tickers:
        if t in close:
            s = close[t].dropna()
            s.index = pd.to_datetime(s.index).tz_localize(None).normalize()
            if len(s):
                out[t] = s.astype(float)
    return out


def stooq(sym, start):
    import requests
    r = requests.get(f"https://stooq.com/q/d/l/?s={sym}&i=d&d1={start.replace('-', '')}", headers=UA, timeout=60)
    r.raise_for_status()
    df = pd.read_csv(io.StringIO(r.text))
    if "Close" not in df or df.empty:
        raise ValueError(f"stooq {sym}: no data ({r.text[:80]!r})")
    return pd.Series(df["Close"].astype(float).values, index=pd.to_datetime(df["Date"]))


def mfapi(code):
    import requests
    r = requests.get(f"https://api.mfapi.in/mf/{code}", headers=UA, timeout=60)
    r.raise_for_status()
    d = r.json()["data"]
    return pd.Series([float(x["nav"]) for x in d], index=pd.to_datetime([x["date"] for x in d], format="%d-%m-%Y")).sort_index()


def mfapi_code(query):
    import requests
    r = requests.get("https://api.mfapi.in/mf/search", params={"q": query}, headers=UA, timeout=60)
    r.raise_for_status()
    for s in r.json():
        n = s["schemeName"].lower()
        if "etf" in n and "fund of fund" not in n and "fof" not in n:
            return str(s["schemeCode"])
    raise ValueError(f"mfapi: no scheme for {query}")


def fetch(cfg, start):
    """Return a DataFrame of new rows (any column may be missing)."""
    got = {}
    # Metals and FX: Stooq spot first, then Yahoo (futures for metals, which run ~0.5% above spot).
    for col, sq, yh in [("gold", "xauusd", "GC=F"), ("silver", "xagusd", "SI=F"), ("usdinr", "usdinr", "INR=X")]:
        try:
            got[col] = stooq(sq, start); notes.append(f"{col}: stooq {sq}")
        except Exception as e:
            print("stooq failed", col, e)
            try:
                s = yahoo([yh], start).get(yh)
                if s is not None and len(s):
                    got[col] = s; notes.append(f"{col}: yahoo {yh}")
            except Exception as e2:
                print("yahoo failed", col, e2)
    # Index levels: Nifty 50 (^NSEI) and Nasdaq-100 (^NDX) from Yahoo.
    for col, yh in [("nifty", "^NSEI"), ("nasdaq", "^NDX")]:
        try:
            s = yahoo([yh], start).get(yh)
            if s is not None and len(s):
                got[col] = s; notes.append(f"{col}: yahoo {yh}")
        except Exception as e:
            print("yahoo failed", col, e)
    # ETFs: Yahoo market price first, then AMFI NAV via mfapi.
    for col, m in [("goldbees", "gold"), ("silverbees", "silver"), ("niftybees", "nifty"), ("qqqm", "nasdaq")]:
        if m not in cfg:
            continue
        e = cfg[m]["etf"]
        try:
            s = yahoo([e["yahoo"]], start).get(e["yahoo"])
            if s is None or not len(s):
                raise ValueError("empty")
            got[col] = s; notes.append(f"{col}: yahoo {e['yahoo']}")
        except Exception as ex:
            print("yahoo failed", col, ex)
            if not (e.get("mfapi") or e.get("mfapi_search")):
                continue
            try:
                code = e.get("mfapi") or mfapi_code(e["mfapi_search"])
                s = mfapi(code); got[col] = s[s.index >= pd.Timestamp(start)]; notes.append(f"{col}: AMFI NAV {code}")
            except Exception as ex2:
                print("mfapi failed", col, ex2)
    return pd.DataFrame(got)


def update_history(cfg, offline=None):
    old = pd.read_csv(DAILY, index_col=0, parse_dates=True) if DAILY.exists() else pd.DataFrame(columns=COLS)
    if offline:
        new = pd.read_csv(offline, index_col=0, parse_dates=True); notes.append(f"offline file {offline}")
    else:
        start = "2010-01-01" if old.empty or any(c not in old or old[c].dropna().empty for c in ("gold", "silver", "nifty", "nasdaq")) else (old.index.max() - pd.Timedelta(days=14)).strftime("%Y-%m-%d")
        new = fetch(cfg, start)
    df = old.copy()
    if not new.empty:
        for c in COLS:
            if c in new:
                s = new[c].dropna()
                s = s[s > 0]
                df = df.reindex(df.index.union(s.index))
                df.loc[s.index, c] = s.values
    df = df[~df.index.duplicated(keep="last")].sort_index()
    df.index = pd.to_datetime(df.index).normalize()
    df = df[~df.index.duplicated(keep="last")]
    df.index.name = "date"
    df = df[COLS] if set(COLS) <= set(df.columns) else df.reindex(columns=COLS)
    # keep only days with a metal price; carry FX and ETF forward over market holidays
    df = df.apply(pd.to_numeric, errors="coerce").astype(float)
    df = df[df[["gold", "silver", "nifty", "nasdaq"]].notna().any(axis=1)]
    df[["usdinr", "goldbees", "silverbees", "niftybees", "qqqm"]] = df[["usdinr", "goldbees", "silverbees", "niftybees", "qqqm"]].ffill()
    df[["gold", "silver", "nifty", "nasdaq"]] = df[["gold", "silver", "nifty", "nasdaq"]].ffill()
    df.round(4).to_csv(DAILY, date_format="%Y-%m-%d")
    return df


# ---------------------------------------------------------------- maths
def mid_date(ym):
    return pd.Timestamp(ym + "-15")


def proj(b, r, when):
    yrs = (when - mid_date(b["mid"])).days / 365.25
    return b["base"] * (1 + r) ** yrs, yrs


def levels(mcfg, when):
    """Fair zone and tiers for one metal on one date, with the working shown."""
    r = mcfg["growth"]
    rows, inc = [], []
    for b in mcfg["bases"]:
        p, yrs = proj(b, r, when)
        rows.append({**b, "years": round(yrs, 2), "proj": p})
        if b["include"] and yrs >= 0:
            inc.append(p)
    inc_sorted = sorted(inc)
    if not inc:
        return None
    if mcfg["zone_method"] == "minmax_premium":
        lo_p, hi_p = mcfg["premium"]
        normal_lo, normal_hi = inc_sorted[0], inc_sorted[-1]
        zlo, zhi = normal_lo * (1 + lo_p), normal_hi * (1 + hi_p)
        zone_calc = f"low = lowest projection {normal_lo:,.2f} x {1+lo_p:.2f}; high = highest projection {normal_hi:,.2f} x {1+hi_p:.2f}"
    else:  # halves: average of lower half and upper half of the included projections
        h = len(inc_sorted) // 2
        lower, upper = inc_sorted[:max(h, 1)], inc_sorted[-max(h, 1):]
        normal_lo, normal_hi = inc_sorted[0], inc_sorted[-1]
        zlo, zhi = float(np.mean(lower)), float(np.mean(upper))
        zone_calc = (f"low = average of the lower half of projections ({', '.join(f'{x:,.2f}' for x in lower)}); "
                     f"high = average of the upper half ({', '.join(f'{x:,.2f}' for x in upper)})")
    w = zhi - zlo
    mid = float(np.mean(inc))
    rule_val = {"zone_hi": zhi, "zone_mid": (zlo + zhi) / 2, "zone_lo": zlo,
                "zone_lo+0.7w": zlo + 0.7 * w, "zone_lo+0.25w": zlo + 0.25 * w, "min_proj": inc_sorted[0]}
    rule_txt = {"zone_hi": "top of fair zone", "zone_mid": "middle of fair zone", "zone_lo": "bottom of fair zone",
                "zone_lo+0.7w": "bottom + 70% of zone width", "zone_lo+0.25w": "bottom + 25% of zone width",
                "min_proj": "lowest base projection"}
    for f in (0.95, 0.9, 0.88, 0.85, 0.8):  # "trend*0.88" = 12% below the average projection
        rule_val[f"trend*{f}"] = mid * f
        rule_txt[f"trend*{f}"] = f"{round((1 - f) * 100)}% below trend value"
    tiers = [{**t, "usd": rule_val[t["rule"]], "rule_text": rule_txt[t["rule"]]} for t in mcfg["tiers"]]
    return {"bases": rows, "normal_lo": normal_lo, "normal_hi": normal_hi, "normal_mid": float(np.mean(inc)),
            "zone_lo": zlo, "zone_hi": zhi, "zone_calc": zone_calc, "tiers": tiers}


def status_of(price, tiers):
    """Index of the deepest tier the price is at or below; -1 = above all tiers."""
    k = -1
    for i, t in enumerate(tiers):
        if price <= t["usd"]:
            k = i
    return k


# ---------------------------------------------------------------- main
def main():
    offline = sys.argv[2] if len(sys.argv) > 2 and sys.argv[1] == "--offline" else None
    cfg = json.loads(CFG.read_text())
    prev = json.loads(STATE_JSON.read_text()) if STATE_JSON.exists() else {}
    df = update_history(cfg, offline)
    if df.empty or df["gold"].dropna().empty or df["silver"].dropna().empty:
        problems.append("No gold or silver price history could be loaded.")
        print("PROBLEM:", problems[-1]); return 1

    now_ist = dt.datetime.now(IST)
    state = {"updated_at": now_ist.isoformat(timespec="minutes"), "sources": notes, "metals": {}}
    series = {"metals": {}}
    alerts = []
    for m, etf_col in ASSETS:
        if m not in cfg or m not in df or df[m].dropna().empty:
            if m in cfg:
                problems.append(f"No {cfg[m]['name']} prices could be loaded.")
            continue
        mc = cfg[m]
        s = df[m].dropna()
        if mc.get("kind") == "equity":
            s = s[s.index.dayofweek < 5]  # index rows on weekends are carried forward, not trades
        last_date = s.index[-1]
        price = float(s.iloc[-1])
        age = (pd.Timestamp(now_ist.date()) - last_date).days
        if age > 5 and not offline:
            problems.append(f"{mc['name']} price is {age} days old (last {last_date.date()}).")
        chg = s.pct_change().iloc[-5:].abs().max()
        if chg > 0.15:
            problems.append(f"{mc['name']}: a daily move of {chg:.0%} in the last week; check the data source.")
        L = levels(mc, last_date)
        st = status_of(price, L["tiers"])
        # ETF conversion: ratio of ETF price to the USD metal price on the latest common date
        both = df[[m, etf_col]].dropna()
        both = both[both.index.dayofweek < 5]  # ETF values are carried over weekends; use trading days only
        etf = None
        if len(both):
            rd = both.index[-1]
            ratio = float(both[etf_col].iloc[-1] / both[m].iloc[-1])
            hist = (both[etf_col] / both[m]).iloc[-60:]
            med = float(hist.median())
            if abs(ratio / med - 1) > 0.08:  # Indian ETF closes before the US day ends, so 5-6% gaps happen on big metal days
                problems.append(f"{mc['etf']['name']} ratio moved {ratio/med-1:+.1%} vs its 60-day median; ETF trigger prices may be off.")
            etf = {"name": mc["etf"]["name"], "currency": mc["etf"].get("currency", "₹"), "date": rd.strftime("%Y-%m-%d"), "price": float(both[etf_col].iloc[-1]),
                   "ratio": ratio, "ratio_median60": med}
        tiers_out = []
        for i, t in enumerate(L["tiers"]):
            tiers_out.append({"key": t["key"], "name": t["name"], "share": t["share"], "rule": t["rule_text"],
                              "usd": round(t["usd"], 2), "etf": round(t["usd"] * etf["ratio"], 2) if etf else None,
                              "gap_pct": round((t["usd"] / price - 1) * 100, 1), "hit": price <= t["usd"]})
        label = ("Above fair zone: SIP only" if price > L["zone_hi"] else "Inside fair zone: SIP only") if st < 0 else f"{L['tiers'][st]['name']} level reached"
        nxt = L["tiers"][st + 1] if st + 1 < len(L["tiers"]) else None
        state["metals"][m] = {
            "name": mc["name"], "date": last_date.strftime("%Y-%m-%d"), "price": round(price, 2), "age_days": age,
            "growth": mc["growth"], "growth_note": mc["growth_note"], "premium": mc["premium"], "premium_note": mc["premium_note"],
            "normal_lo": round(L["normal_lo"], 2), "normal_hi": round(L["normal_hi"], 2), "normal_mid": round(L["normal_mid"], 2),
            "zone_lo": round(L["zone_lo"], 2), "zone_hi": round(L["zone_hi"], 2), "zone_calc": L["zone_calc"],
            "vs_zone_hi_pct": round((price / L["zone_hi"] - 1) * 100, 1), "vs_normal_pct": round((price / L["normal_mid"] - 1) * 100, 1),
            "status": st, "status_label": label,
            "next_tier": ({"name": nxt["name"], "usd": round(nxt["usd"], 2), "drop_pct": round((nxt["usd"] / price - 1) * 100, 1)} if nxt else None),
            "tiers": tiers_out, "etf": etf,
            "bases": [{k: (round(v, 2) if isinstance(v, float) else v) for k, v in b.items()} for b in L["bases"]],
            "zone_method": mc["zone_method"], "unit": mc.get("unit", "$"), "unit_label": mc.get("unit_label", "USD per troy ounce"),
            "decimals": mc.get("decimals", 0), "kind": mc.get("kind", "metal"),
        }
        p = prev.get("metals", {}).get(m)
        if p and p.get("status") != st:
            alerts.append(f"- **{mc['name']}** moved from *{p.get('status_label')}* to **{label}** at ${price:,.2f} ({last_date.date()}).")

        # weekly chart series from 2010, plus the latest day, plus 12 months of projections ahead
        wk = s.resample("W-FRI").last().dropna()
        if wk.index[-1] != last_date:
            wk.loc[last_date] = price
        wk = wk[wk.index >= "2010-01-01"]
        fut = pd.date_range(last_date + pd.Timedelta(days=7), last_date + pd.Timedelta(days=365), freq="W-FRI")
        dates = list(wk.index) + list(fut)
        first_inc = max(mid_date(b["mid"]) for b in mc["bases"] if b["include"])
        out = {"t": [d.strftime("%Y-%m-%d") for d in dates],
               "price": [round(float(v), 2) for v in wk.values] + [None] * len(fut),
               "base_lines": {}, "zone_lo": [], "zone_hi": [], "normal": [], "tiers": {t["key"]: [] for t in mc["tiers"]},
               "boxes": [{k: b[k] for k in ("label", "start", "end", "lo", "hi", "include")} for b in mc["bases"]]}
        for b in mc["bases"]:
            md = mid_date(b["mid"])
            out["base_lines"][b["label"]] = [round(b["base"] * (1 + mc["growth"]) ** ((d - md).days / 365.25), 2) if d >= md and d.year >= 2010 else None for d in dates]
        for d in dates:
            if d < first_inc:
                out["zone_lo"].append(None); out["zone_hi"].append(None); out["normal"].append(None)
                for t in mc["tiers"]:
                    out["tiers"][t["key"]].append(None)
                continue
            Ld = levels(mc, d)
            out["zone_lo"].append(round(Ld["zone_lo"], 2)); out["zone_hi"].append(round(Ld["zone_hi"], 2)); out["normal"].append(round(Ld["normal_mid"], 2))
            for t in Ld["tiers"]:
                out["tiers"][t["key"]].append(round(t["usd"], 2))
        out["tier_names"] = {t["key"]: t["name"] for t in mc["tiers"]}
        series["metals"][m] = out

    fx = df["usdinr"].dropna()
    state["usdinr"] = round(float(fx.iloc[-1]), 4) if len(fx) else None
    state["problems"] = problems
    STATE_JSON.write_text(json.dumps(state, indent=1))
    SERIES.write_text(json.dumps(series, separators=(",", ":")))
    with STATE_CSV.open("w", newline="") as f:
        w = csv.writer(f); w.writerow(["field", "value"])
        w.writerow(["updated_at", state["updated_at"]]); w.writerow(["usdinr", state["usdinr"]])
        for m, v in state["metals"].items():
            for k in ("date", "price", "status_label", "normal_lo", "normal_hi", "zone_lo", "zone_hi", "vs_zone_hi_pct"):
                w.writerow([f"{m}_{k}", v[k]])
            for t in v["tiers"]:
                w.writerow([f"{m}_{t['key']}_usd", t["usd"]]); w.writerow([f"{m}_{t['key']}_etf", t["etf"]])
            if v["etf"]:
                w.writerow([f"{m}_etf_price", v["etf"]["price"]])
    if alerts:
        ALERT.write_text("Fair-value monitor: buy-zone change\n" + "\n".join(alerts) + "\n\nhttps://chandru2erode.github.io/gold-phase-radar/metals/\n\nThis is a rules-based signal, not investment advice.")
    for m, v in state["metals"].items():
        print(f"{m}: {v['date']} ${v['price']} | zone {v['zone_lo']}-{v['zone_hi']} | {v['status_label']}")
    print("sources:", notes)
    if problems:
        for p in problems:
            print("PROBLEM:", p)
        return 1
    return 0


if __name__ == "__main__":
    try:
        rc = main()
    except Exception:
        import traceback
        tb = traceback.format_exc()
        print(tb)
        (ROOT / "data" / "metals_error.txt").write_text(dt.datetime.now(IST).isoformat(timespec="minutes") + "\n" + tb)
        rc = 2
    else:
        (ROOT / "data" / "metals_error.txt").unlink(missing_ok=True)
    sys.exit(rc)
