# NIFTY 50 & Indian Markets Trading Syllabus (Educational Reference)

> Disclaimer: Educational reference material only. Markets are uncertain and nothing is guaranteed. No strategy or indicator ensures profits. Always manage risk with a predefined stop-loss.

## 1. Market Basics and Order Types
Indian equities trade on NSE and BSE in cash (equity) segment and derivatives (F&O / NFO) segment. Normal NSE market hours are 9:15 AM to 3:30 PM IST (pre-open 9:00–9:15 AM IST), Monday to Friday excluding NSE holidays.
Common order types:
- Market Order: Executes immediately at the best available price; fast fill but high slippage risk in volatile options.
- Limit Order: Executes only at the specified price or better; recommended for NIFTY options to control fill price and slippage.
- Stop-Loss Limit (SL): Has both trigger price and limit price; protects downside but can remain unfilled on sudden gap jumps.
- Stop-Loss Market (SL-M): Triggers market execution (note: exchanges/brokers may restrict SL-M on certain option contracts; check current Angel One/NSE rules).
- Product types: CNC (delivery), MIS (intraday), NRML (positional F&O).
- Bid-Ask Spread & Liquidity: Prefer high-volume strikes (near ATM) with tight spreads.

## 2. Charges and Tax (India / NSE / NFO)
Every trade carries transaction costs that directly affect expectancy, especially in scalping or options:
- Brokerage: Fixed fee per executed order (varies by broker plan, commonly flat per order for discount brokers) or percentage.
- STT (Securities Transaction Tax): Levied by the government on sell side for options (on premium) and applicable equity delivery/intraday legs. Always verify current Budget/NSE rates before live trading.
- Exchange Transaction Charges: Charged by NSE on turnover (different rates for equity vs options).
- SEBI Turnover Charges: Small fee per crore of turnover.
- Stamp Duty: Charged on the buy side as per applicable state/central rules.
- GST: 18% charged on brokerage, exchange transaction charges, and SEBI charges (not on STT or stamp duty).
- Slippage: Hidden cost equal to the difference between expected signal price and actual fill price.
- Income Tax Basics (India): Intraday equity and F&O (including NIFTY 50 options) are generally treated as business income (speculative for intraday equity, non-speculative business income for F&O) under Indian tax rules, while delivery equity has STCG/LTCG rules. Maintain accurate contract notes and consult a CA for exact tax filing.

## 3. Candlesticks and Price Action
Each candlestick displays Open, High, Low, Close (OHLC) for a timeframe (1m, 5m, 15m, daily):
- Body shows conviction between open and close; wicks (shadows) show rejection of price levels.
- Key candlestick patterns:
  - Doji: Open and close nearly equal; signals indecision, strongest at key S/R levels.
  - Hammer: Small upper body, long lower wick after a decline; signals demand/rejection of lower prices.
  - Shooting Star: Small lower body, long upper wick after a rally; signals supply/rejection of higher prices.
  - Bullish / Bearish Engulfing: Larger candle completely engulfs the prior candle body; indicates momentum shift.
  - Morning Star / Evening Star: Three-candle reversal structure near swing lows or highs.
  - Inside Bar: Candle high and low sit completely within the previous mother candle; signals consolidation before a breakout.
Price action works best with context (trend, location at support/resistance, and volume confirmation), never in isolation.

## 4. Support and Resistance (S/R)
Support is a price zone where buying interest historically slows or reverses a decline. Resistance is a price zone where selling pressure historically caps a rally.
- Treat S/R as zones rather than exact single prices.
- Prior day High, Low, Close (PDH, PDL, PDC), opening range (first 15m/30m), swing highs/lows, and round psychological levels (e.g., NIFTY 24000, 24500, 25000) often act as strong zones.
- Role reversal: Broken resistance often turns into support on retest, and broken support can turn into resistance.
- Multi-timeframe alignment: Higher-timeframe S/R (Daily/15m) carries more weight than 1m micro levels.

## 5. Volume
Volume measures total contracts or shares traded during a candle and helps confirm whether a move has real participation.
- Breakouts supported by above-average volume (e.g. >1.5x 20-bar average) have higher follow-through probability than low-volume breakouts.
- Rising price on falling volume can warn of exhaustion or weak conviction.
- For NIFTY index spot itself, exchange spot volume is not directly traded; monitor futures volume or option strike volume/open interest (OI) for participation context.

## 6. Technical Indicators
Indicators summarize historical OHLCV data — they are lagging or descriptive tools, never guarantees:
- SMA / EMA (20, 50, 200): Simple and Exponential Moving Averages identify trend direction and dynamic support/resistance. EMA reacts faster to recent prices than SMA.
- RSI (14): Momentum oscillator (0–100). Readings above 70 often signal extended upside (not an automatic short); below 30 extended downside (not an automatic buy). Divergences can highlight weakening momentum.
- MACD (12, 26, 9): Difference between fast and slow EMAs with a signal line and histogram; tracks trend momentum shifts.
- Bollinger Bands (20, 2): Moving average with +/- 2 standard deviation bands. Narrow bands ("squeeze") show low volatility that often precedes expansion.
- ATR (14): Average True Range measures average volatility per candle. Useful for placing realistic volatility-adjusted stop-losses and position sizing.

## 7. Chart Patterns
Chart patterns reflect repeating battles between buyers and sellers:
- Double Top / Double Bottom: Two failed tests of a resistance or support level; confirmed only on breakdown/breakout of the neckline.
- Flag / Pennant: Tight counter-trend pause after a strong impulse move ("pole"); continuation setup upon breakout with volume.
- Range Breakout (Consolidation Box): Price bounces between horizontal support and resistance before decisively closing outside the box with volume confirmation.
Always wait for candle close confirmation and define invalidation (stop-loss) inside the pattern.

## 8. Fundamentals (Index & Macro Context for NIFTY 50)
For NIFTY 50 index options, stock-specific balance sheets matter less than macro and heavy-weight constituents:
- Heavyweight stocks (major banks, IT, energy/conglomerate constituents) drive a large share of NIFTY movement.
- Macro drivers: RBI monetary policy/repo rate, inflation (CPI), GDP, US Fed decisions, global indices, crude oil, USD/INR, and FII/DII net flows.
- Event risk: Union Budget, RBI policy days, quarterly earnings of heavyweights, and election results dramatically increase Implied Volatility (IV) and cause sharp gap risk or sudden IV crush after the event.

## 9. Risk Management
Risk management keeps you in the game when setups fail — which happens regularly in trading:
- Define a hard stop-loss before entering EVERY trade. Never enter an option trade without an exit/invalidation level.
- Risk per trade: Professional risk sizing commonly risks only a small fixed fraction (e.g., 0.5% to 1%) of capital per trade: `Quantity = floor(Risk Amount / |Entry - Stop Loss|)`.
- Risk-to-Reward (R:R) & Expectancy: `Expectancy = (Win Rate * Avg Win) - (Loss Rate * Avg Loss)`. Even a 40% win rate can be profitable with 2.5R winners after costs.
- Drawdown math: A 50% drawdown requires a 100% gain just to recover breakeven.
- Options-specific risk: Long options can lose 100% of premium rapidly due to theta decay and adverse moves. Never average down on losing option buys.

## 10. Trading Psychology
Most trading losses stem from emotional decisions rather than missing indicators:
- FOMO (Fear of Missing Out): Chasing extended candles far past the planned entry distorts R:R.
- Revenge Trading: Immediately increasing size or taking impulsive trades to recover a loss compounds drawdowns.
- Overtrading: Taking low-quality setups in choppy sideways markets bleeds capital via brokerage, STT, and theta decay.
- Loss Aversion: Cutting winners too early while letting losers run past stop-loss ruins expectancy.
- Discipline: Trade only predefined setups, follow your checklist, respect stop-losses, and step away after consecutive losses.

## 11. Options Basics (NIFTY 50 Options)
An option contract gives the buyer the right, not the obligation, to buy (Call / CE) or sell (Put / PE) the underlying index at a fixed strike price on or before expiry.
- Strike Moneyness (for CE): ITM (strike < spot), ATM (strike near spot), OTM (strike > spot). Opposite for PE.
- Option Premium = Intrinsic Value + Time Value (Extrinsic Value). OTM options have zero intrinsic value and are 100% time value.
- Key Greeks:
  - Delta: Approximate change in option price per 1-point move in NIFTY spot (ATM ~ 0.50).
  - Gamma: Rate of change of Delta; spikes near ATM close to expiry (sharp moves in both directions).
  - Theta: Time decay per day — erodes option buyer premium continuously, accelerating rapidly near expiry.
  - Vega: Sensitivity to Implied Volatility (IV). Buying options right before high-IV events risks "IV crush" even if direction is right.
- Expiry & Lot Size: Always fetch current NSE contract specs (lot size and expiry dates can be revised by NSE/SEBI circulars — never hardcode outdated lot sizes!).
- Buying vs Selling Risk: Option buying caps loss at premium paid but fights theta decay; option selling collects theta but carries very large/undefined loss risk without strict hedges and stop-losses.

## 12. Common NIFTY 50 Option Strategies (Educational)
- Directional Momentum / Breakout Buying (CE/PE): Enter ATM or slightly ITM option only when underlying breaks key S/R with momentum and tight invalidation.
- Mean Reversion / S/R Rejection: Enter reversal only after clear rejection candle + confirmation at major PDH/PDL/swing zones (avoid catching falling knives).
- Defined-Risk Spreads (e.g., Bull Call Spread, Bear Put Spread): Buying one strike and selling a further OTM strike reduces premium cost and theta decay while capping both max profit and max loss.
- Sideways Markets: Option buying suffers heavily in tight chop; staying flat ("no trade") is often the highest-expectancy decision.

## 13. Backtesting & Overfitting Prevention
Backtesting tests rule-based entries and exits on historical data before risking real money:
- Always include realistic brokerage, STT, exchange fees, stamp duty, GST, and slippage.
- Key metrics: Total Trades, Win Rate, Average R-multiple, Profit Factor, Expectancy, Max Drawdown, CAGR, and comparison against Buy-and-Hold.
- Out-of-Sample Testing: Split historical data into in-sample (development) and out-of-sample (unseen validation) to avoid curve-fitting/overfitting parameters.
- Minimum Sample Size: Avoid trusting strategies with very few trades (e.g., < 30 trades); statistical luck can mask negative expectancy.
- Beware look-ahead bias (never use future candles/high/low inside the current bar's signal).

## 14. Trade Journaling & Weekly Review
Every paper and live trade should be recorded consistently:
- Fields: Date/Time, Symbol/Strike, Side, Entry, Stop-Loss, Target, Qty, Strategy, Setup Reason, Charges, Result (Rs & R-multiple), and Emotion Note.
- Weekly Review: Check win rate, average R, total costs paid, best/worst setups, rule violations, and FOMO/revenge flags.
- Purpose: Improve process quality — focus on executing high-expectancy setups consistently rather than obsessing over a single trade outcome.
