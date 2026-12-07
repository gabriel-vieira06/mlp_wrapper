"""Validate the experimental split, resource estimates and selection rules."""

import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

import nbformat
import numpy as np
import torch


REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "Notebooks"))

from mlp_calibration import (
    activation_statistics, float_trace, model_parameters, parameter_statistics,
    prepare_float_model, split_fingerprint, stratified_split,
)
from mlp_hardware_estimation import estimate_hardware
from mlp_ptq_selection import select_configurations


class SplitTests(unittest.TestCase):
    def test_mnist_split_counts_coverage_and_reproducibility(self):
        labels = np.repeat(np.arange(10), 6_000)
        split = stratified_split(labels, seed=42)
        repeated = stratified_split(labels, seed=42)
        reseeded = stratified_split(labels, seed=43)
        self.assertEqual(set(split), {"train", "calibration", "validation"})
        for name, size in (("train", 50_000), ("calibration", 5_000), ("validation", 5_000)):
            self.assertEqual(len(split[name]), size)
            np.testing.assert_array_equal(split[name], repeated[name])
            self.assertFalse(np.array_equal(split[name], reseeded[name]))
            np.testing.assert_array_equal(np.bincount(labels[split[name]]), np.full(10, size // 10))
        np.testing.assert_array_equal(
            np.sort(np.concatenate(list(split.values()))), np.arange(len(labels))
        )

    def test_uneven_class_counts_keep_exact_non_overlapping_sizes(self):
        labels = np.repeat(np.arange(3), [13, 9, 7])
        split = stratified_split(labels, seed=8, sizes=(19, 4, 6))
        self.assertEqual([len(split[name]) for name in ("train", "calibration", "validation")], [19, 4, 6])
        np.testing.assert_array_equal(
            np.sort(np.concatenate(list(split.values()))), np.arange(len(labels))
        )
        self.assertTrue(all(len(np.unique(labels[part])) == 3 for part in split.values()))
        with self.assertRaises(ValueError):
            stratified_split(labels, sizes=(20, 4, 6))


class FloatCheckpointTests(unittest.TestCase):
    def test_checkpoint_preserves_float32_parameters_and_verifies_split_provenance(self):
        pixels = np.array([[0, 255], [255, 0], [255, 255], [0, 0]], dtype=np.uint8)
        labels = np.array([0, 1, 1, 0], dtype=np.int64)
        digest = split_fingerprint([2, 1, 0, 3])
        self.assertNotEqual(digest, split_fingerprint([0, 1, 2, 3]))
        with TemporaryDirectory() as tmp:
            trained_checkpoint = Path(tmp) / "trained.pt"
            trained, history = prepare_float_model(
                (2, 3, 2), pixels, labels, checkpoint_path=trained_checkpoint,
                epochs=1, batch_size=2, split_digest=digest, verbose=False,
            )
            self.assertEqual([row["epoch"] for row in history], [1])
            self.assertTrue(trained.ptq_metadata["split_verified"])
            with self.assertRaisesRegex(ValueError, "indices"):
                prepare_float_model(
                    (2, 3, 2), checkpoint_path=Path(tmp) / "wrong_split.pt",
                    load_checkpoint=trained_checkpoint, split_digest="different",
                )
            loaded, loaded_history = prepare_float_model(
                (2, 3, 2), checkpoint_path=Path(tmp) / "loaded.pt",
                load_checkpoint=trained_checkpoint, split_digest=digest,
            )
            self.assertTrue(loaded.ptq_metadata["split_verified"])
            self.assertEqual(loaded_history, history)
            trained_trace = float_trace(trained, pixels)
            loaded_trace = float_trace(loaded, pixels)
            self.assertEqual(list(loaded_trace), ["input", "layer_1_pre", "layer_1_post", "logits"])
            for name in trained_trace:
                np.testing.assert_array_equal(loaded_trace[name], trained_trace[name])
                self.assertEqual(loaded_trace[name].dtype, np.float32)
            np.testing.assert_array_equal(loaded_trace["input"], pixels / np.float32(255))
            np.testing.assert_array_equal(loaded_trace["layer_1_post"], np.maximum(loaded_trace["layer_1_pre"], 0))
            self.assertEqual(len(activation_statistics(loaded_trace)), 4)
            self.assertEqual(len(parameter_statistics(*model_parameters(loaded))), 4)

    def test_plain_state_dict_is_supported_but_does_not_claim_split_verification(self):
        with TemporaryDirectory() as tmp:
            model = torch.nn.Sequential(torch.nn.Flatten(), torch.nn.Linear(2, 2))
            source = Path(tmp) / "plain.pt"
            torch.save(model.state_dict(), source)
            with self.assertWarnsRegex(UserWarning, "Checkpoint sem índices verificáveis"):
                loaded, history = prepare_float_model(
                    (2, 2), checkpoint_path=Path(tmp) / "copy.pt",
                    load_checkpoint=source, split_digest="known",
                )
            self.assertFalse(loaded.ptq_metadata["split_verified"])
            self.assertFalse(history)
            self.assertTrue(torch.equal(loaded[1].weight, model[1].weight))


def candidate(configuration_id, accuracy, weights, activations, operand, cost,
              *, valid=True, selectable=True, pynq=True):
    return {
        "configuration_id": configuration_id,
        "accuracy": accuracy,
        "weight_bits_total": weights,
        "activation_bits_total": activations,
        "max_operand_bits": operand,
        "mac_cost_proxy": cost,
        "storage_bits_total": weights + activations,
        "valid": valid,
        "selectable": selectable,
        "pynq_compatible": pynq,
    }


class SelectionTests(unittest.TestCase):
    def test_multiobjective_pareto_and_tolerance_use_validation_only(self):
        rows = [
            candidate("higher_accuracy", 0.95, 400, 80, 16, 4000, pynq=False),
            candidate("small", 0.948, 205, 120, 12, 2400),
            candidate("lower_activation_storage", 0.946, 300, 60, 12, 1800),
            candidate("dominated", 0.946, 350, 130, 16, 4100),
            candidate("below_threshold", 0.94, 100, 20, 8, 700),
            candidate("overflow", 1.0, 1, 1, 2, 1, valid=False),
            candidate("reference", 0.95, 1, 1, 2, 1, selectable=False),
        ]
        result = select_configurations(rows, 0.95, max_accuracy_drop_pp=0.5)

        self.assertEqual(
            {row["configuration_id"] for row in result.pareto},
            {"higher_accuracy", "small", "lower_activation_storage", "below_threshold"},
        )
        self.assertEqual(
            set(result.eligible_ids), {"higher_accuracy", "small", "lower_activation_storage", "dominated"}
        )
        self.assertEqual(result.recommendations["highest_accuracy"], "higher_accuracy")
        self.assertEqual(result.recommendations["lowest_storage"], "small")
        self.assertIn(result.recommendations["compromise"], {"higher_accuracy", "small", "lower_activation_storage"})
        self.assertIn(result.recommendations["pynq_compatible"], {"small", "lower_activation_storage"})

    def test_no_candidate_meeting_tolerance_returns_no_selection(self):
        row = candidate("far", 0.9, 100, 20, 8, 700)
        result = select_configurations([row], 0.95, max_accuracy_drop_pp=0.5)
        self.assertFalse(result.eligible_ids)
        self.assertFalse(any(result.recommendations.values()))
        self.assertEqual([row["configuration_id"] for row in result.pareto], ["far"])


class HardwareTests(unittest.TestCase):
    def test_storage_estimates_use_output_major_parameter_counts(self):
        layers = [
            {"input_bits": 8, "weight_bits": 12, "bias_bits": 32,
             "output_bits": 8, "accumulator_bits": 48},
            {"input_bits": 8, "weight_bits": 8, "bias_bits": 24,
             "output_bits": 16, "accumulator_bits": 48},
        ]
        estimate = estimate_hardware((4, 2, 1), layers, n_mult=2)
        for key, expected in {
            "weight_bits_total": 112,
            "bias_bits_total": 88,
            "input_bits_total": 32,
            "activation_bits_total": 16,
            "logit_bits_total": 16,
            "storage_bits_total": 264,
        }.items():
            self.assertEqual(estimate[key], expected, key)
        self.assertTrue(estimate["pynq_compatible"])

    def test_native_multiplier_dimensions_allow_swapping_but_reject_wider_operand(self):
        def estimate(input_bits, weight_bits):
            return estimate_hardware(
                (4, 2), [{"input_bits": input_bits, "weight_bits": weight_bits, "bias_bits": 32,
                          "output_bits": 16, "accumulator_bits": 48}],
            )

        self.assertTrue(estimate(18, 25)["pynq_compatible"])
        self.assertTrue(estimate(25, 18)["pynq_compatible"])
        self.assertFalse(estimate(19, 25)["pynq_compatible"])


class NotebookTests(unittest.TestCase):
    def test_all_topologies_have_a_valid_notebook_with_compilable_code(self):
        catalog = json.loads((REPO / "Vivado" / "topologies" / "topologies.json").read_text())
        expected = {f"mlp_{key}_ptq.ipynb" for key in catalog}
        self.assertEqual(len(expected), 5)
        found = {path.name for path in (REPO / "Notebooks").glob("mlp_*_ptq.ipynb")}
        self.assertEqual(found, expected)
        for filename in sorted(found):
            with self.subTest(notebook=filename):
                notebook = nbformat.read(REPO / "Notebooks" / filename, as_version=4)
                nbformat.validate(notebook)
                code_cells = [cell for cell in notebook.cells if cell.cell_type == "code"]
                self.assertGreaterEqual(len(code_cells), 3)
                for index, cell in enumerate(code_cells):
                    compile(cell.source, f"{filename}#{index}", "exec")
                    self.assertFalse(cell.outputs)


if __name__ == "__main__":
    unittest.main()
