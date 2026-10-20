"""Forward paper-trading record for capped new-listing shorts on Hyperliquid, run daily by GitHub Actions.

Rule (docs/SPEC_listing_short_capped.md in the research project): a main-dex perp first listed after
the tracker started is shorted at the close of day 1 (the first full UTC day after the listing day) if
day-1 notional volume is at least $1M. Stop-loss at +30% (fill = max(stop, day open) + 50 bp); else exit
at the close of day 30 after entry. Each position is 5% of capital in notional, at most 20 open; funding
received by the short is added; 10 bp round-trip cost. Paper trades only: nothing is executed.

State: state/listings_known.json (coins seen and their listing days), state/listing_ledger.csv (one row
per paper position). Emails on each entry and exit, using the same secrets as alert.py.
Usage: python listing_tracker.py [--dry-run]
"""
import calendar
import csv
import json
import sys
import time
from pathlib import Path

from alert import info, send, usd

HERE = Path(__file__).resolve().parent
KNOWN = HERE / "state" / "listings_known.json"
LEDGER = HERE / "state" / "listing_ledger.csv"
START_DAY = "2026-10-21"           # forward record starts here (spec)
MIN_VOL, STOP, HOLD, CAP, COST, SLIP = 1e6, 0.30, 30, 0.05, 10e-4, 50e-4
FIELDS = ["coin", "listed", "entry_day", "entry_px", "stop_px", "planned_exit", "status", "exit_day",
          "exit_px", "funding", "net_return", "reason"]
DAY = 86400_000


def day_str(ms):
    return time.strftime("%Y-%m-%d", time.gmtime(ms / 1000))


def daily(coin, start_ms):
    c = info({"type": "candleSnapshot", "req": {"coin": coin, "interval": "1d", "startTime": start_ms,
                                                 "endTime": int(time.time() * 1000)}})
    today = time.strftime("%Y-%m-%d", time.gmtime())
    return [x for x in c if day_str(x["t"]) < today]   # complete days only


def funding_sum(coin, start_ms, end_ms):
    total, t = 0.0, start_ms
    while True:
        d = info({"type": "fundingHistory", "coin": coin, "startTime": t, "endTime": end_ms})
        if not d:
            break
        total += sum(float(x["fundingRate"]) for x in d)
        t = d[-1]["time"] + 1
        if len(d) < 500:
            break
    return total


def load_ledger():
    if not LEDGER.exists():
        return []
    with open(LEDGER, newline="") as fh:
        return list(csv.DictReader(fh))


def save_ledger(rows):
    with open(LEDGER, "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=FIELDS)
        w.writeheader()
        w.writerows(rows)


def main():
    dry = "--dry-run" in sys.argv
    meta = info({"type": "meta"})
    coins = [u["name"] for u in meta["universe"] if not u.get("isDelisted")]
    known = json.loads(KNOWN.read_text()) if KNOWN.exists() else {}
    first_run = not known
    for c in coins:
        if c not in known:
            known[c] = {"first_seen": time.strftime("%Y-%m-%d", time.gmtime()), "baseline": first_run}
    ledger = load_ledger()
    in_ledger = {r["coin"] for r in ledger}
    msgs = []
    # new listings after the start date: open a paper short once day 1 is complete
    for c, k in known.items():
        if k.get("baseline") or c in in_ledger or k["first_seen"] < START_DAY:
            continue
        candles = daily(c, int(time.time() * 1000) - 40 * DAY)
        traded = [x for x in candles if int(x["n"]) > 0]
        if len(traded) < 2:
            continue                                    # day 1 not complete yet
        listed, d1 = traded[0], traded[1]
        vol = float(d1["v"]) * float(d1["c"])
        row = {f: "" for f in FIELDS}
        row.update(coin=c, listed=day_str(listed["t"]), entry_day=day_str(d1["t"]))
        if vol < MIN_VOL:
            row.update(status="skipped", reason=f"day-1 volume ${vol:,.0f} < $1M")
        elif sum(1 for r in ledger if r["status"] == "open") >= 20:
            row.update(status="skipped", reason="20 positions already open")
        else:
            e = float(d1["c"])
            row.update(entry_px=f"{e:.8g}", stop_px=f"{e * (1 + STOP):.8g}", status="open",
                       planned_exit=day_str(d1["t"] + HOLD * DAY))
            msgs.append((f"Paper short opened: {c}",
                         f"New Hyperliquid listing {c} (listed {row['listed']}, day-1 volume ${vol / 1e6:.1f}m).\n"
                         f"Paper short at the day-1 close {e:.6g}. Stop-loss {e * (1 + STOP):.6g} (+30%). "
                         f"Planned exit at the close of {row['planned_exit']}.\n"
                         f"Size rule: 5% of capital in notional (e.g. $50 per $1,000), at most 20 positions open."))
        ledger.append(row)
    # update open positions
    for r in ledger:
        if r["status"] != "open":
            continue
        e, stop = float(r["entry_px"]), float(r["stop_px"])
        t_entry = calendar.timegm(time.strptime(r["entry_day"], "%Y-%m-%d")) * 1000
        for x in daily(r["coin"], t_entry + DAY):
            d = day_str(x["t"])
            if d <= r["entry_day"]:
                continue
            exit_px, reason = None, None
            if float(x["h"]) >= stop:
                exit_px, reason = max(stop, float(x["o"])) * (1 + SLIP), "stop-loss"
            elif d >= r["planned_exit"]:
                exit_px, reason = float(x["c"]), "30-day exit"
            if exit_px:
                f = funding_sum(r["coin"], t_entry + DAY, x["t"] + DAY)
                net = -(exit_px / e - 1) + f - COST
                r.update(status="closed", exit_day=d, exit_px=f"{exit_px:.8g}", funding=f"{f:.6f}",
                         net_return=f"{net:.6f}", reason=reason)
                closed = [float(z["net_return"]) for z in ledger if z["status"] == "closed"]
                msgs.append((f"Paper short closed: {r['coin']} {100 * net:+.1f}%",
                             f"{r['coin']}: {reason} on {d} at {exit_px:.6g} (entry {e:.6g}). Funding {100 * f:+.2f}%. "
                             f"Net {100 * net:+.1f}% on the position, {usd(50 * net, True)} per $1,000 of capital.\n"
                             f"Record so far: {len(closed)} closed, mean {100 * sum(closed) / len(closed):+.1f}%, "
                             f"{sum(1 for z in closed if z < 0)} losing. Review after 20 closed events (spec)."))
                break
    footer = "\n\nPaper-trading record of a pre-registered research rule; nothing was executed. Not investment advice."
    for subj, body in msgs:
        print(subj)
        if not dry:
            send(subj, body + footer)
    if not dry:
        KNOWN.parent.mkdir(exist_ok=True)
        KNOWN.write_text(json.dumps(known, indent=1, sort_keys=True))
        save_ledger(ledger)
    print(f"{len(coins)} coins, {sum(1 for r in ledger if r['status'] == 'open')} open, "
          f"{sum(1 for r in ledger if r['status'] == 'closed')} closed, {len(msgs)} messages")


if __name__ == "__main__":
    main()
