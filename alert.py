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
                             "oi": float(c["openInterest"]) * float(c["markPx"])})
            except (TypeError, ValueError, KeyError):
                continue
    return rows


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


def usd(x):
    x = round(x)
    return f"-${-x:,}" if x < 0 else f"${x:,}"


def plan(r, p):
    """Trade instructions, Kelly sizes and expected profit for the configured capital."""
    S = SIZING
    cap, lev, hold = S["capital_usd"], S["perp_leverage"], S["hold_hours"]
    name = r["coin"].split(":", 1)[-1]
    long_spot = r["fund"] > 0
    if r["dex"] == "xyz":
        return (f"  Sizing rule: 0 (no position). The hedged history for xyz stock perps is negative "
                f"(mean {XYZ_HIST['net72_mean_bp']} bp per trade, {XYZ_HIST['share_losing_72h_pct']}% losing), "
                f"so Kelly sizing gives zero.")
    k = S["full_kelly_long_spot"] if long_spot else S["full_kelly_short_spot"]
    max_deploy = lev / (lev + 1)                      # spot $1 + perp margin $1/lev per $1 of notional
    vol_cap = S["max_share_of_daily_volume"] * r["vol"]
    sizes = {"Full Kelly": min(k, max_deploy) * cap, "Half Kelly": min(k / 2, max_deploy) * cap}
    sizes = {lab: min(v, vol_cap) for lab, v in sizes.items()}
    if long_spot:
        legs = (f"buy {{n}} of {name} spot (Hyperliquid spot if listed, otherwise a centralised exchange) and "
                f"short {{n}} of the {r['coin']} perp on Hyperliquid at {lev}x isolated margin ({{m}} margin)")
    else:
        legs = (f"long {{n}} of the {r['coin']} perp on Hyperliquid at {lev}x ({{m}} margin) and borrow and sell "
                f"{{n}} of {name} spot (needs a margin account that lends {name}; borrow fees not included)")
    lines = [f"  Sizing for capital {usd(cap)} (edit sizing.json), hold {hold}h then close both legs:"]
    for lab, n in sizes.items():
        exp = n * p["net72_mean_bp"] / 1e4
        med = n * p["net72_median_bp"] / 1e4
        bad = n * p["net72_p05_bp"] / 1e4
        lines.append(f"    {lab}: " + legs.format(n=usd(n), m=usd(n / lev))
                     + f". Expected net profit {usd(exp)} (median {usd(med)}, 1-in-20 bad case {usd(bad)}).")
    if vol_cap < min(k, max_deploy) * cap:
        lines.append(f"    Capped at {100 * S['max_share_of_daily_volume']:.0f}% of 24h volume ({usd(vol_cap)}).")
    lines.append("    Expected profits are historical averages for this spike level after 40 bp costs, not a forecast; "
                 "they exclude venue failure, liquidation gaps and transfer delays.")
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
