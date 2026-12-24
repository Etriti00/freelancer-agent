# 0006: Deterministic price policy around an LLM suggestion

Date: 2026-11-09
Status: Accepted (revised after review of PR 1; revised again after review round 2: floor check after value analysis and a stored policy snapshot; rounding rules aligned with the implemented and reviewed code in PR 3; revised 2026-12-23: a price of the owner outside the limits is always refused, PR 34)

## Context

The owner wants the AI to draft the price from client budget and estimated worth, and the owner to decide the final price in Telegram. A minimum hourly rate and floor must be enforced in code, not by the LLM. LLM estimates are manipulable by injected text and unstable across runs.

The fixed price floor depends on the LLM's hours estimate, which does not exist at the deterministic filter stage. A single floor versus ceiling check at the filter therefore cannot cover the estimate based part of the floor, and recomputing the floor later from a fresh estimate would let the edit time and submit time checks disagree.

An earlier version of this ADR bounded the hours so that the hours based floor stayed under the ceiling by dividing the ceiling by the hourly rate. That rule had a rounding bug: floor and ceiling were rounded separately, so a 33.33 USD budget gave a floor of 50.00 above a ceiling of 49.99. The rule below is the implemented one.

## Decision

The LLM returns a value analysis (hours range, complexity, risks, worth range) and a suggested `{amount_minor, period_days, rationale}`. A pure function `pricing_policy.price_bounds(project, config, est_hours_low=None)` returns the floor and ceiling (raising `FloorAboveCeilingError` when the base floor exceeds the ceiling), and `pricing_policy.apply(suggestion, bounds)` clamps a suggestion. Configured floors are USD `Decimal` values. Everything is computed in the project currency, with each amount rounded exactly once to the currency's minor unit (cents for the supported currencies), using the project's API `currency.exchange_rate` (verified live on 2026-11-09: the rate is USD per one unit of the project currency, for example INR 0.0107 and GBP 1.34, so `usd = amount * exchange_rate` and a USD amount converts with `amount / exchange_rate`; a fixture test in PR 4 keeps it pinned). Exchange rates outside 0.000001 to 1000 USD per unit are rejected as implausible and the project is skipped.

* **Ceiling.** `ceiling = round_down(min(budget_max * max_over_budget_ratio, MAX_AMOUNT))`, where `MAX_AMOUNT` is 10,000,000, the largest amount any bid may have (for hourly projects, `budget_max` is the maximum hourly rate), a typo and inflation guard.
* **Base floor.** Fixed price project: `base = round_up(min_fixed_price_usd / exchange_rate)`. Hourly project: `base = round_up(min_hourly_rate_usd / exchange_rate)`.
* **Hours term (fixed projects only).** `hours` is `est_hours_low` clamped to `[0, 10000]`, so an injected tiny or huge estimate has bounded effect. `hours_floor = min(round_up(hours * min_hourly_rate_usd / exchange_rate), ceiling)`. Capping the hours term at the ceiling guarantees the hours based part can never create a conflict.
* **Floor.** `floor = max(base, hours_floor)` for fixed projects, and `floor = base` for hourly projects (the amount is an hourly rate, `est_hours_low` is not used). The fixed price floor is a total amount.
* **Precedence: the floor wins over the ceiling, and a conflict skips.** `FloorAboveCeilingError` is raised only when `base > ceiling`, because the hours term is capped at the ceiling. The suggestion is clamped to `max(floor, min(amount, ceiling))`. A project with `base > ceiling` is skipped with `skip_reason = floor_above_ceiling`; it is never drafted below the floor and never above the ceiling.
* **Two checks, same rule.** The floor versus ceiling check runs twice. First at the deterministic filter stage, where no estimate exists, so only `base` matters (for example a project budgeted 30 to 50 USD with a `min_fixed_price_usd` of 100 and a ratio of 1.5 is skipped here). Second, right after value analysis, with the full floor including the hours term. Because the hours term is capped at the ceiling, the second check can only fail if the configuration or the exchange rate changed between the two calls, but it is specified and tested so the invariant "never above the ceiling" does not depend on that argument. Both failures skip with `floor_above_ceiling`, and no draft is created in either case.
* **Budget window and currencies at the filter stage.** The USD budget window (`discovery.min_budget_usd`, `discovery.max_budget_usd`) applies to fixed projects only, because hourly budgets are rates, not totals; hourly projects are governed by the floor and ceiling check. Supported currencies are an allow list of two minor digit currencies (`discovery.supported_currencies`, default `USD, EUR, GBP, AUD, CAD, NZD, INR`); anything else is skipped with `skip_reason = unsupported_currency`.
* **Stored snapshot.** The floor, ceiling, exchange rate, and clamped hours used for revision 1 are stored on `draft_revisions` (`floor_minor`, `ceiling_minor`, `exchange_rate`, `hours_low_clamped`) and copied unchanged to every later revision. Owner edits are validated against the stored numbers, never against a fresh estimate, so a valid range always exists for edits and the card shows the same floor the check uses.
* **Owner edits.** A price the owner types below the floor or above the ceiling is always refused; the ceiling is a typo guard. Until 2026-12-23 the configuration could ask for a confirmation instead. That was removed: the card and the submit refuse such a price anyway, so it could never have worked. To bid outside the limits, the owner changes the limits in the configuration.
* **Submit time check.** The snapshot was written by whoever inserted the revision, possibly the laptop (`fa_mcp`), so it is never trusted on its own: a forged `exchange_rate` of 1000 would otherwise shrink the floor of a USD project to cents. The submit job reads the live project in its preflight, requires the live currency to equal the revision currency, and computes a trusted base floor and trusted ceiling from the live exchange rate and budget. The effective floor is the highest of the stored floor, the trusted base floor, and the hours floor recomputed with the live rate and capped at the trusted ceiling; the effective ceiling is the lower of the stored and trusted ceilings. A database trigger also requires every later revision to carry the snapshot of the revision before it. With unchanged configuration and rates the numbers are identical. A `FloorAboveCeilingError` or an amount outside the range (the configuration or the live project changed after approval, or the stored snapshot was forged) cancels the draft with reason `price_policy` and no POST.
* Round to the currency's minor unit rules, validate the period range, and record every adjustment in `policy_adjustments`.

The same function validates owner edited prices and MCP proposed prices at edit time and again at submit time.

## Alternatives considered

* **LLM alone decides the number.** Rejected: injectable and unbounded.
* **Pure formula, no LLM.** Rejected: loses scope and competition nuance the owner values.
* **Floor only applied to AI output, not owner edits.** Rejected: the owner explicitly wants the floor enforced in code, and a typo guard on owner input is cheap.
* **Ceiling wins over floor.** Rejected: it would produce bids below the owner's minimum, violating success criterion 3.
* **One check at the filter stage only.** Rejected: the estimate based floor does not exist there, so a project could pass and then be clamped above its ceiling.
* **Recompute the floor from a fresh estimate at edit and submit time.** Rejected: LLM output varies between calls, so the owner could approve a price that a later recomputation refuses. The stored snapshot makes the checks deterministic.
* **Bound hours by `ceiling / min_hourly_rate_usd`.** Rejected: separate rounding of floor and ceiling produced a floor above the ceiling. Capping the rounded hours term at the rounded ceiling is exact.

## Consequences

* The floor and ceiling are unit tested at every boundary, including the conflict case, the rounding case (33.33 USD budget), the hours term cap, the hours clamp to `[0, 10000]`, the implausible exchange rate rejection, and the post analysis check, and cannot be bypassed by content.
* Owner flexibility is limited by config, which can be changed deliberately outside an approval flow; a config change after approval can cancel an approved draft at submit time.
* USD floors with API exchange rates replace per currency floor tables; a stale or wrong rate affects the floor, so the rate used is stored on the revision.
* The revision table carries four extra typed columns; they are copied forward on edits and are immutable like the rest of the revision.
* Hourly projects are not filtered by the USD budget window, so the ceiling and floor check is their only price gate.
