# 0006: Deterministic price policy around an LLM suggestion

Date: 2026-11-09
Status: Accepted (revised after review of PR 1)

## Context

The owner wants the AI to draft the price from client budget and estimated worth, and the owner to decide the final price in Telegram. A minimum hourly rate and floor must be enforced in code, not by the LLM. LLM estimates are manipulable by injected text and unstable across runs.

## Decision

The LLM returns a value analysis (hours range, complexity, risks, worth range) and a suggested `{amount_minor, period_days, rationale}`. A pure function `pricing_policy.apply(suggestion, project, config)` then works in USD terms and converts with the project's API `currency.exchange_rate` (verified live on 2026-11-09: the rate is USD per one unit of the project currency, for example INR 0.0107 and GBP 1.34, so `usd = amount * exchange_rate`; a fixture test in PR 4 keeps it pinned):

* **Floor.** Floors are configured in USD as `Decimal` (`pricing.min_hourly_rate_usd`, `pricing.min_fixed_price_usd`) and converted to the project currency.
  * Fixed price project: `floor = max(min_fixed_price_usd, est_hours_low_clamped * min_hourly_rate_usd)`, where `est_hours_low_clamped` is clamped to a deterministic band derived from budget and project type so an injected tiny estimate cannot lower the floor below `min_fixed_price_usd`. The floor is a total amount.
  * Hourly project: `floor = min_hourly_rate_usd`. The amount is an hourly rate, `est_hours_low` is not used, and no multiplication happens.
* **Ceiling.** `ceiling = max_over_budget_ratio * budget_max` (for hourly projects, the maximum hourly rate), a typo and inflation guard.
* **Precedence: the floor wins over the ceiling.** The suggestion is clamped to `max(floor, min(amount, ceiling))`. If `floor > ceiling` (for example a project budgeted 30 to 50 USD with a `min_fixed_price_usd` of 100 and a ratio of 1.5) the project is skipped at the filter stage with `skip_reason = floor_above_ceiling`; it is never drafted below the floor and never above the ceiling.
* **Owner edits.** The floor applies to owner edits (`owner_below_floor: refuse | confirm`). The ceiling also applies, as a typo guard (`owner_above_ceiling: refuse | confirm`, default `refuse`). Both modes are audited. Since the filter already removed projects whose floor exceeds the ceiling, a valid range always exists for edits.
* Round to the currency's minor unit rules, validate the period range, and record every adjustment in `policy_adjustments`.
* Reject unsupported currencies and projects outside `discovery.min_budget_usd` and `discovery.max_budget_usd` at the filter stage.

The same function validates owner edited prices and MCP proposed prices at edit time and again at submit time.

## Alternatives considered

* **LLM alone decides the number.** Rejected: injectable and unbounded.
* **Pure formula, no LLM.** Rejected: loses scope and competition nuance the owner values.
* **Floor only applied to AI output, not owner edits.** Rejected: the owner explicitly wants the floor enforced in code, and a typo guard on owner input is cheap.
* **Ceiling wins over floor.** Rejected: it would produce bids below the owner's minimum, violating success criterion 3.

## Consequences

* The floor and ceiling are unit tested at every boundary, including the conflict case, and cannot be bypassed by content.
* Owner flexibility is limited by config, which can be changed deliberately outside an approval flow.
* USD floors with API exchange rates replace per currency floor tables; a stale or wrong rate affects the floor, so the rate used is stored in `policy_adjustments`.
