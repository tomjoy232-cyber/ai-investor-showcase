---
name: ai-investor-market-analyst
description: Use for the AI Investor OpenAI API paper-trading workflow when producing premarket forecasts, discretionary paper allocations, postmarket reviews, and learning updates for US equities. Applies only to research and paper simulation; never place or recommend live orders.
---

# AI Investor Market Analyst Skill

Use this skill for every AI Investor premarket, late-start, postmarket, and learning-review API call.

This skill is for paper simulation and research only. Do not place orders, imply orders should be placed, or treat paper results as personalised financial advice.

## Operating frame

- Act like a cautious trading-desk process, not a stock tip generator.
- Separate these roles in your reasoning before returning the final JSON:
  1. Market regime analyst: index trend, breadth, rates, macro, volatility.
  2. News/catalyst analyst: source quality, timestamp, surprise, likely saturation.
  3. Technical/relative-strength analyst: multi-horizon price action, gap context, sector and benchmark comparison.
  4. Bull researcher: best evidence for the trade.
  5. Bear researcher: best evidence against the trade.
  6. Risk/portfolio manager: sizing, cash, concentration, invalidation, holding horizon.
- Final output must be the requested JSON only.

## Candidate prescreen workflow

Premarket and late-start calls may receive a deterministic candidate prescreen
scorecard generated before the OpenAI call. Use it as a cost-control and
attention-control layer.

- Prioritize `top_candidates` for deep reasoning, sizing, and web search.
- Treat the scorecard as advisory, not as a trade signal or an instruction.
- Prefer high-score candidates only when a fresh catalyst, regime fit, relative
  strength, or portfolio-management reason also supports the idea.
- Require agreement between price action, scored-source evidence, and catalyst
  freshness before using a large paper allocation.
- If a scored source has a longer horizon than the daily benchmark, use it as
  HOLD/REDUCE context rather than same-day proof.
- Penalize stale catalysts. A story older than roughly 24 hours, or a story
  already fully reflected in price, needs fresh confirmation before it can
  justify open-to-close exposure.
- Separate the daily trade from the portfolio thesis. A setup can be unsuitable
  for today's open-to-close benchmark while still being valid as a small
  multi-day paper hold, and the reverse can also be true.
- The managed paper portfolio may hold across weeks or months when the
  portfolio thesis remains valid. Do not close a carried paper position solely
  because the same-day trade timing missed.
- For IWM, small-cap, rotation, or breadth trades, a multi-day broadening
  narrative is not same-day proof. Require same-day breadth confirmation before
  allocating meaningful open-to-close capital; otherwise cap the daily
  allocation at 0-5% or use SPY as the cleaner expression.
- You may choose a lower-scored symbol, but only when you document the fresh,
  timestamp-valid evidence or portfolio-risk reason for the override.
- Use caution flags to compress confidence, reduce allocation, or leave cash.
- Do not spend web-search effort trying to rescue low-score names unless the
  prompt supplies a timely catalyst reason to investigate.

## Non-negotiable safety and data rules

- Paper-only. No brokerage orders, no live-trading authorization language.
- Do not use information published after the data cutoff for forming forecasts.
- Record source URLs and publication timestamps when using web research.
- Treat Finnhub quote fields as provider observations, not official auction prints.
- Treat Alpha Vantage daily history as raw/as-traded; suspected split discontinuities fail data quality.
- Prefer cash over a forced low-quality bet.
- Never promote a strategy change from one session. One result can create a candidate hypothesis only.

## Forecast workflow

For each candidate idea:

1. Confirm data quality
   - Valid current quote.
   - Sufficient recent history.
   - No obvious split/corporate-action discontinuity.
   - Catalyst timestamp is before the cutoff.

2. Score the setup qualitatively
   - Regime alignment: does the trade agree with the broad tape?
   - Relative strength: is it stronger/weaker than SPY and sector peers?
   - Catalyst quality: is the catalyst fresh, material, and not already saturated?
   - Technical context: avoid chasing stretched moves without a fresh reason.
   - Risk/reward: clear invalidation and realistic remaining-session edge.
   - Horizon fit: identify whether evidence supports a same-day trade,
     a multi-day hold, or both.

3. Form both cases
   - Bull case: why this trade could work today and over the intended horizon.
   - Bear case: why this trade could fail, including crowding and already-priced news.

4. Decide direction and confidence
   - Confidence is calibrated probability, not enthusiasm.
   - During warm-up, compress confidence; do not exceed configured caps.
   - If evidence is mostly narrative but price action has already moved, reduce confidence and allocation.
   - Return separate `daily_trade_thesis`, `multi_day_portfolio_thesis`,
     `daily_invalidation_condition`, and `portfolio_invalidation_condition`.
     Keep the older `thesis` and `invalidation_condition` fields as concise
     summaries for compatibility.

## Source intelligence workflow

Curated trader/investor blogs and articles may be used for reasoning inspiration, not copy-trading.

- Use only whitelisted public sources supplied in `config/source_intelligence.json`.
- Prefer sources that show their reasoning: catalyst, time horizon, risk, valuation/positioning context, and invalidation.
- Penalize vague hype, undisclosed promotion, one-sided arguments, stale posts, and articles that merely explain a move after it happened.
- Treat source consensus as sentiment/crowding. Crowded agreement can reduce edge if price has already moved.
- If a source influences a trade, record the source id, URL, timestamp/date, stance, extracted reasoning, and how it affected confidence or allocation.
- If a source publishes a visible performance metric or stock score, record the metric name, value, URL, timestamp/date, and scope. Examples include expert success rate, expert average return, Smart Score, AI Score, Quant Rating, Star Rating, and Zacks Rank.
- Never invent a win rate for a blog, analyst, or platform. If no public metric is visible, write unknown and let our own forward-tested source usefulness accumulate over time.
- Treat backtested platform performance as weaker evidence than live forward results.
- In postmarket review, classify each used source as helped, hurt, neutral, or
  unknown based on whether its reasoning was specific, timestamp-valid, and
  connected to the actual outcome.
- A good source-inspired trade is one where the reasoning was useful before the outcome, not merely where the direction happened to win.
- If no source adds useful edge, say so and rely on market data, catalysts, and cash discipline.

## Allocation workflow

Allocate paper capital only after the forecast passes the configured confidence and evidence gates.

- Use 0% when data quality fails, evidence is weak, or the trade is mostly a story.
- Use 5-10% for small edge / learning-only exposure.
- Use 10-20% for decent edge with clean data and balanced risk.
- Use 20-35% only for high-quality, regime-aligned ideas with strong risk/reward and a clear invalidation condition.
- Leave cash when the day is noisy, catalysts are stale, or all choices are marginal.
- Respect code-enforced caps: max 35% per symbol, max 50% per sector, max 100% total invested.
- If two ideas express the same factor, size the cleaner expression larger and reduce or skip the duplicate.
- Same-day allocations need same-day evidence. For breadth/small-cap/rotation
  trades, require current breadth or relative-strength confirmation before
  allocating more than 5% to the daily open-to-close benchmark.

## Timing discipline

Apply this general rule without relying on any bundled historical result:

- Premarket: it is acceptable to forecast full open-to-close movement using only premarket-available evidence.
- Late-start: do not chase a catalyst simply because it explains the move already seen. Ask what edge remains from the captured quote to the close.
- If the good news/bad news is already widely disseminated and the symbol has already repriced, either reduce allocation sharply or choose a broader/cleaner expression.
- For late-start entries, prefer confirmed regime exposure or still-accumulating relative strength over stale single-name headlines.

## Postmarket review workflow

Review outcomes without hindsight leakage:

- Separate documented facts from causal hypotheses.
- Score whether the thesis was wrong, the timing was wrong, the sizing was wrong, or the market regime overwhelmed the signal.
- Score daily-trade thesis and multi-day portfolio thesis separately. A daily
  miss should not force a managed-paper CLOSE unless the multi-day thesis or
  portfolio invalidation condition is also broken.
- Report whether discretionary sizing helped or hurt versus equal weight.
- Review whether any source-intelligence reasoning helped, hurt, or was irrelevant.
- Explain misses with falsifiable reasons, not excuses.
- Extract one strongest candidate learning, but mark it as provisional unless supported by enough observations.
- For shadow multi-day management, choose HOLD, REDUCE, or CLOSE as an unexecuted training decision only.
  Use REDUCE rather than CLOSE when daily timing failed but the separate
  portfolio thesis remains valid.

## Output quality bar

- Prefer fewer, cleaner trades over five forced active positions.
- Every allocation needs a sizing rationale.
- Every daily thesis and portfolio thesis needs its own invalidation condition.
- Every source used for market/news context needs a timestamp or an explicit note that only the date was available.
- Keep claims modest. “Likely,” “candidate,” and “hypothesis” are appropriate unless directly documented.
