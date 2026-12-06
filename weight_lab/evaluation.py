"""Domain evaluation: turn measurement records into exact linear constraints."""

from __future__ import annotations

import json
from dataclasses import dataclass
from fractions import Fraction
from typing import Any, Iterable, Sequence

from .solver import Inequality, as_fraction, decimal_text, feasible, maximize


def utc_now() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def row_to_dict(row: Any | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


def measurement_constraints(
    measurement: Any, asset_index: dict[str, int]
) -> list[Inequality]:
    """Convert one measurement row into its two interval inequalities."""
    m = dict(measurement)
    measurement_id = str(m["id"])
    lower = as_fraction(m["lower_g"])
    upper = as_fraction(m["upper_g"])
    kind = m["kind"]

    if kind == "individual":
        expression = {asset_index[m["asset_id"]]: Fraction(1)}
        target = m["asset_id"]
    elif kind == "difference":
        expression = {
            asset_index[m["asset_a_id"]]: Fraction(1),
            asset_index[m["asset_b_id"]]: Fraction(-1),
        }
        target = f"{m['asset_a_id']} - {m['asset_b_id']}"
    elif kind == "sum":
        expression = {
            asset_index[m["asset_a_id"]]: Fraction(1),
            asset_index[m["asset_b_id"]]: Fraction(1),
        }
        target = f"{m['asset_a_id']} + {m['asset_b_id']}"
    else:  # pragma: no cover - CHECK constraint prevents this
        raise ValueError(f"unknown measurement kind {kind}")

    number = f"{m['measurement_no']}#v{m['version']}"
    upper_label = f"{number}: {target} <= {decimal_text(upper)}g"
    lower_label = f"{number}: {target} >= {decimal_text(lower)}g"

    # expression <= upper
    upper_row = Inequality(
        coefficients=expression,
        rhs=upper,
        source_id=measurement_id,
        kind=f"{kind}-upper",
        label=upper_label,
    )
    # -expression <= -lower, i.e. expression >= lower
    lower_expression = {column: -coefficient for column, coefficient in expression.items()}
    lower_row = Inequality(
        coefficients=lower_expression,
        rhs=-lower,
        source_id=measurement_id,
        kind=f"{kind}-lower",
        label=lower_label,
    )
    return [upper_row, lower_row]


def build_constraints(
    measurements: Sequence[Any], asset_index: dict[str, int]
) -> list[Inequality]:
    constraints: list[Inequality] = []
    for measurement in measurements:
        constraints.extend(measurement_constraints(measurement, asset_index))
    return constraints


def find_conflicting_source_ids(
    measurements: Sequence[Any], asset_index: dict[str, int]
) -> tuple[list[str], list[dict[str, str]]]:
    """Find an irreducible inconsistent subset of inequality constraints.

    The deletion filter removes an inequality whenever the remaining set is
    still infeasible.  The surviving inequalities form a minimal conflict;
    their source measurement IDs are returned for the API response.
    """
    constraints = build_constraints(measurements, asset_index)
    if feasible(constraints, len(asset_index)):
        return [], []

    active = set(range(len(constraints)))
    for index in range(len(constraints)):
        if index not in active:
            continue
        trial = [constraints[j] for j in sorted(active - {index})]
        if not feasible(trial, len(asset_index)):
            active.remove(index)

    surviving = [constraints[j] for j in sorted(active)]
    source_ids: list[str] = []
    labels: list[dict[str, str]] = []
    for constraint in surviving:
        if constraint.source_id not in source_ids:
            source_ids.append(constraint.source_id)
        labels.append(
            {
                "measurement_id": constraint.source_id,
                "constraint": constraint.label,
                "side": constraint.kind,
            }
        )
    return source_ids, labels


@dataclass
class EvaluationOutcome:
    ok: bool
    measurement_feasible: bool
    min_total_g: str | None
    max_total_g: str | None
    calibration_ok: bool
    reason: str | None
    details: dict[str, Any]

    def to_json(self) -> str:
        return json.dumps(self.details, ensure_ascii=False, sort_keys=True)


def evaluate_selection(
    *,
    selected_asset_ids: Sequence[str],
    project_min_g: object,
    project_max_g: object,
    measurements: Sequence[Any],
    assets: Sequence[Any],
) -> EvaluationOutcome:
    """Check the robust total-weight guarantee for one selected state."""
    asset_index = {str(asset["asset_id"]): i for i, asset in enumerate(assets)}
    selected_set = {asset_index[asset_id] for asset_id in selected_asset_ids}
    project_min = as_fraction(project_min_g)
    project_max = as_fraction(project_max_g)

    base_details: dict[str, Any] = {
        "project_min_g": decimal_text(project_min),
        "project_max_g": decimal_text(project_max),
        "selected_assets": list(selected_asset_ids),
        "effective_measurement_count": len(measurements),
    }

    if not measurements:
        return EvaluationOutcome(
            False,
            False,
            None,
            None,
            True,
            "no-effective-measurements",
            {**base_details, "message": "没有已生效测量，不能签发或继续保证配组"},
        )

    constraints = build_constraints(measurements, asset_index)
    if not feasible(constraints, len(assets)):
        source_ids, conflict_rows = find_conflicting_source_ids(
            measurements, asset_index
        )
        conflict_measurements = [
            _measurement_summary(m)
            for m in measurements
            if str(m["id"]) in set(source_ids)
        ]
        details = {
            **base_details,
            "message": "所有已生效测量的取值域总体无解，存在相互冲突的测量",
            "conflicting_measurement_ids": source_ids,
            "conflicting_constraints": conflict_rows,
            "conflicting_measurements": conflict_measurements,
        }
        return EvaluationOutcome(
            False, False, None, None, True, "measurement-conflict", details
        )

    min_objective = [
        Fraction(-1) if i in selected_set else Fraction(0)
        for i in range(len(assets))
    ]
    max_objective = [
        Fraction(1) if i in selected_set else Fraction(0)
        for i in range(len(assets))
    ]
    min_result = maximize(min_objective, constraints, len(assets))
    max_result = maximize(max_objective, constraints, len(assets))

    if min_result.status != "optimal" or max_result.status != "optimal":
        details = {
            **base_details,
            "message": "测量约束不足以确定所选总重的有限上下界",
            "min_status": min_result.status,
            "max_status": max_result.status,
        }
        return EvaluationOutcome(
            False,
            True,
            None,
            None,
            True,
            "missing-bounds",
            details,
        )

    min_total = -min_result.objective  # type: ignore[operator]
    max_total = max_result.objective  # type: ignore[assignment]
    min_text = decimal_text(min_total)
    max_text = decimal_text(max_total)

    calibration_rows = [
        asset for asset in assets if str(asset["asset_id"]) in set(selected_asset_ids)
    ]
    bad_calibration = [
        {
            "asset_id": asset["asset_id"],
            "calibration_state": asset["calibration_state"],
            "calibration_due_date": asset["calibration_due_date"],
        }
        for asset in calibration_rows
        if asset["calibration_state"] != "valid"
    ]
    calibration_ok = not bad_calibration

    range_ok = min_total >= project_min and max_total <= project_max
    details = {
        **base_details,
        "min_total_g": min_text,
        "max_total_g": max_text,
        "min_exact": {
            "numerator": min_total.numerator,
            "denominator": min_total.denominator,
        },
        "max_exact": {
            "numerator": max_total.numerator,
            "denominator": max_total.denominator,
        },
        "range_guaranteed": range_ok,
        "calibration_ok": calibration_ok,
        "affected_calibration_assets": bad_calibration,
        "message": (
            "所选砝码总重在所有可行质量取值下均位于课题区间"
            if range_ok and calibration_ok
            else "当前证据或校准状态不能继续保证该状态"
        ),
    }

    if not range_ok:
        # Distinguish the side that fails for useful API output.
        if min_total < project_min:
            reason = "total-below-project-minimum"
        else:
            reason = "total-above-project-maximum"
    elif not calibration_ok:
        reason = "calibration-not-valid"
    else:
        reason = None

    return EvaluationOutcome(
        ok=range_ok and calibration_ok,
        measurement_feasible=True,
        min_total_g=min_text,
        max_total_g=max_text,
        calibration_ok=calibration_ok,
        reason=reason,
        details=details,
    )


def _measurement_summary(measurement: Any) -> dict[str, Any]:
    m = dict(measurement)
    return {
        "id": m["id"],
        "measurement_no": m["measurement_no"],
        "version": m["version"],
        "kind": m["kind"],
        "asset_id": m["asset_id"],
        "asset_a_id": m["asset_a_id"],
        "asset_b_id": m["asset_b_id"],
        "lower_g": m["lower_g"],
        "upper_g": m["upper_g"],
        "observed_at": m["observed_at"],
        "registered_at": m["registered_at"],
        "is_current": bool(m["is_current"]),
        "is_effective": bool(m.get("is_effective", 1)),
        "note": m["note"],
    }
