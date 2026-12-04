# /// script
# requires-python = ">=3.10"
# dependencies = ["pandas>=2.0"]
# ///
"""NSE Option Chain Analyzer.

Reads the end-of-day option chain for an index (NIFTY, BANKNIFTY, FINNIFTY, MIDCPNIFTY,
NIFTYNXT50) or an F&O stock from NSE's F&O bhavcopy and reports:

  * PCR (OI) - whole chain and +/-10 strikes around ATM; PCR of change in OI
  * Max pain (strike where option writers' total payout is lowest)
  * Highest call OI strikes (resistance) and put OI strikes (support)
  * Largest fresh OI additions / unwinding today
  * ATM straddle premium -> expected move to expiry (the bhavcopy has no IV, so IV fields are 0 / null)

Usage:
  uv run scripts/nse_option_chain.py NIFTY
  uv run scripts/nse_option_chain.py BANKNIFTY --expiry 25-Nov-2026
  uv run scripts/nse_option_chain.py NIFTY --date 2026-12-03
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import sys
import urllib.error
import urllib.request
import zipfile
from datetime import date, datetime, timedelta
from pathlib import Path

import pandas as pd

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/130.0 Safari/537.36")
# NSE's live option-chain API blocks automated requests since 3 Dec 2026; the end-of-day F&O bhavcopy in the
# public archive has the same open interest, change in OI and last prices for every strike.
FO_URL = "https://nsearchives.nseindia.com/content/fo/BhavCopy_NSE_FO_0_0_0_{d:%Y%m%d}_F_0000.csv.zip"


def fo_bhavcopy(on: date | None) -> list[dict]:
    """Rows of the latest F&O bhavcopy published on or before `on` (default today)."""
    d = on or date.today()
    for _ in range(10):
        if d.weekday() < 5:
            req = urllib.request.Request(FO_URL.format(d=d), headers={"User-Agent": UA, "Referer": "https://www.nseindia.com/"})
            try:
                with urllib.request.urlopen(req, timeout=60) as resp:
                    z = zipfile.ZipFile(io.BytesIO(resp.read()))
                return list(csv.DictReader(io.TextIOWrapper(z.open(z.namelist()[0]), encoding="utf-8")))
            except urllib.error.HTTPError as exc:
                if exc.code != 404:  # 404 = holiday or not published yet
                    raise SystemExit(f"error: F&O bhavcopy for {d} failed: {exc}")
        d -= timedelta(days=1)
    raise SystemExit("error: no F&O bhavcopy in the last 10 days")


def load_chain(symbol: str, expiry: str | None, on: date | None = None) -> tuple[pd.DataFrame, float, str, str, list[str]]:
    rows = [r for r in fo_bhavcopy(on) if r["TckrSymb"] == symbol and r["FinInstrmTp"] in ("IDO", "STO")]
    if not rows:
        raise SystemExit(f"error: no F&O options found for {symbol} (is it in the F&O segment?)")
    trade = rows[0]["TradDt"]  # session date from inside the file, not its name
    exps = sorted({r["XpryDt"] for r in rows})
    exps = [e for e in exps if e > trade] or exps  # after expiry-day close, the next expiry is the live one
    expiries = [datetime.strptime(e, "%Y-%m-%d").strftime("%d-%b-%Y") for e in exps]
    expiry = expiry or expiries[0]
    want = datetime.strptime(expiry, "%d-%b-%Y").strftime("%Y-%m-%d")
    chain: dict[float, dict] = {}
    for r in rows:
        if r["XpryDt"] != want:
            continue
        lot = float(r["NewBrdLotQty"] or 1)  # the file counts shares; the old API counted contracts
        k = "ce" if r["OptnTp"] == "CE" else "pe"
        s = chain.setdefault(float(r["StrkPric"]), {"strike": float(r["StrkPric"]), "ce_oi": 0, "ce_chg_oi": 0, "ce_ltp": 0.0,
                                                    "ce_iv": 0, "ce_vol": 0, "pe_oi": 0, "pe_chg_oi": 0, "pe_ltp": 0.0, "pe_iv": 0, "pe_vol": 0})
        s[f"{k}_oi"] = round(float(r["OpnIntrst"] or 0) / lot)
        s[f"{k}_chg_oi"] = round(float(r["ChngInOpnIntrst"] or 0) / lot)
        s[f"{k}_ltp"] = float(r["LastPric"] or 0) or float(r["ClsPric"] or 0)
        s[f"{k}_vol"] = round(float(r["TtlTradgVol"] or 0) / lot)
    if not chain:
        raise SystemExit(f"error: empty option chain for {symbol} {expiry}")
    df = pd.DataFrame(chain.values()).sort_values("strike").reset_index(drop=True)
    stamp = f"{datetime.strptime(trade, '%Y-%m-%d'):%d-%b-%Y} close (NSE F&O bhavcopy)"
    return df, float(rows[0]["UndrlygPric"]), stamp, expiry, expiries


def max_pain(df: pd.DataFrame) -> float:
    strikes = df["strike"].to_numpy()
    pain = [((s - strikes).clip(min=0) * df["ce_oi"]).sum() + ((strikes - s).clip(min=0) * df["pe_oi"]).sum()
            for s in strikes]
    return float(strikes[int(pd.Series(pain).idxmin())])


def analyze(symbol: str, expiry: str | None, on: date | None = None) -> dict:
    df, spot, ts, expiry, expiries = load_chain(symbol, expiry, on)
    atm_idx = int((df["strike"] - spot).abs().idxmin())
    atm = df.loc[atm_idx]
    near = df.iloc[max(0, atm_idx - 10): atm_idx + 11]

    def pcr(p: pd.Series, c: pd.Series) -> float | None:
        return round(float(p.sum()) / float(c.sum()), 2) if c.sum() else None

    straddle = float(atm["ce_ltp"] + atm["pe_ltp"])
    step = float(df["strike"].diff().median())
    otm_put = df[df["strike"] <= spot * 0.97].tail(1)
    otm_call = df[df["strike"] >= spot * 1.03].head(1)
    skew = None
    if len(otm_put) and len(otm_call) and otm_put["pe_iv"].iloc[0] and otm_call["ce_iv"].iloc[0]:
        skew = round(float(otm_put["pe_iv"].iloc[0] - otm_call["ce_iv"].iloc[0]), 2)

    def top(col: str, n: int = 3, ascending: bool = False) -> list[dict]:
        t = df.sort_values(col, ascending=ascending).head(n)
        return [{"strike": s, col: int(v)} for s, v in zip(t["strike"], t[col])]

    days_to_exp = (datetime.strptime(expiry, "%d-%b-%Y") - datetime.now()).days + 1
    pcr_all = pcr(df["pe_oi"], df["ce_oi"])
    if pcr_all is None:
        bias = "n/a"
    elif pcr_all >= 1.3:
        bias = "Heavy put writing (bullish support) — but > 1.5 can mean over-crowded / contrarian top risk"
    elif pcr_all >= 1.0:
        bias = "Mildly bullish (puts written more than calls)"
    elif pcr_all >= 0.7:
        bias = "Neutral to mildly bearish"
    else:
        bias = "Bearish (call writing dominates) — < 0.5 can mean oversold / contrarian bounce risk"

    return {
        "symbol": symbol, "expiry": expiry, "next_expiries": expiries[:6], "data_timestamp": ts,
        "spot": spot, "atm_strike": float(atm["strike"]), "strike_step": step, "days_to_expiry": days_to_exp,
        "pcr_oi_total": pcr_all, "pcr_oi_near_atm": pcr(near["pe_oi"], near["ce_oi"]),
        "pcr_change_oi": pcr(df["pe_chg_oi"].clip(lower=0), df["ce_chg_oi"].clip(lower=0)),
        "pcr_bias": bias,
        "max_pain": max_pain(df),
        "resistance_call_oi": top("ce_oi"), "support_put_oi": top("pe_oi"),
        "fresh_call_writing": top("ce_chg_oi"), "fresh_put_writing": top("pe_chg_oi"),
        "call_unwinding": top("ce_chg_oi", ascending=True), "put_unwinding": top("pe_chg_oi", ascending=True),
        "atm_iv_call": float(atm["ce_iv"]), "atm_iv_put": float(atm["pe_iv"]),
        "atm_straddle": round(straddle, 2),
        "expected_move_pts": round(straddle * 0.85, 2),  # straddle ~ 1.25 SD; 0.85x ~ 1 SD
        "expected_range": [round(spot - straddle * 0.85, 2), round(spot + straddle * 0.85, 2)],
        "iv_skew_put_minus_call_3pct_otm": skew,
        "chain_near_atm": near.to_dict(orient="records"),
    }


def to_markdown(r: dict) -> str:
    def fmt(items: list[dict], col: str) -> str:
        return ", ".join(f"{int(x['strike'])} ({x[col]:,})" for x in items)

    L = [f"# {r['symbol']} Option Chain — expiry {r['expiry']} ({r['days_to_expiry']} days)",
         f"_NSE data timestamp: {r['data_timestamp']}_", "",
         f"- **Spot:** {r['spot']:,}  |  ATM strike {int(r['atm_strike'])}  |  **Max pain:** {int(r['max_pain'])}",
         f"- **PCR (OI):** total {r['pcr_oi_total']}, near ATM {r['pcr_oi_near_atm']}, fresh OI {r['pcr_change_oi']} → {r['pcr_bias']}",
         f"- **Resistance (max call OI):** {fmt(r['resistance_call_oi'], 'ce_oi')}",
         f"- **Support (max put OI):** {fmt(r['support_put_oi'], 'pe_oi')}",
         f"- **Fresh call writing:** {fmt(r['fresh_call_writing'], 'ce_chg_oi')}",
         f"- **Fresh put writing:** {fmt(r['fresh_put_writing'], 'pe_chg_oi')}",
         f"- **Call unwinding:** {fmt(r['call_unwinding'], 'ce_chg_oi')}  |  **Put unwinding:** {fmt(r['put_unwinding'], 'pe_chg_oi')}",
         f"- **ATM IV:** call {r['atm_iv_call']}%, put {r['atm_iv_put']}%  |  IV skew (3% OTM put − call): {r['iv_skew_put_minus_call_3pct_otm']}",
         f"- **ATM straddle:** {r['atm_straddle']} → expected move ±{r['expected_move_pts']} "
         f"(≈1 SD range {r['expected_range'][0]:,} – {r['expected_range'][1]:,})",
         f"- Next expiries: {', '.join(r['next_expiries'])}", "",
         "## Chain around ATM",
         "| CE OI | CE ΔOI | CE LTP | CE IV | Strike | PE IV | PE LTP | PE ΔOI | PE OI |",
         "|---|---|---|---|---|---|---|---|---|"]
    for x in r["chain_near_atm"]:
        mark = "**" if x["strike"] == r["atm_strike"] else ""
        L.append(f"| {x['ce_oi']:,} | {x['ce_chg_oi']:+,} | {x['ce_ltp']} | {x['ce_iv']} | {mark}{int(x['strike'])}{mark} "
                 f"| {x['pe_iv']} | {x['pe_ltp']} | {x['pe_chg_oi']:+,} | {x['pe_oi']:,} |")
    L += ["", "_OI is in contracts as reported by NSE. Process tool, not investment advice._"]
    return "\n".join(L) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description="NSE option chain analyzer.")
    ap.add_argument("symbol", help="NIFTY, BANKNIFTY, FINNIFTY, MIDCPNIFTY, NIFTYNXT50 or an F&O stock symbol")
    ap.add_argument("--expiry", help="DD-Mon-YYYY, default nearest")
    ap.add_argument("--date", type=date.fromisoformat, help="YYYY-MM-DD session to read, default latest")
    ap.add_argument("--output-dir", default="reports/data")
    args = ap.parse_args()

    r = analyze(args.symbol.upper().strip(), args.expiry, args.date)
    out = Path(args.output_dir)
    out.mkdir(parents=True, exist_ok=True)
    stem = f"nse_oc_{r['symbol']}_{r['expiry']}_{datetime.now():%Y-%m-%d}"
    (out / f"{stem}.json").write_text(json.dumps(r, indent=2, default=str))
    (out / f"{stem}.md").write_text(to_markdown(r))
    print(f"JSON report: {out / (stem + '.json')}")
    print(f"Markdown report: {out / (stem + '.md')}")
    print(f"\n{r['symbol']} {r['expiry']}: spot {r['spot']}, PCR {r['pcr_oi_total']}, max pain {int(r['max_pain'])}, "
          f"expected move ±{r['expected_move_pts']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
