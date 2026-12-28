# Perp simulator

An interactive simulator for leveraged perpetual futures trades on Hyperliquid (silver, gold, BTC, ETH and any other market). It shows the liquidation price, fees, funding over time, stop loss and take profit outcomes, and loads live prices and funding rates from Hyperliquid's public API.

Inputs are saved only in your own browser. This is a learning tool, not financial advice.

## Silver Thesis Tracker

The panel at the top of the page tracks the signals behind the 2027 silver thesis:

- **Live** (in the page): silver, gold and the dollar index from Hyperliquid's public API.
- **Daily** (GitHub Actions, weekdays ~8:15 AM New York): the 10-year real yield from FRED (Treasury as a fallback) and SLV's ounces in trust, saved to `data/signals.json`. No API keys needed.
- **Alerts**: when a signal crosses its trigger, the job opens a GitHub issue labelled `signal-alert`, and GitHub emails you about it.
- **Trigger levels**: edit `data/config.json`.
