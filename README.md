# Hyperliquid funding-spike email alert

GitHub Actions runs `alert.py` every 30 minutes (`.github/workflows/alert.yml`). It emails
when a hedgeable Hyperliquid perp (main-dex coin, or xyz stock perp with a validated listed
share) with 24h volume of at least $5M has
predicted funding beyond +-200% a year, at most once per market per 24 hours. Each alert
carries the historical hedged payoff for that spike level, the trade legs, Kelly sizes per $1,000 of
capital (`sizing.json`), a liquidity-based maximum trade and the expected profit (`spike_payoff.json`, from the
event study in the parent project, `docs/RESULTS_20261019_funding_spikes.md`).

A second workflow (`.github/workflows/listing.yml`, daily) runs `listing_tracker.py`: a forward
paper-trading record of capped new-listing shorts (`docs/SPEC_listing_short_capped.md` in the
research project), with an email on each paper entry and exit and the ledger in
`state/listing_ledger.csv`.

A third workflow (`.github/workflows/hip4.yml`, every 3 hours) runs `hip4_collector.py`: forward
snapshots of HIP-4 BTC/ETH price contracts against Deribit-implied probabilities, with paper entries
and scoring (`docs/SPEC_hip4_vs_deribit.md` in the research project). It sends no email.

## Secrets (Settings -> Secrets and variables -> Actions)

- `SMTP_USER`: sending address, e.g. a Gmail address
- `SMTP_PASSWORD`: an app password for that account (Gmail: Google Account -> Security ->
  2-Step Verification -> App passwords), not the normal password
- `ALERT_TO`: address that receives alerts
- Optional `SMTP_HOST` (default smtp.gmail.com) and `SMTP_PORT` (default 465)

## Test

Actions tab -> funding-spike-alert -> Run workflow -> tick "Send a test email".
Locally: `python alert.py --dry-run` prints what would be sent without emailing.

## Stop

Actions tab -> funding-spike-alert -> "..." -> Disable workflow.

Research tool, not investment advice.
