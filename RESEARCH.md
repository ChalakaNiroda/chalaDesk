# Research notes — what changed and why

## Where the live desk stands (2026-12-17)

- **Universe:** the three rule sleeves only scan the 7-coin watchlist. The
  `llm6role1h` sleeve's Scout screens the full **COIN USDT-perpetual** universe
  (656 symbols; stock/commodity/index contracts are excluded), keeps those with
  ≥$50M 24h quote volume (≈39) and |24h move| ≤20% (≈37), shortlists the top 24
  movers + top 16 by volume, evaluates ≤32 on 1h move/volume/ATR, and sends the
  top candidate to the LLM chain. Watchlist coins were selected from a 203-coin
  liquid scan.
- **Sleeve kill switch**: a sleeve is auto-disabled after `sleeve_kill_streak`
  (3) consecutive losses or `sleeve_kill_loss_usd` ($1.00) cumulative loss; it
  stays off until its `sleeve_off:<name>` meta key is removed.
- **Let winners run**: trailing stop now starts at **+2R** (`trailing_after_r: 2.0`)
  instead of +1.5R; breakeven is still +1R. This addresses the observed
  small-winner/full-loser asymmetry.
- **Trained-model gate** (`model_gate`): loads `runtime/signal_model_v2.json`,
  scores every tournament signal with the same 42 features used in training
  (shared `chaladesk/signal_features.py`). It stays **shadow-only** until the saved
  artifact declares `eligible` (verified OOS accuracy > 50% and ≥300 samples) —
  see [MODEL_ACCEPTANCE.md](MODEL_ACCEPTANCE.md). When eligible it vetoes signals
  with probability < 0.40.
- **Live test mode (2026-12-26):** `pipeline.mode = "tournament"` — six sleeves run
  side by side, each with **max 1 open position**:
  - `llm6role1h`, `llm6role30m`, `llm6role15m` — the six-role LLM pipeline on 1h,
    30m and 15m bars. Each has its own one-position cap, cooldowns, kill switch and
    PnL; all three run first each cycle and share the same auto-scan universe.
  - `trend4h`, `breakout4h`, `meanrev4h` — deterministic rule sleeves on the 7-symbol
    watchlist.
  Global cap is **3 open positions** (at ~$13 equity and $5 minimum notional, a 4th
  position cannot be margined within the 3× leverage cap). With three LLM sleeves,
  they can occupy all three slots; rule sleeves wait for a free slot. A sleeve is kept or
  killed by its own live results — not by backtest promises. The LLM/trained model
  remains shadow-only until it passes [MODEL_ACCEPTANCE.md](MODEL_ACCEPTANCE.md).
- Active strategy (before tournament): `rule_trend` — 4h EMA-stack trend rule on a 7-symbol watchlist
  (2 positions max): **SOL, LDO, EGLD, IRYS, AERO, ALLO, BIGTIME**, ranked by
  validation score. Chosen from a scan of **174 liquid COIN perpetuals** (≥$3M 24h
  volume, ≥180d history; 515 COIN perps total — the rest were excluded as
  illiquid/new). Selection requires both 30-day and 15-day walk-forwards ≥58%
  positive windows, PF ≥1.05 on both, and a separate holdout on the oldest 40 days
  with PF ≥1.0.

  | Symbol | PF 30d/15d | Positive windows | Holdout PF |
  |---|---|---|---|
  | SOL | 1.39 / 1.46 | 5/6, 8/12 | 2.06 |
  | LDO | 1.33 / 1.37 | 4/6, 9/12 | 1.26 |
  | EGLD | 1.27 / 1.23 | 4/6, 9/12 | 1.45 |
  | IRYS | 1.22 / 1.27 | 5/6, 9/12 | 1.30 |
  | AERO | 1.17 / 1.19 | 5/6, 8/12 | 1.50 |
  | ALLO | 1.14 / 1.15 | 4/6, 8/12 | 1.18 |
  | BIGTIME | 1.10 / 1.15 | 4/6, 10/12 | 1.04 |

  Removed: **WLD** (15-day consistency fell to 6/12 in the all-coin scan) and
  **ATOM** (holdout PF 0.60). STRK passed the windows but failed holdout (0.75).
  LTC/BTC/ETH/LINK/BCH have min notional $20–$50 > $6 cap.
  This is still in-sample selection across 174 symbols; holdout is only 40 days.
  Re-run `python scan_watchlist.py --top 0 --min-volume-m 3 --min-age-days 180`
  periodically; treat the list as a shortlist, not proof.
- Quiet periods are normal: SOL's walk-forward made ~84 trades over 200 days
  (≈0.42/day), so 12 hours with no signal has an expected ~0.2 trades.
- Performance since switching to rule_trend: **3 closed trades, 1 win, net −$0.2907**.
  The older 6-role 1h pipeline accounts for 37 trades and **−$1.1721**.
- Total closed: 40 trades, exchange net **−$1.4628**, wallet ~$13.53.
- Prediction has exactly **1 closed sample** (0.58 → loss). That is not enough to
  judge it; calibration is now recorded and can be measured with
  `python -m chaladesk calibration --environment live`.

The earlier "+$0.28" was a small winning cluster, not evidence of an edge. With a
~42% win rate, a 2-loss streak in 3 trades is expected noise (probability ≈ 20% for
0 wins, ≈ 42% for exactly 1 win).

## What we took from Tauric Research / TradingAgents

References:

- <https://github.com/TauricResearch/TradingAgents>
- <https://arxiv.org/abs/2412.20138> (TradingAgents: Multi-Agents LLM Financial Trading Framework)

TradingAgents (the paper/repo) describes a firm-like LLM structure: specialist
analysts, **Bull vs Bear researchers debating a thesis**, a research manager, a
trader, a risk team, and a portfolio manager, with persistent decision logs and
reflection on realised outcomes. The current Tauric README positions the product as
research, not order execution.

We adopted the parts that fit a small crypto-perp desk:

| TradingAgents idea | Our implementation |
|---|---|
| Bull/Bear researcher debate | `PredictionAgent` now runs `BULL_SYSTEM` and `BEAR_SYSTEM` before the judge |
| Research manager / trader synthesis | `PREDICTION_SYSTEM` judge sees both cases and returns direction + calibrated probability |
| Memory / reflection | Prediction payload includes recent symbol trades, recent wins/losses, open positions, and prediction calibration stats |
| Macro context | BTC 4h trend/momentum/volatility passed to the predictor |
| Risk team + PM | Deterministic `RiskEngine` + `LiveBroker` guards — **not** an LLM (money rules stay in code) |

We did **not** adopt equity-specific fundamentals (filings, earnings, DCF) or a
three-way LLM risk debate. Crypto perps at $6 notional do not need an LLM deciding
size; deterministic caps are safer. We also did not wire in execution from any
external repository — all orders still go through this desk's own guarded broker.

Other open-source reference checked: <https://github.com/virattt/ai-hedge-fund>
(agent-per-investor + risk manager + portfolio manager). Its lesson is the same:
separation of research/opinion from risk/execution.

## Model routing

- Default fast chain for News / Chart / Skeptic:
  `poolside/laguna-xs-2.1` → `nvidia/nemotron-3-ultra-550b-a55b` →
  `nvidia/nemotron-3.5-lightning-30b-a3b`. (`meta/muse-glimmer-30b` was removed
  after returning HTTP 410; timeout raised 20s→45s because Ultra occasionally
  needs >20s on a full research prompt.)
- **Prediction:** `nvidia/nemotron-3.5-lightning-30b-a3b` via NVIDIA NIM. Ultra was
  retired (HTTP 404) on 2026-12-24, so the live chain is now lightning → poolside;
  lightning is primary for speed, poolside is the fallback.
  Verified available on the free NVIDIA key: direct JSON test 0.6–1.1s; full
  Bull+Bear+judge chain on live SOL data ≈ 17–34s with thinking disabled. The free
  tier is occasionally flaky (503s, timeouts, and HTTP 400
  `DEGRADED function cannot be invoked`), so failing models are cooled down for
  180s and the gate fails closed. The 400 body is now preserved in logs so a
  degraded upstream is distinguishable from a bad request.
- `prediction_thinking` is `false` by default for latency; set it to `true` if you
  want slower, more deliberate forecasts.
- The prediction gate is now **soft** (`prediction_mode: "soft"`), because as a hard
  veto it systematically blocked the trend rule: the rule buys strength, while the
  predictor reads strength as "overbought/late". It has zero calibration so it cannot
  be trusted as an absolute veto. Soft mode still vetoes **strong opposite conviction**
  (`direction != proposal` and `p >= 0.60`) or **very low probability** (`p < 0.35`);
  a `flat` 0.38–0.42 forecast no longer blocks a valid trend trade. Strict veto mode
  remains available with `prediction_mode: "veto"`. The payoff-aware formula below
  applies in strict mode.
- The prediction gate (strict mode) requires direction agreement and a **payoff-aware** probability:
  `required = max(0.40, stop/(stop+take) + 0.05)`. For the 3% stop / 6% target
  (breakeven ≈33%) that means **≥ 0.40**. The earlier 0.60 bar was a mathematical
  mistake: it demanded a 60% win rate when a 2R trade only needs ~33%. Two
  independent Ultra forecasts of the current SOL setup gave 0.42 and 0.48, so the
  0.40 bar lets a genuine 2R setup trade without pretending the forecast is exact.
- **Stop-vs-ATR guard** in `rule_trend`: skip a signal when
  `stop_pct < 0.9 × ATR%` (`rule_min_stop_atr_ratio: 0.9`). With the 3% stop cap
  this skips WLD/EGLD while their ATR is ~4–5.5% (the stop would sit inside noise),
  while SOL at ~2.4% ATR still qualifies. This prevents wasting a prediction call on
  a structurally doomed stop.

## Trained signal-model study (2026-12-22)

Built `train_signal_model.py` to test whether a model trained on our own data can
predict take-before-stop better than the raw rule.

- Dataset: **11,846** ATR-guard-eligible signals across **192** liquid COIN perps
  (250 days), 26 features (EMA distances/slope, RSI, ATR, returns, range, volume z,
  stop/ATR ratio, BTC regime). Label = take-profit hit before stop-loss. EOD
  unresolved signals excluded.
- Baseline: win rate **35.3%**, average R **0.00** (breakeven at 2R is 33.3%).
  Long: 33.3% / −0.04R; short: 36.5% / +0.06R.
- Walk-forward logistic (expanding time folds, no shuffle):
  - AUC **0.481**; Brier **0.249** vs base-rate Brier **0.226** (worse than a
    constant probability).
  - At p ≥ 0.40: n=3,141, win 32.1%, avgR **−0.075R** — gating was worse than taking
    every signal.
  - Simpler models: `btc_vol24` alone AUC 0.518; regime/setup models 0.48–0.49.
  - Small MLP: AUC **0.491**, Brier 0.288 — no nonlinear signal either.
- Watchlist subset (SOL/LDO/EGLD/IRYS/AERO/ALLO/BIGTIME) shows 43.2% win and
  +0.258R average, but that is **selection bias** — those seven were chosen using
  the same data. OOS model AUC on that subset is only 0.494.
- Conclusion: no trained edge in this feature set. The LLM was not the root cause;
  the current 4h EMA setup has no reliable generalizable predictive signal. A paid
  LLM would add cost/reliability, not alpha. Next edge work needs different data
  (order flow, OI, funding, liquidations, cross-asset) or a different strategy,
  validated on a true holdout.

### v2 enrichments (taker flow, funding, ETH, time)

Extended `Candle` with Binance taker-buy fields and added full-period features:
taker buy ratio (1/6/24 bars), quote-volume ratio, taker trend, funding rate and
3-day funding, ETH regime, hour-of-day / day-of-week. Retrained on 11,891 signals
(192 symbols, 42 features).

- Walk-forward AUC **0.496**; Brier 0.240 vs base 0.227.
- Gate p≥0.40: win 35.3%, avgR +0.022R (baseline 34.8%, +0.005R) — negligible.
- High-confidence tail p≥0.60: 256 trades, 41.4% win, +0.204R, but inconsistent:
  fold1 +0.13R (n=100), fold2 −0.041R (n=15), fold3 none, fold4 +0.283R (n=141).
- On the 7-symbol watchlist, only 8 high-confidence OOS signals — too few to trust.
- v2 still not wired into live trading. More rows alone won't fix the missing
  predictor: need open interest, long/short ratios, liquidations, order-book
  imbalance, cross-sectional breadth, or a different setup.

### v3 experiments (breadth and positioning)

- **v3a cross-sectional breadth**: added 6 features from a top-30 coin panel
  (fraction up, mean/dispersion of 24-bar and 6-bar returns, market-minus-BTC).
  48 features, 11,891 signals. OOS AUC **0.510**, Brier 0.2405; gate p≥0.40:
  3,024 trades, 35.9% win, +0.040R (baseline 34.8%, +0.005R). Univariate breadth
  AUCs were all 0.49–0.51. No meaningful edge.
- **v3b open interest + long/short positioning**: Binance only retains ~30 days for
  `/futures/data/*` (180 four-hour points); 137 symbols, 1,065 signals, 13 features
  (OI level/change/z-score, global/top-account/top-position long-short ratios,
  taker long/short ratio and changes). Recent 30 days were a losing regime
  (baseline 27.8% win, −0.203R). OI-only OOS AUC **0.497**, gate p≥0.40: 26.0% win,
  −0.257R; base+OI AUC 0.483, Brier 0.343. No edge.
- **Conclusion after three feature families**: price/indicators (v1), taker flow +
  funding + ETH regime (v2), and breadth/OI/positioning (v3) all fail to produce a
  reliable out-of-sample edge. The bottleneck is missing predictive signal, not
  row count or model complexity. Do not wire these models into live trading and do
  not scale the current setup without new evidence. Metrics:
  `runtime/signal_model_v3_metrics.json`.

## ATR-adaptive stop experiment (2026-12-23)

Tested whether letting high-volatility movers trade with a wider stop fixes the
"movers are ATR-blocked" problem:

- Baseline: fixed 3% stop / 6% target, ATR guard 0.9×ATR.
- Adaptive: `stop = 1.6×ATR` (0.6–10%), `take = 2×stop`, same 0.9×ATR guard,
  same risk sizing, 1% risk, $6 cap.
- Walk-forward on the full liquid universe: **205 symbols, 1,229 30-day windows**.

| Variant | Trades | Win rate | Avg R | PF | Positive windows | Total PnL |
|---|---:|---:|---:|---:|---:|---:|
| Fixed 3% | 11,978 | 36.4% | +0.027R | 1.042 | 563/1229 | +$49.42 |
| Adaptive 1.6×ATR | 11,441 | 37.0% | +0.029R | 1.029 | 608/1229 | +$63.38 |

Adaptive is barely different: +0.002R per trade, +1.3pp win rate, **lower** PF and
larger drawdowns on the 7-coin sample (e.g. ALLO 5.2% → 16.3%, BIGTIME 6.8% → 13.6%).
Both variants are ~breakeven after fees. Not worth switching live; the missing
piece is still predictive edge, not stop placement. Files: `test_adaptive_stop.py`,
`runtime/adaptive_stop_metrics.json`.

## Multi-strategy scan (2026-12-23)

Full liquid universe, 4h, 1,217 rolling 30-day windows, 203 symbols; same risk
settings and fee/slippage model:

| Style | Trades | Win rate | Avg R | PF | Positive windows | Total PnL |
|---|---:|---:|---:|---:|---:|---:|
| **trend** (current) | 12,255 | 36.4% | +0.024R | **1.037** | 563/1217 | +$45.52 |
| **breakout** | 3,721 | 34.7% | −0.014R | 0.979 | 388/1217 | −$7.99 |
| **meanrev** | 1,341 | 26.5% | −0.255R | 0.666 | 197/1217 | −$51.29 |

The promising breakout results on the selected 7 coins were selection bias:
across 203 symbols breakout and mean-reversion are negative. Running multiple
strategies with these styles would mostly multiply losing trades. Multi-strategy
is only worth building when each sleeve has positive OOS expectancy and low
correlation; we do not have that yet. Files: `scan_styles.py`,
`runtime/style_scan.json`.

## v4: two-year history (2026-12-24)

Built a 2-year dataset by paginating 4h klines and funding history (4,379 bars
per symbol, Jan 2025 → Dec 2026). 206 symbols attempted; **193 produced signals**:
**24,837 signals**, 42 features, same trend label (TP before SL). Walk-forward
4 test folds; 19,870 OOS signals.

| Metric | Result |
|---|---:|
| Baseline win rate | 34.1% |
| Baseline avg R | −0.014 |
| OOS AUC | 0.505 |
| Brier | 0.2335 |
| Gate p≥0.40 | 6,653 signals, **33.8% win**, −0.024R |
| Gate p≥0.50 | 1,759 signals, 37.2% win, +0.078R |
| Gate p≥0.55 | 866 signals, 37.9% win, +0.099R |
| Gate p≥0.60 | 376 signals, **39.9% win**, +0.159R |

The high-confidence tail is tempting but **not consistent**: p≥0.60 by fold —
fold 1: 44.2% (n=251), fold 2: 32.0% (n=122), fold 3: n=2, fold 4: n=1. It is
driven by the first fold. Accuracy still never reaches the 50% bar; the 2-year
model is **not eligible** and remains shadow-only. More history alone did not
produce a reliable edge. Artifacts: `runtime/signal_model_2y*`,
`runtime/signal_model_2y_summary.json`.

## ORB port from day-trader-skill (2026-12-24)

Ported the repo's opening-range breakout to crypto 5m data: 15-minute range,
long trigger on the first 5m close above the range high, stop at range midpoint,
2R target, flat by session end, 5 bps fee + 2 bps slippage each side, long-only.
30 liquid COIN perps, 90 days, 25,919 5m bars per symbol.

| Variant | Trades | Win rate | Avg R | PF | Months positive |
|---|---:|---:|---:|---:|---:|
| US open 09:30 ET, all signals | 1,835 | 31.0% | −0.352R | 0.58 | 0/4 |
| US open, one-open portfolio | 333 | 34.2% | −0.226R | 0.71 | 1/4 |
| 00:00 UTC, all signals | 2,405 | 30.8% | −0.426R | 0.55 | 0/4 |
| 00:00 UTC, one-open portfolio | 548 | 29.7% | −0.401R | 0.56 | 0/4 |

Key reason: 15-minute ranges on BTC/ETH are often only ~4 bps wide, while
round-trip costs are ~14 bps — costs alone are 3–4R on those trades. Filtering
to wider ranges (risk ≥1%) makes UTC pooled slightly positive (+0.073R, n=413,
39% win), but the one-open portfolio is **−0.166R (n=215)** and monthly results
are inconsistent (Sep −5.1, Oct +33.2, Nov +11.9, Dec −10.1). US-open stays
negative at every filter. **Not added live.** Files: `test_orb_crypto.py`,
`runtime/orb_backtest.json`, `runtime/orb_summary.json`, repo copy in
`external/day-trader-skill` (MIT).

## Strategy expansion (2026-12-27)

`breakout4h` and `meanrev4h` are disabled (`enabled: false`) after 0 live trades and
negative broad walk-forwards. Active sleeves are the three LLM sleeves
(`llm6role1h/30m/15m`) and `trend4h`.

### Funding-rate carry / extreme-funding fade

30 liquid coins, 2 years of 8h data, hold 24/48/72h, stop 4/6%, 5 bps fee + 2 bps
slip, one-open portfolio. Symmetric z-score fade: best one-open avg R **+0.062**
(n=474), first/second half −0.03/+0.05, 11/24 positive months — no robust edge.

Long-only when funding is extremely negative (≤ −0.08% per 8h), hold 72h, stop 5%:

| | n | Win | Avg R | PF |
|---|---:|---:|---:|---:|
| All signals | 1,042 | 42.6% | +0.215 | 1.63 |
| One-open portfolio | 270 | — | **+0.259** | 1.716 |

But this is regime-dependent: first/second half ~0.00/+0.43; 14/24 positive months;
2026-05/06 supplied most of the gain, while 2026-07/08 were clearly negative. Not
added live — kept as a research/paper candidate. Files: `test_funding_carry.py`,
`runtime/funding_carry_results.json`, `runtime/funding_carry_summary.json`.

### Cross-sectional momentum

30 and 60 liquid coins, 2 years of 8h data, rebalance 1d/2d/7d, lookback 3d/7d/14d/30d,
top/bottom 1–2, funding included, fees/slippage. **Short leg was consistently
negative**, so the only interesting side is long-only.

| Universe / variant | n | Avg net/trade | PF | Halves | Months+ |
|---|---:|---:|---:|---|---:|
| 30 coins, 14d lookback, 7d rebalance, K=1, no stop | 102 | +12.13% | 2.78 | +3.08 / +21.18 | 14/24 |
| 60 coins, 30d lookback, 7d rebalance, K=1, no stop | 99 | +5.07% | 1.54 | +4.88 / +5.26 | 13/23 |
| 60 coins, same, stop 5% | 99 | −0.94% | 0.78 | +0.17 / −2.03 | 9/24 |
| 60 coins, same, stop 8% | 99 | −2.21% | 0.65 | −1.31 / −3.09 | 10/24 |

Adding a realistic stop destroys the 30-day edge; without a stop it is unhedged
and the 30/60-coin universe is **selected by current volume** (survivorship /
look-ahead; magnitudes inflated, e.g. 2026-05/06 alt squeeze). Not added live;
kept as a research/paper candidate. Files: `test_xsmom.py`,
`runtime/xsmom_results.json`, `runtime/xsmom_60_results.json`,
`runtime/xsmom_summary.json`.

### Volatility squeeze breakout — **added live as `squeeze8h`**

2 years, 60 liquid coins, 8h bars. Squeeze = 20-bar Bollinger bandwidth in bottom
25% of last 120 bars AND ATR% in bottom 35%. Trigger = close beyond prior 20-bar
high/low. Stop 2×ATR, target 2R, max hold 36 bars (12 days), fees/slippage/funding
included.

| | n | Avg R | PF | Notes |
|---|---:|---:|---:|---|
| All signals | 1,162 | +0.090 | 1.15 | halves +0.17 / +0.01 |
| One-open portfolio | 105 | **+0.297** | **1.59** | 17/23 months positive; long +0.37 (48), short +0.23 (57) |

No single symbol/month drove it. Still a 60-current-volume universe (survivorship
bias), so treat it as experimental. Added as `squeeze8h`: auto-scans top 60 coins
at 8h closes, stop 2ATR / 2R target / 12-day hold, 0.75% risk, 1.5% entry-drift
allowance, max 1 position. Scan runs in parallel (~11s vs 224s sequential).
Files: `test_squeeze.py`, `chaladesk/squeeze.py`, `runtime/squeeze_results.json`,
`runtime/squeeze_summary.json`.

### Higher-timeframe swing trend — **1d added live as `swing1d`**

60 coins, 2 years, trend rule on 8h and 1d bars. Fixed 3% stop is unusable on 1d
(ATR guard skips almost everything: 17 trades). ATR-adaptive stops (1.6×ATR, 2R):

| Variant | n | All avg R | PF | One-open n | One-open avg R | PF | Halves | Months+ |
|---|---:|---:|---:|---:|---:|---:|---|---:|
| 8h adaptive | 4,943 | +0.050 | 1.08 | 178 | +0.099 | 1.16 | +0.02/+0.08 | 15/24 |
| **1d adaptive** | 1,802 | +0.095 | 1.15 | 93 | **+0.235** | **1.40** | +0.05/+0.14 | 14/22 |
| 1d fixed 3% | 17 | −0.155 | 0.79 | 10 | — | — | — | — |

8h adaptive is only marginal; 1d adaptive is positive in both halves with 14/22
positive months. Added as `swing1d`: auto-scans top 60 coins at 1d closes, stop
1.6×ATR, target 2R, no time stop, 0.75% risk, max 1 position. Caveat: 60-current-
volume universe (survivorship), n=93 one-open trades. Files: `test_htf_trend.py`,
`runtime/htf_trend_results.json`, `runtime/htf_trend_summary.json`.

### BTC regime overlay — **volatility block applied**

BTC 1d regime: close vs EMA50, 20-day return, 20-day annualized realized volatility.
Tested as an overlay on 8h/1d swing and squeeze:

| Family | Filter | One-open n | One-open avg R | PF |
|---|---|---:|---:|---:|
| squeeze8h | baseline | 105 | +0.297 | 1.59 |
| squeeze8h | BTC vol block | 82 | **+0.404** | **1.86** |
| squeeze8h | BTC trend align | 84 | +0.109 | 1.19 |
| swing1d | baseline | 93 | +0.235 | 1.40 |
| swing1d | BTC vol block | 64 | **+0.302** | **1.53** |
| swing1d | BTC trend align | 92 | +0.179 | 1.30 |
| 8h swing | baseline | 178 | +0.099 | 1.16 |
| 8h swing | BTC align | 162 | −0.023 | 0.97 |

BTC trend alignment hurt squeeze/8h; **blocking new entries when BTC 20-day
annualized volatility is in the top 20% (48.8%)** improved both auto-scan sleeves.
Overlay applied to `squeeze8h` and `swing1d`. Initially set to 48.8% (top 20%);
on 2026-12-29 it was raised to **65%** after a sensitivity check: at 65%,
`squeeze8h` one-open is +0.274R/PF 1.52 (n=95) and `swing1d` +0.252R/PF 1.43
(n=76), both still positive, and it allows trading at the then-current BTC vol of
62.9%. Files: `test_btc_filter.py`, `runtime/btc_filter_results.json`,
`runtime/btc_filter_summary.json`.

### Pairs ratio mean-reversion (ETH/BTC, SOL/BTC) — **not added**

Log-ratio z-score reversion on 8h and 1d bars, 2 years; equal-notional legs;
funding both legs; fees/slippage; entry |z|≥1.5/2/2.5; exit |z|≤0.25, z-stop
3.5/5, max hold 40 bars.

- **ETH/BTC: negative** at both 8h and 1d.
- **8h: no robust candidate** (no configuration with both halves positive and
  enough trades).
- Only **1d SOL/BTC** 20-bar lookback, entry z≥1.5, z-stop 3.5: 27 trades,
  51.9% win, +0.53%/trade, PF 1.38, halves +0.49/+0.57, 11/21 positive months.

That is one pair, ~1 trade/month, and 27 trades — too thin to justify two live
slots. Not added; research candidate. Files: `test_pairs.py`,
`runtime/pairs_results.json`, `runtime/pairs_summary.json`.

## LLM ATR-stop replay (2026-12-28)

Replayed 369 logged LLM chart candidates over 5 days (55 symbols, 5m bars, 12h
timeout, fees/slippage). Stop variants: chart's own (capped at 3%), or
`clamp(mult×ATR, 0.4, 8%)` with target 1.5R/1.8R/2R.

| Variant | n | Win | Avg R | PF |
|---|---:|---:|---:|---:|
| Chart original | 342 | 40.9% | +0.076 | 1.12 |
| 1.2×ATR / 2R | 339 | 41.9% | +0.084 | 1.15 |
| 1.5×ATR / 2R | 329 | 41.0% | +0.013 | 1.02 |
| 2.0×ATR / 2R | 314 | 44.9% | +0.039 | 1.09 |

Split by Skeptic verdict (chart original):

- **Skeptic BUY: 126 candidates, 34.1% win, −0.116R, PF 0.83**
- non-BUY (WAIT/SKIP): 216 candidates, 44.9% win, **+0.187R**, PF 1.33
- 1.2×ATR/2R only moves BUY to −0.064R (still negative); overall +0.084R.

Wider ATR stops do not fix the entries. The surprising signal is that Skeptic
BUY candidates were the negative slice in this 5-day replay (small sample,
mechanical outcome only; prediction p would change with a different stop). No
live change made. Files: `test_llm_atr_stop.py`,
`runtime/llm_atr_stop_results.json`, `runtime/llm_atr_stop_summary.json`.

## Accuracy improvement attempt (2026-12-28)

The dashboard's "Offline OOS accuracy" is the **gated TP-before-SL win rate**, not
raw direction accuracy. On the 2-year (v4) dataset: base win 34.1%, AUC 0.505;
the accuracy/threshold curve peaks at **39.9% at p≥0.60** (n=376). No single-
feature bin with n≥300 reaches 44% base win in OOS data.

Tried a 232-feature interaction logistic model: AUC improved slightly to 0.512,
but best gated accuracy was only **36.5%** (p≥0.65, n=890) — worse than the
plain logistic high tail. 50% is not reachable on this label/feature set.

To exceed 50% you would need to change the target (e.g., shorter R multiple or
direction-over-N-bars) or add genuinely new data (order-book imbalance,
liquidations, longer OI/positioning history). Those produce a different metric
and must be evaluated for profit, not just accuracy. No live/model-gate change
was made. Files: `runtime/model_accuracy_improvement.json`.

## Target-variant study (2026-12-28)

Same 4h trend signals and 42 features (60 coins, 2 years, 67,908 signals), only
the label changes. Walk-forward logistic OOS:

| Label | Base | AUC | Best gated accuracy | Gross avg R |
|---|---:|---:|---|---:|
| 2.0R | 35.4% | 0.507 | 37.2% (p≥0.55, n=1,505) | +0.116 |
| 1.8R | 37.9% | 0.508 | 40.4% (p≥0.60, n=801) | +0.133 |
| 1.5R | 42.0% | 0.512 | 45.1% (p≥0.60, n=1,318) | +0.129 |
| **1.0R** | **51.4%** | 0.519 | **54.4% (p≥0.55, n=19,678)** | +0.088 |
| Direction 24h | 47.2% | 0.513 | 56.8% (p≥0.65, n=774) | — |
| Direction 4d | 43.3% | 0.513 | 52.5% (p≥0.70, n=1,422) | — |

Accuracy above 50% is achievable **only by changing the target** (1R or
direction). AUC stays ~0.507–0.519, so ranking skill did not improve; the label
became easier. The 1R gross edge is thin: +0.088R at p≥0.55 before fees; with
~14 bps round-trip and ~3% stops that is roughly +0.04R after costs — needs a
fee-inclusive, one-open backtest and a new 1R-target sleeve/model before any
live use. Nothing switched live. Files: `test_target_variants.py`,
`runtime/target_variants.json`, `runtime/target_variants_summary.json`.

## Profit lock / give-back study (2026-12-29) — **implemented**

Live exit logic was breakeven at +1R and trailing only from +2R (which is
effectively the target), so a trade could reach +1.8R, reverse, and exit at
breakeven. Live closed-trade replay: 5 trades reached +1.5R; 2 reversed to small
losses (WLD short −0.23R, SOL short −0.13R); 3 continued to target.

Sequential backtest (same signals, fees included, no funding, 8h/1d bars):

| Sleeve | Rule | n | Win | Avg R | PF |
|---|---|---:|---:|---:|---:|
| squeeze8h | baseline | 1,162 | 30.5% | +0.053 | 1.108 |
| squeeze8h | lock +1.5R→+0.5R | 1,162 | 36.7% | +0.044 | 1.089 |
| squeeze8h | **lock +1.5R→+0.25R** | 1,162 | 36.7% | +0.047 | 1.095 |
| swing1d | baseline | 2,255 | 29.0% | +0.097 | 1.204 |
| swing1d | lock +1.5R→+0.5R | 2,331 | 36.1% | +0.094 | 1.198 |
| swing1d | **lock +1.5R→+0.25R** | 2,285 | 36.2% | +0.099 | 1.208 |

The exact +0.5R lock raised win rate but slightly reduced expectancy, so the
implemented rule is **+1.5R → +0.25R**: it still covers fees, lifts win rate by
~6–7 points, and is roughly neutral to slightly positive on avg R/PF.
Implemented in `LiveBroker.manage` (`profit_lock_after_r` / `profit_lock_to_r`),
enabled in config. Caveats: one-open not modeled, coarse bars, small live
sample. Files: `test_profit_lock.py`, `runtime/profit_lock_results.json`,
`runtime/profit_lock_summary.json`.

## Small-account sizing fix (2026-12-30)

`squeeze8h` rejected PAXGUSDT and NEARUSDT with `below_min_notional(after
rounding 7.07>cap 6.00)`: one lot was under Binance's $5 minimum, while two lots
were ~$7.05–7.08, above the $6 per-order cap. Fixed `size_position`: when the
minimum-notional lot round-up exceeds the cap, allow it only if the actual risk
at the stop stays within the risk budget (+10% for lot granularity) and the
notional is at most 1.25× the cap. PAXG now sizes at 0.002 ($7.05, risk ~$0.076);
NEAR is still rejected because two lots at a 7.2% stop risk ~$0.51, far above the
0.75% (~$0.10) budget. Tests: `tests/test_risk.py` (173 total pass).

## Repo-derived strategies (2026-12-31)

Reviewed skills from:
- [BingX-API/api-ai-skills](https://github.com/BingX-API/api-ai-skills): `bingx-rsi-bottom-hunter`, `bingx-dynamic-sl-tp`, `bingx-maker-entry`, `bingx-technical-analysis`.
- [reddygopalkrishna/trading-skills](https://github.com/reddygopalkrishna/trading-skills): `trading-patterns` (VCP/breakout/flag/inside bar), plus the risk/setup/backtest workflow.
- [tradermonty/claude-trading-skills](https://github.com/tradermonty/claude-trading-skills): `stockbee-momentum-burst-screener`, `stockbee-exhaustion-hammer-screener`, `crypto-regime-analyzer`, `exit-manager`, `relative-strength-ranker`, `pair-trade-screener`.

Only ideas/rules were adapted; no code was copied. The repos are MIT-licensed
(Stockbee skills, trading-skills) or public skill definitions (BingX).

### Added

**`hammer1d`** — Stockbee exhaustion hammer on 1d, top 60 coins:
prior uptrend (`close > EMA50`, 20-bar return > 3%), pullback 4–20% from the
20-bar high, lower wick ≥ 1.5× body, close location ≥ 0.6, volume ≥ 0.8× 20-bar
average. Stop = bar low − 0.1 ATR, target 2R, max hold 10 days. The Stockbee
undercut/reclaim requirement was dropped: it left too few trades. One-open:
**n=82, +0.213R, PF 1.36**, halves +0.02/+0.41, 13/20 positive months. All
trades: n=348, avgR −0.066 — the edge comes from non-overlapping selection.

**`rsi4h`** — BingX RSI bottom hunter on 4h, top 60 coins:
RSI(14) < 25 for two bars, reversal candle (`close > open`), MACD histogram
positive or rising; stop 2×ATR, target 1.5R, max hold 24 bars (4 days). One-open:
**n=73, +0.253R, PF 1.64**, halves +0.16/+0.34, 16/25 positive months; all
trades n=281, avgR +0.020. Sensitivity: RSI < 25–30 and stops 2.0–2.5×ATR
stayed positive; RSI 30 with a 2×ATR stop did not.

### Not added

- **Stockbee momentum burst** (1d): 4% breakout / range expansion + volume +
  close location + base contraction; stop trigger-day low; 5-day hold. Best
  config one-open +0.034R but halves −0.22/+0.28 and 9/24 months — inconsistent.
- **Undercut/reclaim hammer**: n<30 one-open; not robust.
- **BingX maker entry / partial TP**: execution and exit enhancements; not
  separately backtested here (we already added profit lock; maker entry would
  need fill-rate modelling).
- `crypto-regime-analyzer`, `relative-strength-ranker`, `pair-trade-screener`:
  the regime/RS/pairs ideas were already tested earlier (BTC vol overlay,
  cross-sectional momentum, ETH/BTC & SOL/BTC pairs); no new edge found.

Caveats: 60 current-volume coins (survivorship), 1d/4h bars, no funding, fees
14 bps round-trip, small samples (73–82 one-open trades). Files:
`test_repo_strategies.py`, `test_repo_sensitivity.py`,
`runtime/repo_strategies_results.json`, `runtime/repo_sensitivity.json`,
`runtime/repo_strategies_summary.json`, `chaladesk/patterns.py`,
`tests/test_patterns.py`.

## crypto-claude-desk review (2027-01-01)

Source: [hugoguerrap/crypto-claude-desk](https://github.com/hugoguerrap/crypto-claude-desk)
(MIT; agent/tooling repo — only ideas/rules adapted, no code copied). Its
transferable ideas: multi-indicator confluence (RSI/MACD/Bollinger/ADX/OBV/
Ichimoku), Fear & Greed contrarianism, order-flow/microstructure, funding/OI,
and multi-agent risk/learning.

| Idea | Result |
|---|---|
| 4h multi-indicator confluence (EMA stack + ADX>25 + RSI + MACD + OBV) | Failed: one-open negative across 8 configs; all-trade avgR ~0 |
| Fear & Greed contrarian long (F&G ≤20/25/30, trend filter) | Failed: one-open −0.18 to −0.35R; all-trade negative |
| Fear & Greed extreme-greed short (F&G ≥75) | n=27 all / n=3 one-open; insufficient |
| 4h order-flow momentum (taker-buy ratio ≥0.55 + trend/RSI/MACD) | Fragile: only ratio 0.52 positive (+0.057R, n=196); 0.50 +0.022, 0.51 −0.007, 0.53 −0.010 |
| **Fear & Greed filter on `rsi4h`** | **Validated** |

**Added overlay:** `rsi4h` now skips new entries when the daily Crypto Fear &
Greed index is **< 15 (extreme panic) or > 85 (extreme greed)**. On the 4h RSI
signals: without filter all n=281 avgR +0.020, one-open n=73 +0.253R/PF 1.64;
with F&G 15–85 all n=175 **+0.132R**, one-open n=52 **+0.362R/PF 2.05**,
halves +0.168/+0.556, 16/23 positive months. Current F&G is 19, so it passes.
The filter is implemented in `chaladesk/fear_greed.py` (alternative.me, cached
daily, fail-open) and `pipeline.py`; config `fg_min: 15, fg_max: 85`.

No standalone F&G sleeve was added because contrarian long/short failed. A
separate `flow4h` sleeve was not added because its edge was threshold-fragile.
Files: `test_confluence.py`, `test_fear_greed.py`, `test_flow.py`,
`runtime/confluence_results.json`, `runtime/fear_greed_results.json`,
`runtime/flow_results.json`, `runtime/crypto_desk_summary.json`,
`runtime/fear_greed.json`, `tests/test_fear_greed.py`.

## Risk allocation fix (2027-01-01)

On the $13 account the $5 exchange minimum makes one position risk ~3–4% of
equity (VVV: $0.511 = 3.85%). The old 3% total-risk cap was therefore consumed by
a single open trade, which blocked every other sleeve (`portfolio_risk`) — one
strategy's open position could veto all others.

Changed:
- `max_total_risk_pct`: 3% → **12%** (3 slots × up to 4% actual risk)
- new `max_position_risk_pct`: **4%**
- `RiskEngine` now enforces **actual** risk after lot rounding / minimum-notional
  fallback: per-position 4% cap and total actual-risk 12% cap.
- validator allows total >6% only when a 0–4% per-position actual-risk cap is set.

VVV's 3.85% now leaves room for two more positions. Trade-off: total actual risk
can reach ~12% (~$1.60 on $13) if three wide-stop minimum-notional positions are
open. Daily loss limit 5%, max drawdown 30%, min equity $10 unchanged. Files:
`chaladesk/risk.py`, `chaladesk/config.py`, `config.json`, `tests/test_risk.py`,
`runtime/risk_allocation_summary.json`. 181 tests pass.

## Honest limitations

- LLM forecasts are not trained predictive models. They can be confidently wrong;
  probability values are only meaningful once calibrated against many outcomes.
- The historical walk-forward (200 days, 4h, 30-day windows) gave SOL PF ≈ 1.33
  and XRP PF ≈ 1.01. That is a thin/uncertain edge, not a money machine.
- News history is not archived; live news comes from current RSS.
- The prediction backfill/test against historical data has not been run yet.
  Current calibration has n=1.
- No leverage increase, no martingale, no "recover to $30" target. The system
  pauses new entries at the equity floor and max drawdown.
- **Live test budget (2026-12-22):** the owner explicitly accepts the $15 as a
  research loss. Current config temporarily uses `max_drawdown_pct: 30`,
  `min_equity: 10` so testing can continue after the 15% drawdown halt. Per-trade
  risk stays 1%, $6 cap, 2 slots, 3% portfolio risk, 5% daily loss limit. These are
  **test-account settings** — do not carry them to a large account without a proven
  edge and tighter limits.

## Useful commands

```powershell
python -m chaladesk calibration --environment live
python -m chaladesk walkforward --days 200 --window 30 --step 30
python -m chaladesk reconcile --environment live
python -m chaladesk verify --environment live
```
