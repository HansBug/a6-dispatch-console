"""Read-only counterfactuals for a model that cannot meet the selected sourcing policy."""
import math

from dispatch import optimize


def capacity_diagnostic(snapshot, policy, plan, score_rows):
    cap = policy["merchant_cap"]
    n1 = policy["require_n_minus_one"]
    survivors = math.ceil(1 / cap - 1e-12)
    domains = {r["domain"] for r in score_rows if not r.get("exclusions") and r.get("domain") is not None}
    count = len(domains)
    result = dict(eligible_domains=count, minimum_domains=survivors + int(n1),
                  minimum_surviving_domains=survivors, domain_shortfall=max(0, survivors + int(n1) - count),
                  required_cap_if_one_lost=(1 / (count - 1)) if count >= 2 else None, rows=[])
    if plan.get("feasible") is not False or not domains:
        return result
    alternatives = [("single_loss_cap_50", True, 0.5), ("single_loss_cap_100", True, 1.0),
                    ("normal_only_cap_50", False, 0.5)]
    for label, keep_n1, trial_cap in alternatives:
        if (trial_cap == cap and keep_n1 == n1) or trial_cap < cap:
            continue
        row = dict(label=label, n_minus_one=keep_n1, merchant_cap=trial_cap,
                   forecast_per_hour=policy["forecast_attempts_per_hour"], weights=[],
                   usd_per_expected_delivery=None, expected_ttft_ms=None)
        if count < math.ceil(1 / trial_cap - 1e-12) + int(keep_n1):
            row["feasible"] = False
        else:
            # This analysis uses the full public quotes; it never calls the writer or attaches a credential.
            alternative, _ = optimize.solve(snapshot, dict(policy, require_n_minus_one=keep_n1,
                merchant_cap=trial_cap, compare_selector_scenarios=False))
            row["feasible"] = alternative["feasible"]
            if alternative["feasible"]:
                metrics = alternative["metrics"]
                row.update(usd_per_expected_delivery=metrics["usd_per_expected_delivery"],
                           expected_ttft_ms=metrics.get("planning_ttft_ms"),
                           weights=[{"supplier_id": r["supplier_id"], "share": r["share"]}
                                    for r in alternative["accounts"] if r["share"] > 1e-7])
        result["rows"].append(row)
    return result
