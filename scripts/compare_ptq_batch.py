"""Compare an RTL batch report with the matching PTQ notebook test run."""

import argparse
import csv
import json
from pathlib import Path
import sys

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "Notebooks"))
from mlp_ptq_metrics import classification_metrics


def compare(metrics_file, run):
    report = json.loads(metrics_file.read_text())
    topology, config = report["topology_id"], report["configuration_id"]
    batch, count = report["batch"], report["images"]
    if json.loads((run / "experiment_config.json").read_text())["topology_id"] != topology:
        raise ValueError("Notebook topology differs from the simulated topology")
    predictions = metrics_file.with_name(f"ptq_{topology}_{config}_batch_{batch:02d}_predictions.csv")
    with predictions.open(newline="") as stream:
        rtl = list(csv.DictReader(stream))
    indices = list(range(1000 * batch, 1000 * batch + count))
    if not 1 <= count <= 1000 or [int(row["image_index"]) for row in rtl] != indices:
        raise ValueError("Incomplete or unordered RTL predictions for this batch")
    columns = [f"{config}_logit_{digit}" for digit in range(10)]
    with (run / "predictions.csv").open(newline="") as stream:
        rows = csv.DictReader(stream)
        if not {config, "E0", *columns}.issubset(rows.fieldnames or []):
            raise ValueError(f"The notebook did not export official test predictions for {config}")
        reference = [row for row in rows if indices[0] <= int(row["image_index"]) <= indices[-1]]
    if [int(row["image_index"]) for row in reference] != indices:
        raise ValueError("Missing, duplicate or unordered reference images")
    labels = [int(r["label"]) for r in rtl]
    if labels != [int(r["label"]) for r in reference]:
        raise ValueError("RTL labels differ from the notebook test labels")
    observed = np.array([int(r["prediction"]) for r in rtl])
    quantized = np.array([int(r[config]) for r in reference])
    float_predictions = [int(r["E0"]) for r in reference]
    metrics = classification_metrics(labels, observed, float_predictions, 10)
    logits = np.array([[int(r[f"logit_{k}"]) for k in range(10)] for r in rtl])
    expected = np.array([[int(r[col]) for col in columns] for r in reference])
    return {
        "images": count,
        "prediction_mismatches_ptq": int(np.count_nonzero(observed != quantized)),
        "logit_mismatches_ptq": int(np.count_nonzero(logits != expected)),
        "max_abs_logit_error_codes": int(np.max(np.abs(logits - expected))),
        "agreement_float32": metrics["agreement"],
        "accuracy_drop_pp_vs_float32": metrics["accuracy_drop_pp"],
        "metrics_match": (
            metrics["confusion_matrix"] == report["confusion_matrix"]
            and all(np.isclose(metrics[key], report[key], rtol=0, atol=1e-9)
                    for key in ("accuracy", "macro_f1", "weighted_f1"))
            and all(all(np.isclose(left[k], right[k], rtol=0, atol=1e-9)
                        for k in ("digit", "support", "precision", "recall", "f1"))
                    for left, right in zip(metrics["per_class"], report["per_class"], strict=True))
        ),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("metrics_file", type=Path)
    parser.add_argument("notebook_run", type=Path)
    args = parser.parse_args()
    result = compare(args.metrics_file, args.notebook_run)
    print(json.dumps(result, indent=2))
    sys.exit(int(bool(result["prediction_mismatches_ptq"] or result["logit_mismatches_ptq"]
                      or not result["metrics_match"])))
