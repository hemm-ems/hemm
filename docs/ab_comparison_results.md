# HEMM A/B Solver Comparison Report

> ⚠️ **SUPERSEDED — do not trust the numbers below (2026-07-10).**
>
> The review remediation (spec `001-review-remediation`) has landed the solver-core
> physics fixes: battery round-trip losses (FR-001), a feed-in export tariff distinct
> from the import price (FR-002), terminal-SoC neutrality, ignored-window diagnostics
> (FR-007), and executed-window metric accumulation (FR-014). The negative-cost rows
> below (e.g. onboarding −3.45 €, battery_arbitrage −4.56 €) are money-printer
> artifacts from the *old* battery model and no longer reflect the code.
>
> This report is **not yet regenerated** because that is gated on the A/B gate-metric
> rework (FR-015…FR-019): `plan_stability_ratio` is still ≡ 1.00 by construction, the
> comfort-violation metric still cannot fail for Backend B, and Backend B still ignores
> the exogenous/weather forecast — so a fresh run would still contain vacuous PASS rows.
> Regenerate via `hemm sim compare testdata/scenarios/*.yaml -o docs/ab_comparison_results.md`
> **after** FR-015…FR-019 land and the standard scenarios carry a `feed_in_price`.

**Generated:** 2026-05-11T05:39:09.412446+00:00
**Total runtime:** 6.2s

## Summary

- **Scenarios tested:** 6
- **Avg cost gap (B vs A):** +96.20%
- **Avg speed ratio (B/A):** 0.10x
- **Backend A violations:** 0
- **Backend B violations:** 0
- **Backend B convergence:** 1/6

## Per-Scenario Results

| Scenario | Cost A (€) | Cost B (€) | Gap % | Time A | Time B | B Converged |
|----------|-----------|-----------|-------|--------|--------|-------------|
| onboarding | -3.45 | -4.65 | -34.8% | 3.578s | 0.078s | No |
| battery_arbitrage | -4.56 | -1.77 | +61.1% | 0.282s | 0.047s | Yes |
| heat_pump_shift | 0.00 | 13.38 | +100.0% | 0.906s | 0.062s | No |
| ev_departure | 0.00 | 3.42 | +100.0% | 0.250s | 0.016s | No |
| water_heater_legionella | 0.00 | 0.43 | +100.0% | 0.125s | 0.016s | No |
| full_house | -4.13 | 6.23 | +250.9% | 0.750s | 0.093s | No |

## Decision Metrics (Phase 6 Gate)

| Metric | Threshold | Result | Pass |
|--------|-----------|--------|------|
| Cost gap (avg) | < 3% | 96.20% | FAIL |
| Comfort violations | B ≤ A | 0 scenarios worse | PASS |
| Plan stability | <= 1.5x A | 1.00x | PASS |
