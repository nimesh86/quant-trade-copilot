# Paper/backtest parity checkpoint

This commit is the reference checkpoint before moving strategy logic into the shared core. Keep this result unchanged so later shared-core runs can be compared and any behavior differences investigated.

## Reference run

- Result: `Top_1_CatBoost_t40_s40_h375.json`
- Model: `meta_catboost_NIFTY_t40_s40_h375.cbm`
- Instrument: NIFTY options; 65 units per lot; compounding enabled
- Period: 2026-11-01 through 2026-12-11
- Starting capital: ₹25,000
- Ending capital: ₹674,384.99
- ROI: 2,597.54%
- Maximum drawdown: ₹162,405.63 (40.15%)
- Trades: 115
- Candle rows in saved result: 10,003
- Option charges: disabled in this saved run

SHA-256 of the checkpoint files at creation:

- Result JSON: `417eb90a0cb9e52fcc971ff6e88924e83cb6b98144c8f18ff93330fc962fc6d0`
- Model: `9b37b041bcf9e44bd292d17db5c10791de622b1eb266d924f0340294b888715f`

The report is the parity reference, not a claim that the current live-paper and historical backtest implementations already produce identical trades. Use the same model and configuration for future comparisons, then explain any trade-level differences before accepting the shared-core migration.
