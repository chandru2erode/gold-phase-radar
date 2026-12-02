# Gold Phase Radar

A one-page dashboard that places Gold BeES in one of four zones (Accumulate more, Accumulate, Hold, Trim). The zone comes from industry-wide Gold ETF flows (AMFI) and Gold BeES's price against its 10-month average.

## How it stays current

`.github/workflows/update.yml` runs `scripts/update.py` at 7:07 pm IST every weekday. The script:

1. Fetches Gold BeES NAV history from AMFI via `api.mfapi.in` (scheme 140088) and sets the current month to the latest NAV.
2. Downloads AMFI's monthly report for any finished month that is still missing (published around the 10th) and adds the Gold ETF net flow and AUM.
3. Commits `data/` if anything changed. GitHub Pages then republishes the site within a minute or two.

To refresh by hand, go to **Actions → Update gold data → Run workflow**.

## One-time setup

1. Push these files to the `main` branch.
2. **Settings → Pages → Build and deployment**: Source "Deploy from a branch", branch `main`, folder `/ (root)`.
3. **Settings → Actions → General → Workflow permissions**: "Read and write permissions".
4. Run the workflow once from the Actions tab to check it.

## Files

| Path | What it is |
|---|---|
| `index.html` | The page. It loads d3 from cdnjs and the data files below, and computes the zones in the browser. |
| `data/gold_flows.csv` | `month, nav, flow_cr, aum_cr` from Feb 2009. |
| `data/meta.json` | NAV date, last flow month, last refresh time. |
| `data/backtest.json` | Static backtest results (Jan 2012 to Nov 2026). |
| `scripts/update.py` | Data refresher. |
| `metals/index.html` | Fair-Value Monitor page for gold, silver, the Nifty 50 and the Nasdaq-100 (Chart.js from cdnjs). |
| `data/metals_config.json` | Bases, growth rates, gold premium and buy tiers for each asset. Edit this to change the strategy. |
| `scripts/metals.py` | Fair-value refresher (all three assets): writes `metals_daily.csv`, `metals_state.json/.csv`, `metals_series.json`. |

## Zone rules (checked in this order, using the previous month's data)

- **Trim:** a single month's inflow above 15% of Gold ETF AUM. Sell 25%.
- **Hold:** 3-month flow percentile (vs the trailing 36 months) at 30 or below **and** NAV below its 10-month average.
- **Accumulate more:** flow percentile at 60 or above. Deploy half of any parked cash.
- **Accumulate:** otherwise, normal SIP.

## Fair-Value Monitor (`/metals/`): gold, silver, Nifty 50, Nasdaq-100

Gold and silver spot (Stooq, fallback Yahoo futures), the Nifty 50 (Yahoo `^NSEI`), the Nasdaq-100 (Yahoo `^NDX`) and Gold BeES / Silver BeES / Nifty BeES / QQQM (Yahoo, fallback AMFI via mfapi) are refreshed by the same daily workflow.

- Each consolidation base is grown from its middle month at the long-run rate (15-20-year rolling returns: gold 8.0%, silver 7.6%, Nifty 50 and Nasdaq-100 price indices 12%). Base price = average of the 3 months around the middle month.
- Silver fair zone: average of the lower half to average of the upper half of the base projections.
- Gold fair zone: lowest recent-base projection × 1.15 to highest × 1.20 (central-bank premium).
- Nifty 50 fair zone: lowest to highest projection of the 2009-14, 2014-17, 2018-20 and 2021-23 bases. Tiers: bottom of zone, 12% and 20% below the average projection.
- Nasdaq-100 fair zone: 2021-23 and 2024-25 bases only (the 2010-19 bases project 40-50% below today because the index grew ~18% a year since 2009). Tiers: top of zone, bottom of zone, 20% below the average projection. QQQM triggers are in USD.
- Buy tiers are fixed points of the zone; ETF triggers = USD level × (ETF price ÷ metal price).
- The script exits non-zero (failed run, GitHub emails you) if prices are over 5 days old, a day moves over 15%, or the ETF ratio jumps over 8%. A status change opens a GitHub issue.

This is a backtested guide, not investment advice.
