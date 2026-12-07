"""Classification and numerical-error metrics shared by PTQ experiments."""

import numpy as np


def classification_metrics(labels, predictions, reference, class_count):
    """Use rows for true classes and columns for predicted classes."""
    labels, predictions, reference = map(np.asarray, (labels, predictions, reference))
    if (
        labels.ndim != 1 or not labels.size or labels.shape != predictions.shape
        or labels.shape != reference.shape
        or any(values.min() < 0 or values.max() >= class_count for values in (labels, predictions, reference))
    ):
        raise ValueError("expected equal non-empty vectors of valid class indices")
    confusion = np.bincount(
        class_count * labels + predictions, minlength=class_count**2
    ).reshape(class_count, class_count)
    correct = confusion.diagonal()
    support = confusion.sum(axis=1)
    predicted = confusion.sum(axis=0)

    def ratio(numerators, denominators):
        return np.divide(
            numerators, denominators, where=denominators != 0, out=np.zeros(class_count)
        )

    precision, recall = ratio(correct, predicted), ratio(correct, support)
    f1 = ratio(2 * precision * recall, precision + recall)
    accuracy = float(correct.sum() / len(labels))
    return {
        "accuracy": accuracy,
        "accuracy_drop_pp": 100 * (float(np.mean(labels == reference)) - accuracy),
        "agreement": float(np.mean(predictions == reference)),
        "macro_f1": float(f1.mean()),
        "weighted_f1": float(np.average(f1, weights=support)),
        "per_class": [
            {
                "digit": digit,
                "accuracy": float(recall[digit]),
                "precision": float(precision[digit]),
                "recall": float(recall[digit]),
                "f1": float(f1[digit]),
                "support": int(support[digit]),
            }
            for digit in range(class_count)
        ],
        "confusion_matrix": confusion.tolist(),
    }


def error_metrics(reference, observed):
    difference = np.subtract(reference, observed, dtype=np.float64)
    absolute = np.abs(difference)
    return {
        "mae": float(absolute.mean()),
        "mse": float(np.mean(np.square(difference))),
        "max_abs_error": float(absolute.max()),
    }


def layer_error(reference, observed, label):
    return {f"{label}_{key}": value for key, value in error_metrics(reference, observed).items()}
