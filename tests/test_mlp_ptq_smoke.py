"""Execute the five PTQ pipelines with tiny offline MNIST-shaped data."""

import csv
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import numpy as np
import torch


REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "Notebooks"))

from mlp_integer_inference import QuantizedLayer, infer_integer
from mlp_ptq_export import read_hex_words
from mlp_quantization import FixedFormat
from mlp_quantization_experiment import ExperimentConfig, ExperimentRunner, default_matrix


SYNTHETIC_SPLIT = (60, 10, 10)
TOPOLOGIES = ("64_32", "256", "256_128", "500_500", "512_256_128")


def synthetic_mnist():
    """Return small independent training and test fixtures, both in raw bytes."""
    rng = np.random.default_rng(17)
    datasets = []
    for repeats in (8, 2):
        labels = rng.permutation(np.tile(np.arange(10, dtype=np.int64), repeats))
        pixels = rng.integers(0, 32, (len(labels), 784), dtype=np.uint8)
        for index, label in enumerate(labels):
            pixels[index, 32 * label:32 * label + 24] = 255
        datasets.append((pixels, labels))
    return tuple(datasets)


class ExperimentSmokeTests(unittest.TestCase):
    def test_five_topologies_execute_with_one_training_run_and_validation_only_selection(self):
        training, test = synthetic_mnist()
        requested_splits = []

        def load_fixture(_directory, *, train, download):
            self.assertFalse(download)
            requested_splits.append(train)
            return training if train else test

        original_threads = torch.get_num_threads()
        self.addCleanup(torch.set_num_threads, original_threads)
        torch.set_num_threads(1)
        split_digest = None
        with TemporaryDirectory() as temp, patch(
            "mlp_quantization_experiment.load_mnist", side_effect=load_fixture
        ):
            for position, topology in enumerate(TOPOLOGIES):
                with self.subTest(topology=topology):
                    matrix = default_matrix()
                    full = position == 0
                    config = ExperimentConfig(
                        topology_id=topology,
                        epochs=1,
                        batch_size=16,
                        max_accuracy_drop_pp=100,
                        matrix=matrix if full else tuple(spec for spec in matrix if spec.configuration_id == "E7"),
                        run_sensitivity=full,
                        run_acc32=full,
                        output_dir=temp,
                        download=False,
                    )
                    runner = ExperimentRunner(config, split_sizes=SYNTHETIC_SPLIT)
                    begin = len(requested_splits)
                    with self.assertRaises(RuntimeError):
                        runner.test_and_export()
                    runner.prepare()
                    self.assertEqual(len(runner.history), 1)
                    self.assertEqual(runner.dimensions[0], 784)
                    self.assertEqual(runner.dimensions[-1], 10)
                    self.assertTrue((runner.run_dir / "float_model.pt").is_file())
                    runner.sweep()
                    runner.select()
                    self.assertEqual(requested_splits[begin:], [True])
                    self.assertTrue(runner.recommendations)
                    self.assertTrue(runner.pareto_rows)
                    self.assertTrue(all(row["valid"] for row in runner.pareto_rows))
                    validation_ids = {row["configuration_id"] for row in runner.validation_rows}
                    self.assertIn("E7", validation_ids)
                    if full:
                        self.assertTrue({f"E{i}" for i in range(10)} <= validation_ids)
                        self.assertTrue(any(name.startswith("W_only_") for name in validation_ids))
                        self.assertTrue(any(name.startswith("A_only_") for name in validation_ids))
                        self.assertTrue(any(name.endswith("_acc32") for name in validation_ids))

                    runner.test_and_export()
                    self.assertEqual(requested_splits[begin:], [True, False])
                    self._check_exports(runner, test[1])
                    split_record = json.loads((runner.run_dir / "dataset_split.json").read_text())
                    if split_digest is None:
                        split_digest = split_record["indices_sha256"]
                    self.assertEqual(split_record["indices_sha256"], split_digest)

                    if full:
                        restored = ExperimentRunner(
                            replace(config, model_mode="load", checkpoint_path=runner.run_dir / "float_model.pt"),
                            split_sizes=SYNTHETIC_SPLIT,
                        )
                        restored.prepare()
                        self.assertNotEqual(restored.run_dir, runner.run_dir)
                        self.assertTrue(restored.model.ptq_metadata["split_verified"])
                        self.assertEqual(restored.history, runner.history)
                        for old, saved in zip(runner.weights + runner.biases, restored.weights + restored.biases):
                            np.testing.assert_array_equal(old, saved)

    def _check_exports(self, runner, test_labels):
        expected_files = {
            "float_model.pt", "experiment_config.json", "dataset_split.json",
            "parameter_statistics.csv", "activation_statistics.csv", "validation_sweep.csv",
            "pareto_front.csv", "test_metrics.json", "predictions.csv", "sha256.json",
        }
        self.assertTrue(expected_files <= {path.name for path in runner.run_dir.iterdir()})
        with (runner.run_dir / "predictions.csv").open(newline="") as stream:
            predictions = list(csv.DictReader(stream))
        self.assertEqual([int(row["image_index"]) for row in predictions], list(range(len(test_labels))))
        self.assertEqual([int(row["label"]) for row in predictions], test_labels.tolist())
        for metrics in runner.test_metrics.values():
            matrix = np.asarray(metrics["confusion_matrix"])
            self.assertEqual(matrix.shape, (10, 10))
            self.assertEqual(matrix.sum(), len(test_labels))

        manifest = json.loads((runner.run_dir / "sha256.json").read_text())["files"]
        self.assertTrue(expected_files - {"sha256.json"} <= manifest.keys())
        for name, digest in manifest.items():
            with (runner.run_dir / name).open("rb") as stream:
                self.assertEqual(hashlib.file_digest(stream, "sha256").hexdigest(), digest, name)

        selected = runner.run_dir / "selected_configurations"
        configurations = sorted(selected.iterdir())
        self.assertEqual({path.name for path in configurations}, set(runner.recommendations.values()))
        valid_integer = {row["configuration_id"] for row in runner.validation_rows
                         if row["study"] == "integer" and row["valid"]}
        additional = runner.run_dir / "validation_configurations"
        self.assertEqual({path.name for path in additional.iterdir()},
                         valid_integer - set(runner.recommendations.values()))
        for path in additional.iterdir():
            metadata = json.loads((path / "quantization.json").read_text())
            self.assertEqual(metadata["reference_split"], "validation")
            self.assertIsNone(metadata["test_status"])
            self.assertEqual(len((path / "sim/expected.mem").read_text().splitlines()), 20)
        for name, fmt in (("E1", "Q10.22"), ("E2", "Q4.28")):
            mem = runner.run_dir / "legacy_configurations" / name / "mem"
            self.assertEqual((mem / "weight_format.txt").read_text().strip(), fmt)
            for i, (inputs, outputs) in enumerate(zip(runner.dimensions, runner.dimensions[1:]), 1):
                prefix = f"mlp_{runner.config.topology_id}_H{i}"
                self.assertEqual((mem / f"{prefix}W.mem").stat().st_size, 9 * inputs * outputs)
                self.assertEqual((mem / f"{prefix}B.mem").stat().st_size, 9 * outputs)
        for directory in configurations:
            metadata = json.loads((directory / "quantization.json").read_text())
            self.assertEqual(metadata["topology"], list(runner.dimensions))
            self.assertEqual(metadata["rounding"], "nearest_even")
            self.assertEqual(len(metadata["layers"]), len(runner.dimensions) - 1)
            for layer in metadata["layers"]:
                self.assertEqual(layer["bias_frac_bits"], layer["input_frac_bits"] + layer["weight_frac_bits"])
            with np.load(directory / "quantized_reference.npz", allow_pickle=False) as reference:
                self._check_reference(directory, metadata, reference, len(test_labels))

    def _check_reference(self, directory, metadata, reference, sample_count):
        self.assertEqual(reference["logits"].shape, (sample_count, metadata["topology"][-1]))
        self.assertTrue(np.issubdtype(reference["logits"].dtype, np.signedinteger))
        memory_paths = sorted((directory / "mem").glob("*.mem"))
        self.assertEqual(len(memory_paths), 2 * len(metadata["layers"]))
        layers = []
        for layer in metadata["layers"]:
            layer_id = layer["layer"]
            shape = (layer["outputs"], layer["inputs"])
            weight_path, bias_path = (directory / layer[f"{name}_file"] for name in ("weight", "bias"))
            self.assertIn(weight_path, memory_paths)
            self.assertIn(bias_path, memory_paths)
            weights = read_hex_words(weight_path, layer["weight_bits"], signed=layer["weight_signed"], shape=shape)
            biases = read_hex_words(bias_path, layer["bias_bits"], signed=layer["bias_signed"], shape=shape[:1])
            np.testing.assert_array_equal(weights, reference[f"layer_{layer_id}_weights"])
            np.testing.assert_array_equal(biases, reference[f"layer_{layer_id}_bias"])
            layers.append(QuantizedLayer(
                weights, biases,
                self._format(layer, "weight"),
                self._format(layer, "bias"),
                self._format(layer, "output"),
                accumulator_bits=layer["accumulator_bits"],
                activation=layer["activation"],
                n_mult=layer["n_mult"],
                product_bits=layer["product_bits"],
            ))
        replay = infer_integer(reference["input_codes"], self._format(metadata["layers"][0], "input"), layers)
        np.testing.assert_array_equal(replay.logits, reference["logits"])

    def _format(self, layer, kind):
        signed = layer[f"{kind}_signed"]
        return FixedFormat(layer[f"{kind}_bits"], layer[f"{kind}_frac_bits"], signed=signed,
                           symmetric=signed and layer[f"{kind}_qmin"] == -layer[f"{kind}_qmax"])


if __name__ == "__main__":
    unittest.main()
