# 0006: Deterministic price policy around an LLM suggestion

Date: 2026-11-09
Status: Proposed

## Context

The owner wants the AI to draft the price from client budget and estimated worth, and the owner to decide the final price in Telegram. A minimum hourly rate and floor must be enforced in code, not by the LLM. LLM estimates are manipulable by injected text and unstable across runs.

## Decision

The LLM returns a value analysis (hours range, complexity, risks, worth range) and a suggested `{amount_minor, period_days, rationale}`. A pure function `pricing_policy.apply(suggestion, project, config)` then:

* computes `floor = max(min_fixed_price[currency], est_hours_low * min_hourly_rate[currency])`, where `est_hours_low` is clamped to a deterministic band derived from budget and project type so an injected tiny estimate cannot lower the floor below `min_fixed_price`;
* clamps the amount to at least the floor and at most `max_over_budget_ratio` times the budget maximum (typo and inflation guard);
* rounds to the currency's minor unit rules, validates the period range, and records every adjustment in `policy_adjustments`;
* rejects unsupported currencies at the filter stage.

The same function validates owner edited prices and MCP proposed prices at edit time and again at submit time. An owner price below the floor is refused by default (`owner_below_floor: refuse`); a `confirm` mode requires a second explicit tap and is audited. Hourly projects apply the same logic to the hourly rate.

## Alternatives considered

* **LLM alone decides the number.** Rejected: injectable and unbounded.
* **Pure formula, no LLM.** Rejected: loses scope and competition nuance the owner values.
* **Floor only applied to AI output, not owner edits.** Rejected: the owner explicitly wants the floor enforced in code, and a typo guard on owner input is cheap.

## Consequences

* The floor and ceiling are unit tested at every boundary and cannot be bypassed by content.
* Owner flexibility is limited by config, which can be changed deliberately outside an approval flow.
* Currency conversion is deferred: only configured currencies are supported in v1.
