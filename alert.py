"""Hyperliquid funding-spike email alert, run on a schedule by GitHub Actions.

Each run takes one snapshot of every live perp on every Hyperliquid dex (main and HIP-3) from
the public info API. A market alerts when it can be hedged (main-dex coin, or xyz stock perp with a
validated listed share), its 24h notional volume is at least MIN_VOL and its current predicted
funding is beyond +-THRESHOLD (annualised), unless it alerted in the last COOLDOWN_H hours.
Alerts are emailed in one message per run, with the historical payoff for the spike's level from spike_payoff.json (main-dex event study, 2023-05 to 2026-10, $5M volume,
net of 40 bp round-trip costs). state/last_alert.json records alert times between runs.

Environment (GitHub secrets): SMTP_USER, SMTP_PASSWORD, ALERT_TO; optional SMTP_HOST
(default smtp.gmail.com) and SMTP_PORT (default 465, SSL).
Usage:
  python alert.py            check and email any alerts
  python alert.py --dry-run  check and print instead of emailing; state is not changed
  python alert.py --test     send a test email
"""
import csv
import json
import os
import smtplib
import sys
import time
import urllib.request
from email.message import EmailMessage
from pathlib import Path

HERE = Path(__file__).resolve().parent
API = "https://api.hyperliquid.xyz/info"
THRESHOLD, MIN_VOL, COOLDOWN_H = 2.0, 5e6, 24
STATE = HERE / "state" / "last_alert.json"
PAYOFF = json.loads((HERE / "spike_payoff.json").read_text())
with open(HERE / "xyz_share_map.csv", newline="") as fh:  # only markets validated against share prices
    SHARES = {r["market"]: r["yahoo"] for r in csv.DictReader(fh)}
SIZING = json.loads((HERE / "sizing.json").read_text())
# xyz stock perps: hedged backtest on Samsung and SK hynix spikes (Feb-Oct 2026), mean net per trade
XYZ_HIST = {"net72_mean_bp": -69, "share_losing_72h_pct": 73}


def info(payload):
    for attempt in range(4):
        try:
            req = urllib.request.Request(API, data=json.dumps(payload).encode(),
                                         headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r)
        except Exception:
            time.sleep(5 * (attempt + 1))
    raise RuntimeError(f"info request failed: {payload}")


def snapshot():
    rows = []
    for d in info({"type": "perpDexs"}):
        dex = d["name"] if d else ""
        meta, ctxs = info({"type": "metaAndAssetCtxs", "dex": dex} if dex else {"type": "metaAndAssetCtxs"})
        for u, c in zip(meta["universe"], ctxs):
            if u.get("isDelisted"):
                continue
            try:
                rows.append({"coin": u["name"], "dex": dex or "main", "fund": float(c["funding"]) * 8760,
                             "prem": float(c.get("premium") or 0), "vol": float(c["dayNtlVlm"]),
                             "oi": float(c["openInterest"]) * float(c["markPx"]), "mark": float(c["markPx"])})
            except (TypeError, ValueError, KeyError):
                continue
    return rows


def hl_spot_pairs(rows):
    """Hyperliquid USDC spot pairs that track a main-dex perp (same or Unit-wrapped name, e.g. UBTC -> BTC,
    and a price within 3% of the perp mark, which rules out unrelated tokens sharing a ticker)."""
    marks = {r["coin"]: r["mark"] for r in rows if r["dex"] == "main"}
    meta, ctxs = info({"type": "spotMetaAndAssetCtxs"})
    tok = {t["index"]: t["name"] for t in meta["tokens"]}
    by_pair = {c["coin"]: c for c in ctxs}
    out = {}
    for u in meta["universe"]:
        base, quote = tok[u["tokens"][0]], tok[u["tokens"][1]]
        c = by_pair.get(u["name"])
        if quote != "USDC" or not c:
            continue
        for perp in {base, base[1:] if base.startswith("U") else None} - {None}:
            try:
                px, vol = float(c["markPx"]), float(c["dayNtlVlm"])
            except (TypeError, ValueError, KeyError):
                continue
            if perp in marks and marks[perp] > 0 and abs(px / marks[perp] - 1) < 0.03:
                if perp not in out or vol > out[perp]["vol"]:
                    out[perp] = {"pair": u["name"], "base": base, "vol": vol}
    return out


def payoff(f):
    side, a = ("pos" if f > 0 else "neg"), abs(f)
    for lo, hi in [(1, 2), (2, 3), (3, 5), (5, 10)]:
        if a < hi:
            return PAYOFF.get(f"{side}_{lo}_{hi}")
    return PAYOFF.get(f"{side}_10_inf")


def hedgeable(r):
    """Main-dex coins (spot of the same coin) and xyz stock perps with a share validated against prices.
    Private companies, unmapped xyz names and other HIP-3 dexes are skipped."""
    return r["dex"] == "main" or (r["dex"] == "xyz" and r["coin"].split(":", 1)[-1] in SHARES)


def describe(r):
    f = r["fund"]
    trade = "short perp + long spot/share" if f > 0 else "long perp + short spot/share (needs borrow)"
    name = r["coin"].split(":", 1)[-1]
    if r["dex"] == "main":
        hedge = "spot of the same coin"
    elif r["dex"] == "xyz":
        hedge = f"listed share {SHARES[name]}" if name in SHARES else "no mapped listed share (likely unhedgeable)"
    else:
        hedge = f"HIP-3 dex '{r['dex']}': check what can hedge it"
    p = payoff(f) if r["dex"] == "main" else None
    if p:
        hist = (f"History for this level ({p['events']} main-dex events): net over 72h mean {p['net72_mean_bp']:.0f} bp, "
                f"median {p['net72_median_bp']:.0f} bp, 5th percentile {p['net72_p05_bp']:.0f} bp, "
                f"lost money in {p['share_losing_72h_pct']:.0f}% of events; net over 24h mean {p['net24_mean_bp']:.0f} bp.")
    else:
        hist = ("Caution: for xyz stock perps the hedge waits for the share market to open. Past hedged spikes in "
                "Samsung and SK hynix (Feb-Oct 2026, entry at the next KRX close, 3-day hold, ~104 bp costs) lost money "
                "in 71-88% of cases.")
    return (f"{r['coin']}: funding {100 * f:+.0f}%/yr (current hour, predicted), premium {1e4 * r['prem']:+.1f} bp, "
            f"24h volume ${r['vol'] / 1e6:.1f}m, open interest ${r['oi'] / 1e6:.1f}m\n"
            f"  Trade: {trade}. Hedge: {hedge}.\n  {hist}\n" + plan(r, p))


def usd(x, cents=False):
    x = round(x, 2 if cents else 0)
    body = f"{abs(x):,.2f}" if cents else f"{abs(x):,.0f}"
    return f"-${body}" if x < 0 else f"${body}"


def plan(r, p):
    """Trade instructions and Kelly sizes per unit of capital, plus a liquidity-based maximum trade."""
    S = SIZING
    unit, lev, hold = S["unit_capital_usd"], S["perp_leverage"], S["hold_hours"]
    name = r["coin"].split(":", 1)[-1]
    long_spot = r["fund"] > 0
    liq_max = min(S["max_share_of_daily_volume"] * r["vol"], S["max_share_of_open_interest"] * r["oi"])
    liq = (f"  Liquidity maximum: about {usd(liq_max)} of position per leg (the smaller of "
           f"{100 * S['max_share_of_daily_volume']:.0f}% of 24h perp volume and "
           f"{100 * S['max_share_of_open_interest']:.0f}% of open interest). Larger trades move the price and funding "
           f"against you.")
    if r["dex"] == "xyz":
        return (f"  Sizing rule: 0 (no position). The hedged history for xyz stock perps is negative "
                f"(mean {XYZ_HIST['net72_mean_bp']} bp per trade, {XYZ_HIST['share_losing_72h_pct']}% losing), "
                f"so Kelly sizing gives zero.\n" + liq)
    k = S["full_kelly_long_spot"] if long_spot else S["full_kelly_short_spot"]
    max_deploy = lev / (lev + 1)                      # spot $1 + perp margin $1/lev per $1 of notional
    full, half = min(k, max_deploy), min(k / 2, max_deploy)
    n_full = full * unit
    side = "pos" if long_spot else "neg"
    spot = r.get("hl_spot")
    # gross historical return per $1 of notional, before costs; routes subtract their own costs
    gross = {key: p[key] / 1e4 + S["study_cost_bp"] / 1e4 for key in ("net72_mean_bp", "net72_median_bp", "net72_p05_bp")}
    lines = [f"  Hyperliquid spot: " + (f"yes, pair {spot['pair']} ({spot['base']}/USDC), 24h spot volume "
                                        f"${spot['vol'] / 1e6:.1f}m." if spot else "no USDC spot pair tracks this perp.")]
    lines.append(f"  Size per {usd(unit)} of capital (scale linearly): full Kelly {full:.2f}x = {usd(n_full)} per leg "
                 f"(perp margin {usd(n_full / lev)} at {lev}x isolated); half Kelly {half:.2f}x = {usd(half * unit)} "
                 f"per leg. Hold {hold}h, then close both legs.")
    ranked = []
    for rt in S["routes"]:
        if side not in rt["sides"] or (rt["needs"] == "hl_spot" and not spot):
            continue
        c = rt.get("cost_bp_by_side", {}).get(side, rt["cost_bp"]) / 1e4
        ranked.append((rt, n_full * (gross["net72_mean_bp"] - c)))
    ranked.sort(key=lambda x: (not x[0]["backtested"], -x[1]))
    lines.append(f"  Expected net profit per {usd(unit)} at full Kelly, by route (historical mean for this level):")
    for rt, exp in ranked:
        tag = "" if rt["backtested"] else " [not backtested: you also pay or receive that exchange's funding]"
        cost = rt.get("cost_bp_by_side", {}).get(side, rt["cost_bp"])
        note = f"; {rt['note']}" if rt.get("note") else ""
        lines.append(f"    {usd(exp, True):>8}  {rt['name']} (costs ~{cost} bp{note}){tag}")
    best = next((x for x in ranked if x[0]["backtested"]), None)
    if best:
        rt, exp = best
        c = rt.get("cost_bp_by_side", {}).get(side, rt["cost_bp"]) / 1e4
        if long_spot:
            where = (f"buy {usd(n_full)} of {spot['base']} on Hyperliquid spot ({spot['pair']})" if rt["needs"] == "hl_spot"
                     else f"buy {usd(n_full)} of {name} spot on the exchange")
            act = f"{where}, and short the same number of coins in the {r['coin']} perp on Hyperliquid"
        else:
            act = (f"long {usd(n_full)} of the {r['coin']} perp on Hyperliquid and borrow and sell the same number of "
                   f"{name} coins on a margin exchange (borrow fees not included)")
        lines.append(f"  Best backtested route: {rt['name']}. Per {usd(unit)}: {act}. Expected net profit "
                     f"{usd(exp, True)}, median {usd(n_full * (gross['net72_median_bp'] - c), True)}, 1-in-20 bad case "
                     f"{usd(n_full * (gross['net72_p05_bp'] - c), True)}.")
    spot_cap = S["max_share_of_spot_volume"] * spot["vol"] if spot else None
    lines.append(liq + (f" On Hyperliquid spot the limit is lower: about {usd(spot_cap)} "
                        f"({100 * S['max_share_of_spot_volume']:.0f}% of 24h spot volume)." if spot else "")
                 + f" At full Kelly {usd(liq_max)} corresponds to about {usd(liq_max / full)} of capital.")
    lines.append("    Expected profits are historical averages for this spike level, not a forecast; they exclude venue "
                 "failure, liquidation gaps, transfer delays and the price impact of large trades.")
    return "\n".join(lines)


def send(subject, body):
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = subject, os.environ["SMTP_USER"], os.environ["ALERT_TO"]
    msg.set_content(body)
    host, port = os.environ.get("SMTP_HOST") or "smtp.gmail.com", int(os.environ.get("SMTP_PORT") or 465)
    user = os.environ["SMTP_USER"].strip()
    # Gmail displays app passwords in groups of four; spaces and stray line breaks are not part of it
    password = "".join(os.environ["SMTP_PASSWORD"].split())
    if not password:
        raise SystemExit("SMTP_PASSWORD is empty")
    if not password.isascii():
        raise SystemExit("SMTP_PASSWORD contains non-ASCII characters; re-enter the app password")
    print(f"SMTP login to {host}:{port}, password length {len(password)}")  # length only, never the value
    with smtplib.SMTP_SSL(host, port, timeout=30) as s:
        try:
            s.login(user, password)
        except smtplib.SMTPAuthenticationError as e:
            raise SystemExit(f"SMTP login rejected ({e.smtp_code}): check the app password") from None
        s.send_message(msg)


FOOTER = ("\n\nThresholds: hedgeable markets only, |funding| >= 200%/yr, 24h volume >= $5M, "
          "one alert per market per 24h. "
          "Historical figures are hedged returns net of 40 bp round-trip costs and are not a forecast; "
          "the live rate is the predicted rate for the current hour and can fade before it settles. "
          "Research tool, not investment advice.")


def main():
    if "--test" in sys.argv:
        send("Hyperliquid spike alert: test", "Test message: the alert email works." + FOOTER)
        print("test email sent")
        return
    dry = "--dry-run" in sys.argv
    now = time.time()
    state = json.loads(STATE.read_text()) if STATE.exists() else {}
    rows = snapshot()
    hits = [r for r in rows if abs(r["fund"]) >= THRESHOLD and r["vol"] >= MIN_VOL and hedgeable(r)
            and now - state.get(r["coin"], 0) >= COOLDOWN_H * 3600]
    hits.sort(key=lambda r: -abs(r["fund"]))
    if hits:
        spots = hl_spot_pairs(rows)
        for r in hits:
            r["hl_spot"] = spots.get(r["coin"]) if r["dex"] == "main" else None
    print(f"{time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime(now))}: {len(rows)} markets, {len(hits)} new alerts")
    if not hits:
        return
    body = (f"Funding spikes at {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime(now))}:\n\n"
            + "\n\n".join(describe(r) for r in hits) + FOOTER)
    subject = "Hyperliquid funding spike: " + ", ".join(f"{r['coin']} {100 * r['fund']:+.0f}%" for r in hits[:4])
    if dry:
        print(subject + "\n\n" + body)
        return
    send(subject, body)
    for r in hits:
        state[r["coin"]] = now
    STATE.parent.mkdir(exist_ok=True)
    STATE.write_text(json.dumps(state, indent=1, sort_keys=True))
    print("email sent:", subject)


if __name__ == "__main__":
    main()
