# Model acceptance checklist (before switching live trading to a trained model)

Owner's current bar: **out-of-sample accuracy > 50%**, then switch.
That is a reasonable target, but accuracy alone is not enough — a model can be
50% accurate in-sample and lose money live. Use all of these before switching.

## Required evidence

1. **Label is explicit** — e.g. "take-profit hit before stop-loss" (not vague
   direction accuracy). Report the label and the exact sample window.
2. **True out-of-sample / walk-forward only** — trained on the past, tested on
   future data; no shuffling, no leakage. In-sample accuracy is irrelevant.
3. **Enough samples** — at least **300 OOS signals/trades**, ideally 1,000+.
4. **Accuracy > 50%** (owner's bar) — but also:
   - **AUC ≥ 0.55** (ranking skill; 0.50 = random)
   - **Brier score ≤ base-rate Brier** (calibration, not just accuracy)
   - **Average R > 0 after fees and slippage** at the chosen gate threshold
   - **Consistency:** ≥ 60% of time folds positive, and no single fold supplies
     most of the profit.
5. **Shadow/paper first** — run the model alongside the current engine for
   20–30 signals; compare its predictions to actual outcomes before it can veto
   or size a live order.
6. **Threshold chosen on train, evaluated on test** — don't pick the threshold
   after seeing test results.
7. **Same risk controls stay in code** — model only supplies a probability/edge
   score; sizing, caps, ATR guard, correlation filter and stops remain deterministic.

## Why >50% accuracy alone can mislead

- For the current 3% stop / 6% target (2R), the breakeven win rate is **33.3%**.
  A 50% win-rate model is strong, but a 45% one can also be profitable if calibrated.
- A 55% in-sample accuracy with 40 samples can be pure overfit.
- Conversely, a model with 52% OOS accuracy but poor calibration can still be
  gated at the wrong threshold and lose after fees.

## Current status (2026-12-23)

- No training job is running in the background. Training is manual:
  `python train_signal_model.py --min-volume-m 3 --min-age-days 180 --out runtime/signal_model_v2`
- v1/v2/v3 experiments: OOS AUC 0.481–0.510; none meet the bar. **No model is live.**
- Live engine remains on the rule + soft LLM gate; test-mode limits
  (`max_drawdown_pct: 30`, `min_equity: 10`) apply. Equity ~$13.04, no open positions.

## Integration path once a model qualifies

1. Save model as JSON: feature names, training means/stds, weights, threshold,
   label definition and OOS metrics.
2. Add it in **shadow mode** (score and log only, no veto) for 20–30 signals.
3. If live/paper matches the OOS expectation, enable as a probability gate
   (soft first, then hard) while keeping all deterministic risk controls.
4. Never switch on training accuracy; never switch without the OOS metrics file.
