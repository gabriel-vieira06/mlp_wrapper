"""Validation-only Pareto analysis and controlled configuration selection."""

from dataclasses import dataclass
from math import isclose, isfinite, sqrt

OBJECTIVES = (
    "accuracy",
    "weight_bits_total",
    "activation_bits_total",
    "max_operand_bits",
    "mac_cost_proxy",
)
DEFAULT_TIE_BREAK = (
    "-accuracy", "storage_bits_total", "mac_cost_proxy", "max_operand_bits", "configuration_id"
)


@dataclass(frozen=True)
class SelectionResult:
    pareto: list[dict]
    recommendations: dict[str, str]
    eligible_ids: tuple[str, ...]


def _objectives(row):
    accuracy, *costs = (row[key] for key in OBJECTIVES)
    if not isfinite(accuracy) or not 0 <= accuracy <= 1:
        raise ValueError("accuracy must be a fraction in [0, 1]")
    if any(not isfinite(cost) or cost < 0 for cost in costs):
        raise ValueError("Pareto costs must be finite nonnegative numbers")
    # Use minimization throughout the Pareto calculation.
    return (1 - accuracy, *costs)


def _dominates(left, right):
    return all(a <= b for a, b in zip(left, right)) and any(
        a < b for a, b in zip(left, right)
    )


def _tie_key(row, tie_break):
    values = []
    for field in tie_break:
        key = field.removeprefix("-")
        if key == "configuration_id":
            values.append(row[key])
        else:
            value = row[key]
            if not isfinite(value):
                raise ValueError(f"{key} must be finite to break ties")
            values.append(-value if field.startswith("-") else value)
    return (*values, row["configuration_id"])


def _compromise(candidates, objectives, tie_break):
    vectors = [objectives[row["configuration_id"]] for row in candidates]
    lows = [min(column) for column in zip(*vectors)]
    highs = [max(column) for column in zip(*vectors)]

    def metric(row):
        vector = objectives[row["configuration_id"]]
        distance = sqrt(sum(
            ((value - low) / (high - low)) ** 2
            for value, low, high in zip(vector, lows, highs)
            if high > low
        ))
        return distance, _tie_key(row, tie_break)

    return min(candidates, key=metric)


def select_configurations(
    rows, float_accuracy, max_accuracy_drop_pp=0.5, *, tie_break=DEFAULT_TIE_BREAK
):
    """List the valid Pareto front and recommend only tolerance-eligible rows.

    Use fractional accuracy and percentage-point tolerance. Set selectable to
    False on reference or sensitivity rows. Tie fields sort ascending by
    default, with a leading minus sign for descending numeric fields.
    """
    if not isfinite(float_accuracy) or not 0 <= float_accuracy <= 1:
        raise ValueError("float_accuracy must be a fraction in [0, 1]")
    if not isfinite(max_accuracy_drop_pp) or not 0 <= max_accuracy_drop_pp <= 100:
        raise ValueError("max_accuracy_drop_pp must be in [0, 100]")
    tie_break = tuple(tie_break)
    valid_fields = (*OBJECTIVES, "storage_bits_total", "bias_bits_total", "input_bits_total",
                    "logit_bits_total", "max_accumulator_bits", "bram36_parameter_geometry",
                    "bram36_total_geometry", "dsp_lanes_total", "configuration_id")
    if any(field.removeprefix("-") not in valid_fields or field == "-configuration_id"
           for field in tie_break):
        raise ValueError("invalid tie-break field")

    candidates = [row for row in rows if row["valid"] and row.get("selectable", True)]
    objectives = {row["configuration_id"]: _objectives(row) for row in candidates}
    if len(objectives) != len(candidates):
        raise ValueError("configuration IDs must be unique")

    pareto = [
        row for row in candidates
        if not any(
            _dominates(other, objectives[row["configuration_id"]]) for other in objectives.values()
        )
    ]
    pareto.sort(key=lambda row: _tie_key(row, tie_break))
    minimum = float_accuracy - max_accuracy_drop_pp / 100
    eligible = [
        row for row in candidates
        if row["accuracy"] >= minimum or isclose(row["accuracy"], minimum, rel_tol=0, abs_tol=1e-12)
    ]
    if not eligible:
        return SelectionResult(pareto, {}, ())

    best_accuracy = min(eligible, key=lambda row: (-row["accuracy"], _tie_key(row, tie_break)))
    least_storage = min(eligible, key=lambda row: (row["storage_bits_total"], _tie_key(row, tie_break)))
    eligible_ids = tuple(sorted(row["configuration_id"] for row in eligible))
    eligible_front = [row for row in pareto if row["configuration_id"] in eligible_ids]
    recommendations = {
        "highest_accuracy": best_accuracy["configuration_id"],
        "lowest_storage": least_storage["configuration_id"],
        "compromise": _compromise(eligible_front, objectives, tie_break)["configuration_id"],
    }
    compatible = [row for row in eligible if row.get("pynq_compatible", False)]
    if compatible:
        compatible_front = [
            row for row in compatible
            if not any(
                _dominates(objectives[other["configuration_id"]], objectives[row["configuration_id"]])
                for other in compatible
            )
        ]
        recommendations["pynq_compatible"] = _compromise(
            compatible_front, objectives, tie_break
        )["configuration_id"]
    return SelectionResult(pareto, recommendations, eligible_ids)
