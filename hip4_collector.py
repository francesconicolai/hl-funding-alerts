"""Forward data collection and scoring for docs/SPEC_hip4_vs_deribit.md (research project).

Each run: snapshot HIP-4 binaryPrice contracts on BTC/ETH expiring 2h-7d ahead (YES best bid/ask
and sizes), compute the Deribit-implied probability above each threshold from call mark prices,
append the snapshot to state/hip4_snapshots.jsonl, record the first qualifying entry per contract
in state/hip4_entries.csv, and score entries whose time has passed using Hyperliquid perp 1-minute
closes. Paper research only: nothing is executed, and no email is sent.
Usage: python hip4_collector.py
"""
import csv
import json
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
SNAP = HERE / "state" / "hip4_snapshots.jsonl"
ENTRIES = HERE / "state" / "hip4_entries.csv"
EDGE, FEE, CAP_USD, MAX_GAP_H = 0.03, 0.01, 200.0, 12
FIELDS = ["outcome", "asset", "source", "threshold", "expiry", "entry_ts", "side", "price", "fair_p",
          "size", "deribit_expiry", "status", "settle_px", "payoff_per_contract", "pnl_usd"]
MONTHS = {m: i for i, m in enumerate(["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"], 1)}


def http(url, payload=None):
    for attempt in range(3):
        try:
            if payload is None:
                req = urllib.request.Request(url, headers={"User-Agent": "academic-research/1.0"})
            else:
                req = urllib.request.Request(url, data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r)
        except Exception:
            time.sleep(3 * (attempt + 1))
    return None


def info(p):
    return http("https://api.hyperliquid.xyz/info", p)


def parse_desc(desc):
    d = dict(x.split(":", 1) for x in desc.split("|") if ":" in x)
    t = datetime.strptime(d["time"], "%Y%m%d-%H%M").replace(tzinfo=timezone.utc)
    return d.get("perp"), d.get("priceDescription", ""), float(d["threshold"]), t


def deribit_curves(currency):
    """{expiry datetime: (index, [(strike, call_usd)])} from Deribit public mark prices."""
    r = http(f"https://www.deribit.com/api/v2/public/get_book_summary_by_currency?currency={currency}&kind=option")
    out = {}
    for x in (r or {}).get("result", []):
        parts = x["instrument_name"].split("-")
        if len(parts) != 4 or parts[3] != "C" or x.get("mark_price") is None:
            continue
        dd = parts[1]
        exp = datetime(2000 + int(dd[-2:]), MONTHS[dd[-5:-2]], int(dd[:-5]), 8, 0, tzinfo=timezone.utc)
        out.setdefault(exp, (x["underlying_price"], []))[1].append((float(parts[2]), x["mark_price"] * x["underlying_price"]))
    return out


def prob_above(curve, k):
    pts = sorted(curve)
    mids = [((a[0] + b[0]) / 2, (a[1] - b[1]) / (b[0] - a[0])) for a, b in zip(pts, pts[1:]) if b[0] > a[0]]
    if not mids or k < mids[0][0] or k > mids[-1][0]:
        return None
    for (m0, p0), (m1, p1) in zip(mids, mids[1:]):
        if m0 <= k <= m1:
            p = p0 + (p1 - p0) * (k - m0) / (m1 - m0)
            return min(max(p, 0.0), 1.0)
    return min(max(mids[-1][1], 0.0), 1.0)


def perp_close(asset, t):
    ms = int(t.timestamp() * 1000)
    c = info({"type": "candleSnapshot", "req": {"coin": asset, "interval": "1m", "startTime": ms - 60_000, "endTime": ms + 60_000}})
    for x in c or []:
        if x["t"] == ms - 60_000:      # bar ending at t
            return float(x["c"])
    return None


def load_entries():
    if not ENTRIES.exists():
        return []
    with open(ENTRIES, newline="") as fh:
        return list(csv.DictReader(fh))


def main():
    now = datetime.now(timezone.utc)
    meta = info({"type": "outcomeMeta"}) or {"outcomes": []}
    curves = {c: deribit_curves(c) for c in ("BTC", "ETH")}
    entries = load_entries()
    have = {e["outcome"] for e in entries}
    snaps = []
    for o in meta["outcomes"]:
        if o.get("name") != "template:binaryPrice":
            continue
        try:
            asset, src, k, t = parse_desc(o.get("description", ""))
        except (KeyError, ValueError):
            continue
        hours = (t - now).total_seconds() / 3600
        if asset not in ("BTC", "ETH") or not (2 <= hours <= 168):
            continue
        book = info({"type": "l2Book", "coin": f"#{10 * o['outcome']}"}) or {}
        lv = book.get("levels") or [[], []]
        bid = (float(lv[0][0]["px"]), float(lv[0][0]["sz"])) if lv[0] else (None, None)
        ask = (float(lv[1][0]["px"]), float(lv[1][0]["sz"])) if lv[1] else (None, None)
        exps = curves[asset]
        best = min(exps, key=lambda e: abs((e - t).total_seconds()), default=None)
        gap = abs((best - t).total_seconds()) / 3600 if best else None
        p = prob_above(exps[best][1], k) if best and gap <= MAX_GAP_H else None
        rec = {"ts": now.isoformat(timespec="seconds"), "outcome": o["outcome"], "asset": asset, "source": src,
               "threshold": k, "expiry": t.isoformat(), "bid": bid[0], "bid_sz": bid[1], "ask": ask[0], "ask_sz": ask[1],
               "fair_p": p, "deribit_expiry": best.isoformat() if best else None, "gap_h": gap,
               "index": exps[best][0] if best else None}
        snaps.append(rec)
        if p is None or str(o["outcome"]) in have:
            continue
        side = price = size = None
        if ask[0] is not None and ask[0] <= p - EDGE:
            side, price, size = "YES", ask[0], min(ask[1], CAP_USD / max(ask[0], 1e-6))
        elif bid[0] is not None and bid[0] >= p + EDGE:
            side, price, size = "NO", 1 - bid[0], min(bid[1], CAP_USD / max(1 - bid[0], 1e-6))
        if side:
            entries.append({"outcome": o["outcome"], "asset": asset, "source": src, "threshold": k, "expiry": t.isoformat(),
                            "entry_ts": rec["ts"], "side": side, "price": price, "fair_p": p, "size": size,
                            "deribit_expiry": rec["deribit_expiry"], "status": "open", "settle_px": "",
                            "payoff_per_contract": "", "pnl_usd": ""})
            have.add(str(o["outcome"]))
    # score entries whose time has passed
    for e in entries:
        if e["status"] != "open":
            continue
        t = datetime.fromisoformat(e["expiry"])
        if t > now:
            continue
        px = perp_close(e["asset"], t)
        if px is None:
            continue
        k = float(e["threshold"])
        if abs(px / k - 1) < 0.0005:
            e.update(status="dropped_ambiguous", settle_px=px)
            continue
        yes = 1.0 if px > k else 0.0
        win = yes if e["side"] == "YES" else 1 - yes
        pay = win - float(e["price"]) - FEE
        e.update(status="settled", settle_px=px, payoff_per_contract=round(pay, 5), pnl_usd=round(pay * float(e["size"]), 2))
    SNAP.parent.mkdir(exist_ok=True)
    with open(SNAP, "a", encoding="utf-8") as fh:
        for s in snaps:
            fh.write(json.dumps(s) + "\n")
    with open(ENTRIES, "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=FIELDS)
        w.writeheader()
        w.writerows(entries)
    usable = [s for s in snaps if s["fair_p"] is not None]
    print(f"{now:%Y-%m-%d %H:%M} UTC: {len(snaps)} BTC/ETH contracts, {len(usable)} with a Deribit probability, "
          f"{sum(1 for e in entries if e['status'] == 'open')} open entries, {sum(1 for e in entries if e['status'] == 'settled')} settled")


if __name__ == "__main__":
    main()
