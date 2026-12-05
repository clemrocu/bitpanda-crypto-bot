"""BTC swing session configuration: every parameter is explicit and overridable.

v1 defaults implement the founding decisions of 2026-12-05 (validated by
Clement): ~100 EUR budget, BTC only (0.99 % fee class), swing trend-following
on H4 candles, LONG ONLY (Bitpanda spot has no short side), ~2-6 trades/month.
The daily buy/sell volume cap lives on the dedicated API key itself
(set_trading_limit, 50 EUR/50 EUR), so the platform enforces the hard budget
even if this process goes wrong. dry_run defaults to True: no order is ever
sent until dry_run=false (the explicit go-live of Clement).
"""

from pydantic import BaseModel, Field


class SessionConfig(BaseModel):
    # identity
    session_name: str = "bitpanda-btc-swing"
    dry_run: bool = True            # default ON: no order is ever sent until dry_run=false

    # universe (long only: Bitpanda spot cannot short)
    symbol: str = "BTC"             # traded asset (Bitpanda symbol)
    fiat: str = "EUR"               # funding fiat

    # budget (the bot's whole scope: the MAIN EUR wallet balance, capped)
    max_notional_eur: float = 95.0  # one all-in position, ~100 EUR budget

    # market data (Yahoo BTC-EUR): 1h bars aggregated to H4 in code
    yahoo_symbol: str = "BTC-EUR"
    yahoo_interval: str = "1h"
    yahoo_range: str = "3mo"
    h4_bars_min: int = 210          # EMA200 needs 200 closed H4 bars + margin
    atr_period: int = 14

    # strategy selection: "daily" = EMA200 daily regime (validated on 10 y of
    # BTC-EUR: +6 772 % net, ~4.5 trades/year), "swing" = the H4 pullback
    # strategy (legacy dry-run, kept runnable for comparison)
    strategy_mode: str = "daily"
    # daily regime data: 1h bars aggregated to UTC-midnight days in code
    # (Yahoo's own 1d interval lags by hours; the 1h feed is fresh, so a
    # daily close is available within one poll of 00:00 UTC). 2 years of
    # history = ~730 closes, EMA200 fully converged.
    yahoo_daily_range: str = "2y"
    daily_bars_min: int = 200       # EMA200 warm-up floor for a live signal
    # daily data source: "fusion" = venue-native candles from Bitpanda
    # Fusion (needs the bitpanda_fusion secret bound; automatic fallback to
    # the Yahoo 1h aggregation on any read failure), "yahoo" = the 1h
    # aggregation only. The backtest's fusion_parity section tracks their
    # agreement so the choice stays grounded in measured data.
    daily_source: str = "fusion"
    fusion_pair: str = "BTC-EUR"

    # signal (H4 trend + pullback, LONG only)
    zone_atr: float = 1.5           # pullback zone depth below EMA20 (far edge)
    touch_atr: float = 0.4          # wick touch edge above EMA20 (near edge)
    swing_bars: int = 8             # structural stop: swing of the last 8 H4 bars
    stop_atr: float = 0.5           # stop buffer beyond the swing low
    tp_r_multiple: float = 3.0      # take profit at 3R (fees eat ~0.7R of it)
    min_stop_frac: float = 0.004    # stop distance sanity bounds (BTC noise)
    max_stop_frac: float = 0.06

    # exits / holding
    max_holding_days: int = 21      # time exit
    fallback_stop_frac: float = 0.06  # if entry-bar reconstruction fails

    # day guardrails (crypto trades 24/7, no session window)
    max_buys_per_day: int = 1
    daily_stop_pct: float = -0.02   # realized day P/L stop, fraction of the budget
    max_consec_losses: int = 2
    pause_after_losses_hours: int = 48
    cooldown_after_sell_hours: int = 12

    # costs (checked on the quote BEFORE accepting, platform truth)
    max_fee_frac: float = 0.012     # quote fee / price
    max_cost_frac: float = 0.015   # |price_with_fee - yahoo ref| / ref
    max_spread_of_stop: float = 0.10  # (cost vs ref) <= 10 % of the stop distance

    # trading limits cross-check (the key's own budget, read from the API)
    require_trading_limit: bool = True  # refuse to trade if the key has no limit

    weekdays: tuple[int, ...] = (0, 1, 2, 3, 4, 5, 6)  # 24/7 market
