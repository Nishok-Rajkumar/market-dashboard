# /// script
# requires-python = ">=3.10"
# dependencies = []
# ///
"""Foreign portfolio investor (FPI) flows from NSDL's daily report, in Rs crore.

NSE's FII/DII API blocks automated access since 3 Dec 2026, so this replaces the FII side. NSDL publishes
custodian-confirmed trades: the report for date D covers trades up to the previous session, so it differs from
NSE's same-day provisional figure. There is no DII equivalent. History is kept in state/fpi_nsdl.csv.

Usage:
  uv run pipeline/fpi_nsdl.py --state state --out data/2026-12-04/fpi.json
"""

from __future__ import annotations

import argparse
import csv
import html
import json
import re
import sys
import urllib.request
from datetime import datetime
from pathlib import Path

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/130.0 Safari/537.36")
URL = "https://www.fpi.nsdl.co.in/web/Reports/Latest.aspx"
FIELDS = ["date", "equity_buy_cr", "equity_sell_cr", "equity_net_cr", "all_net_cr"]
NUM = r"\(?-?[\d,]+\.\d+\)?"


def num(s: str) -> float:
    """NSDL writes negatives in brackets: (968.95)."""
    v = float(s.strip("()").replace(",", ""))
    return -v if s.startswith("(") else v


def parse(page: str) -> dict:
    text = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", re.sub(r"<script.*?</script>", "", page, flags=re.S))))
    day = re.search(r"Daily Trends in FPI Investments on (\d{2}-[A-Za-z]{3}-\d{4})", text)
    # The equity block lists Stock Exchange, Primary market & others, then Sub-total; the sub-total is the equity net.
    eq = re.search(rf"Equity Stock Exchange .*? Sub-total ({NUM}) ({NUM}) ({NUM})", text)
    total = re.search(rf"\bTotal ({NUM}) ({NUM}) ({NUM})", text[eq.end():]) if eq else None
    if not (day and eq and total):
        raise ValueError("NSDL page layout not recognised")
    return {"date": datetime.strptime(day.group(1), "%d-%b-%Y").date().isoformat(),
            "equity_buy_cr": num(eq.group(1)), "equity_sell_cr": num(eq.group(2)), "equity_net_cr": num(eq.group(3)),
            "all_net_cr": num(total.group(3))}


def main() -> int:
    ap = argparse.ArgumentParser(description="FPI flows from NSDL.")
    ap.add_argument("--state", default="state")
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    req = urllib.request.Request(URL, headers={"User-Agent": UA, "Accept": "text/html"})
    with urllib.request.urlopen(req, timeout=45) as r:
        today = parse(r.read().decode("utf-8", "replace"))

    hist_path = Path(args.state) / "fpi_nsdl.csv"
    hist = {}
    if hist_path.exists():
        with hist_path.open() as fh:
            hist = {r["date"]: {k: (v if k == "date" else float(v)) for k, v in r.items()} for r in csv.DictReader(fh)}
    hist[today["date"]] = today
    rows = [hist[d] for d in sorted(hist)]
    hist_path.parent.mkdir(parents=True, exist_ok=True)
    with hist_path.open("w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=FIELDS)
        w.writeheader()
        w.writerows(rows)

    nets = [r["equity_net_cr"] for r in rows]
    streak = 0
    for v in reversed(nets):
        if streak == 0 or (v > 0) == (streak > 0):
            streak += 1 if v > 0 else -1
        else:
            break
    out = {"source": "NSDL (custodian-confirmed FPI trades)", "latest": today, "history": rows[-60:],
           "sum_5d_cr": round(sum(nets[-5:]), 2), "sum_20d_cr": round(sum(nets[-20:]), 2),
           "streak_days": streak, "days_available": len(nets)}
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(json.dumps(out, indent=2))
    print(f"wrote {args.out}: FPI equity net {today['equity_net_cr']:+,.2f} Cr on {today['date']} ({len(nets)} days kept)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
