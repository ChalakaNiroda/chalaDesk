# paperdesk — a $15, LLM-assisted paper desk for Binance Futures

A local trading desk that runs a **six-role event pipeline** on **live Binance USD-M
futures market data**, sizes every position from a **simulated $15 wallet**, and uses a
**free NVIDIA-hosted LLM** for the judgement calls.

It cannot trade your money. There are no Binance API keys, no order endpoints, no
signature code. Market data and RSS news are public; fills are simulated locally.

```
  Binance REST ──► Scout (code) ──► News (RSS+LLM) ──► Chart (LLM) ──► Skeptic (LLM)
  (klines, book)      flags movers      why did it move?    levels      kill the weak ones
                                                                              │
  paper broker ◄── Executor (code) ◄── Sizer (code) ◄──────────────────────────┘
   fills, fees      approval-free        risk %, caps
```

**Division of labour:** the model never sees your equity and never chooses size, leverage
or order type. Python computes those from the account, and hard-coded gates can veto the
model at every step.

> **Current live setup (2026-12-31):** `pipeline.mode = "tournament"`. Active sleeves:
> `llm6role1h`, `llm6role30m`, `llm6role15m` (six-role LLM, auto-scan),
> `squeeze8h` (8h volatility-squeeze breakout, auto-scan 60 coins),
> `swing1d` (1d ATR-adaptive swing trend, auto-scan 60 coins),
> `hammer1d` (1d Stockbee-style exhaustion hammer, auto-scan 60 coins),
> `rsi4h` (4h BingX-style RSI<25 bottom hunter, auto-scan 60 coins, Fear & Greed 15–85 filter), and
> `trend4h` (4h EMA trend, currently auto-killed by its loss-streak switch).
> `squeeze8h` and `swing1d` skip new entries when BTC 20-day annualized
> volatility is above 65% (`btc_vol_block`). `breakout4h` and `meanrev4h` are
> disabled (`enabled: false`). Tested and **not** added after walk-forward:
> funding carry, cross-sectional momentum, pairs ratio mean-reversion and
> Stockbee momentum burst (see [RESEARCH.md](RESEARCH.md)).
> Global cap 3 positions (margin-limited at ~$13), $6 cap each, **12% total actual
> risk / 4% per-position actual-risk cap**, per-sleeve kill
> switch (3 losses / −$1), breakeven at +1R, profit lock to +0.25R at +1.5R,
> trailing from +2R. Trained model is shadow-only until
> its verified OOS accuracy exceeds 50% ([MODEL_ACCEPTANCE.md](MODEL_ACCEPTANCE.md)). See
> [RESEARCH.md](RESEARCH.md) for methodology and honest performance limits.

---

## The six roles

| # | Role | What it does | Code or LLM |
|---|---|---|---|
| 1 | **Scout** | Scans all USDT perps, flags big 1h moves and volume spikes | **code** |
| 2 | **News** | Matches RSS headlines to the asset, says if there's a catalyst | RSS code + LLM summary |
| 3 | **Chart** | Proposes side, stop % and target % from the snapshot | LLM |
| 4 | **Skeptic** | Attacks the trade, rules `BUY` / `WAIT` / `SKIP` | LLM |
| 5 | **Sizer** | Risk %, leverage, position caps, daily-loss gates | **code** |
| 6 | **Executor** | Places the paper order, attaches a horizon and thesis | **code** |

Free-tier arithmetic is the design constraint: 3 model calls per candidate, at most
2 candidates per scan, and a 90-minute per-symbol cooldown. In practice that is a
handful of calls per hour against a 120/hour local cap — the scanner and the sizing never
cost a token.

Each scan sweeps ~32 symbols, chosen as the **top movers plus the top-volume majors**, so a
volume spike on a liquid coin is caught even when its 24h change is modest. That sweep costs
about 87 request weight per cycle (~1,050/hour against Binance's 2,400 limit), and the
client tracks the budget locally.

Scanning is deliberately slower than risk management: the desk scans every **5 minutes** but
checks stops, targets and time-stops every **20 seconds**. A 5-minute scan must not mean
5-minute stop latency.

Every position also gets a **time-stop** (`pipeline.max_hold_min`, default 240). A thesis
that has not resolved within its horizon is closed, because the audit of the first day
showed a 5-minute strategy holding one position for seven hours.

---

## Quick start (double-click)

`.env` is already created with an empty key. Four files, in order:

| Double-click | What happens |
|---|---|
| `1-set-key.cmd` | opens `.env` in Notepad — paste `nvapi-...` after `NVIDIA_API_KEY=`, save |
| `2-validate.cmd` | runs `doctor`: network, symbols, key, model reachability |
| `3-start-desk.cmd` | starts the pipeline engine — keep this window open |
| `4-dashboard.cmd` | starts the dashboard, then open <http://127.0.0.1:8787> — keep it open too |

One cycle by hand, to see the six roles talk:

```powershell
python -m paperdesk hunt
```

The rest of this file explains what those commands actually do and how to read the output.

---

## 0. Prerequisites

| You need | Why | Cost |
|---|---|---|
| Windows 10/11 + PowerShell | already have it | — |
| Python 3.11+ (you have 3.14.5) | runs the desk, stdlib only | free |
| An NVIDIA account | free LLM API key | free |
| Binance account | *not needed yet* — data is public | — |

Nothing to `pip install`. No virtualenv needed. No paid API.

---

## 1. Confirm Python

```powershell
cd C:\Users\AMD\Documents\deepseek-harness\default-workspace
python --version
```

## 2. Get your free NVIDIA key (~5 minutes)

1. Open <https://build.nvidia.com> and sign in (Google/GitHub login works).
2. Open any chat model, e.g. **Nemotron**, and click **Get API Key**.
3. Copy the key. It starts with `nvapi-` and is shown once.
4. Open `.env` (double-click `1-set-key.cmd`, or `notepad .env`) and put the key after the
   `=` with no quotes and no spaces:

```
NVIDIA_API_KEY=nvapi-abc123...
```

> The free developer tier has per-model rate limits and may retire models without notice.
> That is why the desk has a fallback chain and a rule-based brain — a missing key or a
> retired model must never stop the desk from managing open risk.

## 3. Prove the wiring before trusting anything

```powershell
python -m paperdesk doctor
```

Expected shape (live values will differ):

```
 [OK  ] python version        3.11+
 [OK  ] runtime dir writable  ...\default-workspace\runtime
 [OK  ] config                3 bots
 [OK  ] risk budget           bots sum 2.10% <= cap 3%
 [OK  ] binance futures ping  536 ms
 [OK  ] clock drift           384 ms
 [OK  ] symbol SOLUSDT        min 5$ step 0.01 tick 0.01
 [OK  ] nvidia api key        nvapi-abc...1234
 [OK  ] nvidia api reachable  poolside/laguna-xs-2.1 -> 'OK'
```

If a model reports `403` or times out, ask the desk to test the whole chain and remember
what works:

```powershell
python -m paperdesk doctor --probe
```

That writes `runtime/llm_models.json`; from then on only verified models are used. Note that
large **reasoning** models can burn the whole token budget "thinking" and never emit the
JSON — the probe and the fallback chain exist precisely to find a small instruct model that
answers directly. If no model answers, the desk still runs on its rule brain.

## Optional: your own Binance read-only key

Paper trading needs **no key**. Every input the pipeline reads — klines, mark price, book,
tickers, exchange filters — is public, so a key adds **no data** and no opportunity the desk
does not already see.

It is useful in exactly one situation: checking your real account before you go live.

1. Binance → API Management → create a key with **Futures enabled** and **withdrawals
   disabled**.
2. Add it to `.env`:

   ```
   BINANCE_API_KEY=...
   BINANCE_API_SECRET=...
   ```

3. Verify and inspect:

   ```powershell
   python -m paperdesk account
   python -m paperdesk account --symbol SOLUSDT
   ```

That prints your USDT balance, your actual taker fee in bps (the paper desk assumes 5.0),
and your leverage brackets. Nothing else uses the key: the trading loop stays on public
endpoints, and the secret is never logged or written to the database.

**Never paste keys into a chat, a config file, or a commit.** `.env` is git-ignored. Even a
read-only key exposes balances, so treat it as a secret.

---

## 4. One pass, offline brain first

This downloads real candles, builds snapshots, applies vetoes and sizing, and prints the
desk state. `mock` means "use deterministic rules instead of the LLM" — it tests plumbing,
not intelligence.

```powershell
python -m paperdesk once --force --llm mock
```

Then the same pass with the real model:

```powershell
python -m paperdesk once --force
python -m paperdesk status
```

A trade looks like this in the log:

```
OPEN  trend_sol  SOLUSDT  short qty=0.130000 @69.369593 lev=1x notional=9.02 stop=70.195091 take=67.718597 risk=0.113$
```

Read it as: 0.75% of $15 ≈ **$0.11 at risk**, ~$9 notional, stop 1.2% away, no leverage
needed because the notional fits inside the $15.

## 5. Start the desk

Use two PowerShell windows (one for the engine, one for the dashboard).

Window A — the engine, forever until Ctrl+C:

```powershell
python -m paperdesk run
```

Window B — the dashboard, read-only:

```powershell
python -m paperdesk dashboard
# then open http://127.0.0.1:8787
```

Or use the wrapper from anywhere in this folder: `.\paperdesk.cmd run`,
`.\paperdesk.cmd status`, `.\paperdesk.cmd report`.

The engine scans for events every 5 minutes (`pipeline.scan_interval_s`: 300) and checks
stops, targets and time-stops every 20 seconds (`loop.poll_seconds`). Most cycles print
`scout: no qualifying move this cycle` — that is the strategy waiting for a real event, not
a failure. Ctrl+C is safe; state is committed to SQLite on every fill.

Only one engine may run at a time. It takes an OS-level lock on `runtime/desk.lock`; a
second `run` or `once` exits immediately with "another paperdesk engine is already running"
instead of double-managing the same stops. The dashboard is exempt and read-only.

## 6. Read the results honestly

```powershell
python -m paperdesk report
```

| Metric | How to read it on a $15 account |
|---|---|
| `expectancy` | average $ per trade. At this size expect **cents**. |
| `profit factor` | gross wins ÷ gross losses. Below 1.2 is not a strategy yet. |
| `R` column | pnl ÷ initial stop risk. `+2R` is a clean target hit. |
| `win rate` | meaningless alone: 30% at 2R beats 70% at 0.3R. |
| `max drawdown` | the number that decides whether you could actually sit through it. |
| `model_flat` count | how often the brain declined to trade. High is normal and healthy. |

**Judge nothing before ~30 closed trades.** Fees are the real enemy at this size: a
round trip at 5 bps on a $9 notional costs ~$0.009, which is already ~8% of the $0.11 you
risked. A high-turnover bot can look flat while being right.

## 7. What actually protects the account

Every gate below is code, not prompt text, and every rejection is logged with a reason.

| Gate | Default | Effect |
|---|---|---|
| risk per trade | 0.6–0.75% of equity | the model's stop distance sets notional, never the reverse |
| portfolio risk cap | 3% | all bots combined; blocks correlated pile-ons |
| max positions | 3 | plus one position per symbol |
| leverage | ≤ 3x, bot-level 2–3x | chosen as the *minimum* that fits margin |
| daily loss limit | 5% | stops new entries for the UTC day |
| max drawdown | 15% | desk-wide halt on new entries |
| cooldown | 30–60 min | per bot, after a losing trade |
| spread filter | ≤ 6 bps | no trading into thin books / news spikes |
| volatility band | ATR 0.25%–5% | no dead markets, no chaos |
| trend conflict | — | mean-reversion may not fight a strong EMA50 slope |
| min notional | exchange filter | **why BTC/ETH are not in the default universe** |

That last row matters: Binance requires **$50** minimum notional on BTCUSDT and **$20** on
ETHUSDT, but only **$5** on SOL/XRP/DOGE/SUI/ARB. With $15 equity, BTC needs >3.3x
leverage just to place the smallest legal order. The default bots therefore trade the
$5-minimum perpetuals. `doctor` flags any symbol you cannot legally afford.

## 8. Configuration

Edit [config.json](config.json). The desk validates it on startup and refuses unsafe values.

The active strategy is the pipeline. The original three bots are still in the file but
`"enabled": false`; flip one to `true` (and set `pipeline.enabled` to `false`) to go back.

```jsonc
"pipeline": {
  "enabled": true,
  "scan_interval_s": 300,          // scan every 5 minutes
  "shortlist": 24,                 // top movers inspected each scan
  "universe_top_volume": 16,       // plus the most liquid majors
  "max_evaluations": 32,           // hard cap on symbols per scan (weight budget)
  "min_quote_volume": 20000000,    // ignore illiquid perps
  "min_move_pct": 1.5,             // 1h move that counts as "something happened"
  "min_volume_z": 1.5,             // OR a volume spike
  "max_candidates": 2,             // ideas per cycle
  "max_llm_calls_per_cycle": 6,    // hard quota guard (3 per candidate)
  "candidate_cooldown_min": 90,    // do not re-trade the same symbol
  "risk_pct": 0.75,                // Sizer: % of equity risked
  "max_hold_min": 240,             // Executor: time-stop horizon
  "min_chart_confidence": 0.5,     // Chart must be at least this sure
  "news_feeds": ["https://..."]    // free RSS sources
}
```

Per-bot config still exists for the legacy bots:

```jsonc
"bots": [
  {
    "name": "trend_sol",            // unique
    "style": "trend",               // trend | meanrev | breakout | adaptive
    "interval": "15m",              // 5m | 15m | 1h | 4h
    "symbols": ["SOLUSDT"],         // any USDT perpetual with a $5 min notional
    "risk_pct": 0.75,               // % of equity risked per trade (0.05–2.0)
    "max_leverage": 3,              // 1–3 for this account
    "max_positions": 1,             // per bot
    "cooldown_min": 45,             // after a loss
    "max_hold_min": 480,            // 0 = no time-stop
    "use_llm": true                 // false = pure rule brain
  }
]
```

Change `account.start_balance` to model a different bankroll. Lower `risk.max_leverage`
to 2 if you want the desk to simply skip trades it cannot afford rather than lever up.

## 9. Backtest the structure (not the profits)

```powershell
python -m paperdesk backtest --days 30
```

This replays real candles through the **rule brain** with the same sizing, fees and
slippage. It answers "does the plumbing produce sane trades and survivable drawdowns?" —
it does not predict what the LLM will do. The rejection histogram at the bottom tells you
which gates are actually binding.

## 10. Troubleshooting

| Symptom | Cause / fix |
|---|---|
| `403` / timeouts, then trades continue | that model is blocked or too slow → the chain moves on; run `doctor --probe` |
| model answers with prose but no JSON | it is a reasoning model; keep a small instruct model first in `llm.models` (default is `poolside/laguna-xs-2.1`) |
| `401 ... API key rejected` | key expired/revoked → regenerate on build.nvidia.com |
| `429` in logs, then trades continue | upstream rate limit → the chain moves to the next model; raise `llm.max_calls_per_hour` only if needed |
| everything is `model_flat` | normal in quiet markets; also check `atr`/spread gates in `status` |
| `scout: no qualifying move this cycle` | quiet market — the pipeline only acts on events, this is expected |
| every idea ends `skeptic_skip` / `skeptic_wait` | the Skeptic is doing its job; check `hunt` output for its argument |
| `atr_out_of_band` | flagged symbol is too wild for a $0.11 risk budget — by design |
| `chart_low_conf` | Chart would not commit; raise `min_chart_confidence` tolerance if too strict |
| `below_min_notional` | symbol too expensive for the bankroll → pick a $5-min symbol |
| `daily_loss_limit` | desk paused for the UTC day — by design, do not "fix" it |
| `clock drift` warning | enable Windows time sync; timestamps drive funding and daily limits |
| dashboard shows stale data | engine not running, or both point at different folders |
| `another paperdesk engine is already running` | an engine is alive; Ctrl+C it. If you are sure it is not, delete `runtime/desk.lock` and retry |
| console shows boxes instead of a sparkline | old code page; `chcp 65001`, or ignore — the report falls back to ASCII |

Logs: `runtime/desk.log` (rotating). Database: `runtime/desk.db`. Wipe and restart:
`python -m paperdesk reset`.

## 11. Real orders: testnet first, live last

The desk can place real Binance USD-M orders. It is built so that **nothing happens by
accident**:

* testnet and live use **different key variables**, so a testnet run can never hit live;
* `"live": {"enabled": true}` must be set in `config.json` (it ships `false`);
* `live.confirm_phrase` must be typed exactly (`--confirm "..."`) before any order;
* every order is capped by `live.max_notional_usd` (default **$20**) and `live.max_positions`;
* entries place **exchange-side** `STOP_MARKET` and `TAKE_PROFIT_MARKET` orders, so a crash,
  a closed terminal or a lost connection cannot leave a naked position.

**Step 1 — demo/testnet (free money, same API).**

1. Log in to Binance Futures **Demo Trading** at <https://demo.binance.com> and click
   **Start demo trading** (that is what creates the virtual USDT balance). Then
   **Account → API Management → Create API** and copy the key + secret.
2. Put them in `.env`:
   ```
   BINANCE_TESTNET_API_KEY=...
   BINANCE_TESTNET_API_SECRET=...
   ```
   The API host defaults to `https://demo-fapi.binance.com`. Note that
   `demo.binance.com` is the *web app* and answers every `/fapi` path with the text `ok`,
   so pointing at it produces a JSON parse error, not an auth error.
3. Preflight only — reads your account, sends nothing:
   ```powershell
   python -m paperdesk trade --environment testnet --dry-run
   ```
4. Arm it:
   ```powershell
   python -m paperdesk trade --environment testnet --confirm "I ACCEPT THE RISK"
   ```

**Step 2 — live (real $15).** Only after testnet has produced a believable record. Use
`BINANCE_API_KEY` / `BINANCE_API_SECRET` with **Futures enabled, withdrawals disabled**, set
`live.max_notional_usd` to something you can lose (e.g. 15), then:

```powershell
python -m paperdesk trade --environment live --dry-run
python -m paperdesk trade --environment live --confirm "I ACCEPT THE RISK"
```

**Kill switch**, at any time:

```powershell
python -m paperdesk flatten --environment testnet --yes
python -m paperdesk flatten --environment live --yes
```

It market-closes every open position and cancels all orders on that venue.

**What is still risky** — read this before arming live: exchange stops are market orders,
so in a fast move you can fill well past the stop; the pipeline has a very short track
record (3 trades, 2 stopped out); funding and fees are real; and a $15 account at 3x can be
gone in a few bad trades. Ctrl+C stops *new* trades but leaves positions open — they remain
protected by the exchange-side stops, and `flatten` is the way to stand down.

Futures are leveraged and can lose the entire balance; liquidation is possible. Nothing
here is financial advice, and LLM output is not a forecast — it is a structured opinion
that the risk layer is allowed to ignore.

## 12. File map

| Path | Role |
|---|---|
| [paperdesk/exchange.py](paperdesk/exchange.py) | Binance public REST client, symbol filters, retries, weight budget |
| [paperdesk/indicators.py](paperdesk/indicators.py) | EMA, RSI, ATR, Donchian, z-score — pure Python |
| [paperdesk/strategy.py](paperdesk/strategy.py) | snapshot, prompt, JSON parsing, deterministic vetoes, rule brain |
| [paperdesk/llm.py](paperdesk/llm.py) | NVIDIA NIM client, model fallback, JSON repair, hourly budget |
| [paperdesk/risk.py](paperdesk/risk.py) | position sizing and portfolio gates |
| [paperdesk/broker.py](paperdesk/broker.py) | simulated fills, fees, slippage, funding, stops |
| [paperdesk/live_broker.py](paperdesk/live_broker.py) | real/testnet execution with exchange-side stops |
| [paperdesk/binance_trade.py](paperdesk/binance_trade.py) | signed order endpoints (market, stop, cancel) |
| [paperdesk/binance_account.py](paperdesk/binance_account.py) | optional read-only account checks |
| [paperdesk/live.py](paperdesk/live.py) | preflight, confirmation gate, flatten |
| [paperdesk/ledger.py](paperdesk/ledger.py) | SQLite: decisions, trades, equity |
| [paperdesk/pipeline.py](paperdesk/pipeline.py) | the 6-role scheduler: scout → agents → risk → executor |
| [paperdesk/agents.py](paperdesk/agents.py) | Scout, and the News/Chart/Skeptic prompts + parsers |
| [paperdesk/news.py](paperdesk/news.py) | free RSS fetching, parsing, keyword matching, age filter |
| [paperdesk/engine.py](paperdesk/engine.py) | legacy multi-bot scheduler (disabled in config) |
| [paperdesk/backtest.py](paperdesk/backtest.py) | candle replay with the rule brain |
| [paperdesk/report.py](paperdesk/report.py) / [server.py](paperdesk/server.py) | CLI status/report, local dashboard |
| [paperdesk/diagnostics.py](paperdesk/diagnostics.py) | `doctor` |
| [paperdesk/lockfile.py](paperdesk/lockfile.py) | one-engine-at-a-time OS lock |
| `1-set-key.cmd` … `4-dashboard.cmd` | the double-click workflow described above |
| [config.json](config.json) | pipeline, bots, risk limits, fees, LLM settings |
| [tests/](tests) | 109 tests: parsing, vetoes, sizing, broker + time-stops, engine orchestration, NIM client against a stub server, RSS matching, full pipeline chain, live order sequencing, run lock |

Run the tests any time:

```powershell
python -m unittest discover -s tests -t . -v
```
