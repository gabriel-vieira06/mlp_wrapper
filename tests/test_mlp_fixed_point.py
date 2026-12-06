"""Check notebook memory exports and scores against the existing RTL oracle."""

from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

import numpy as np


REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "Notebooks"))

from mlp_fixed_point import export_memories, load_memories, load_test_batch, read_weight_format, rtl_logits


class FixedPointNotebookTests(unittest.TestCase):
    def test_export_is_row_major_and_saturates_signed_words(self):
        weights = np.array([[1.0 + 2.0**-28, -1.0], [8.0, -9.0]])
        bias = np.array([-1.0, 0.5])
        with TemporaryDirectory() as directory:
            weights_path, bias_path = export_memories(directory, "test", [(weights, bias)])
            self.assertEqual(weights_path.name, "mlp_test_H1W.mem")
            self.assertEqual(bias_path.name, "mlp_test_H1B.mem")
            self.assertEqual(read_weight_format(directory), "Q4.28")
            self.assertEqual(
                weights_path.read_text().splitlines(),
                ["10000001", "f0000000", "7fffffff", "80000000"],
            )
            self.assertEqual(bias_path.read_text().splitlines(), ["f0000000", "08000000"])
            (loaded_weights, loaded_bias), = load_memories(directory, "test", (2, 2))
            np.testing.assert_array_equal(
                loaded_weights, [[268435457, -268435456], [2147483647, -2147483648]]
            )
            np.testing.assert_array_equal(loaded_bias, [0xf0000000, 0x08000000])

    def test_q4_28_bias_and_relu_return_q10_22_scores(self):
        with TemporaryDirectory() as directory:
            export_memories(directory, "test", [
                (np.array([[0.5, -2.0], [-1.0, 0.0]]), np.array([-0.25, 0.0])),
                (np.array([[-1.75, 1.0]]), np.array([0.5])),
            ])
            layers = load_memories(directory, "test", (2, 2, 1))
            pixels = np.array([[6291456, -1048576]], dtype=np.int32)
            scores = rtl_logits(pixels, layers, weight_format=read_weight_format(directory))
            np.testing.assert_array_equal(scores, [[-5242880]])

    def test_baseline_matches_committed_rtl_scores(self):
        memory_dir = REPO / "Vivado/updated_mlp_wrapper.srcs/sources_1/new"
        tests_dir = REPO / "Vivado/topologies/test_data/mnist_batches"
        pixels, labels = load_test_batch(tests_dir, 0)
        layers = load_memories(memory_dir, "64_32", (784, 64, 32, 10))
        self.assertEqual(read_weight_format(memory_dir), "Q10.22")
        all_scores = rtl_logits(pixels[:10], layers, weight_format=read_weight_format(memory_dir))
        golden = np.loadtxt(
            REPO / "tests/expected_logits_first10.hex",
            dtype=np.uint32,
            converters=lambda word: int(word, 16),
        )
        np.testing.assert_array_equal(all_scores.view(np.uint32).ravel(), golden)
        np.testing.assert_array_equal(all_scores.argmax(axis=1), labels[:10])


if __name__ == "__main__":
    unittest.main()
