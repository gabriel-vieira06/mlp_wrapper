"""Check notebook memory exports and scores against the existing RTL oracle."""

from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

import numpy as np


REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "Notebooks"))

from mlp_fixed_point import export_memories, load_memories, load_test_batch, rtl_logits


class FixedPointNotebookTests(unittest.TestCase):
    def test_export_is_row_major_and_saturates_signed_words(self):
        weights = np.array([[1.0, -1.0], [512.0, -513.0]])
        bias = np.array([-1.0, 0.5])
        with TemporaryDirectory() as directory:
            weights_path, bias_path = export_memories(directory, "test", [(weights, bias)])
            self.assertEqual(weights_path.name, "mlp_test_H1W.mem")
            self.assertEqual(bias_path.name, "mlp_test_H1B.mem")
            self.assertEqual(
                weights_path.read_text().splitlines(),
                ["00400000", "ffc00000", "7fffffff", "80000000"],
            )
            self.assertEqual(bias_path.read_text().splitlines(), ["ffc00000", "00200000"])
            (loaded_weights, loaded_bias), = load_memories(directory, "test", (2, 2))
            np.testing.assert_array_equal(
                loaded_weights, [[4194304, -4194304], [2147483647, -2147483648]]
            )
            np.testing.assert_array_equal(loaded_bias, [0xffc00000, 0x00200000])

    def test_baseline_matches_committed_rtl_scores(self):
        memory_dir = REPO / "Vivado/updated_mlp_wrapper.srcs/sources_1/new"
        tests_dir = REPO / "Vivado/topologies/test_data/mnist_batches"
        pixels, labels = load_test_batch(tests_dir, 0)
        layers = load_memories(memory_dir, "64_32", (784, 64, 32, 10))
        all_scores = rtl_logits(pixels[:10], layers)
        golden = np.loadtxt(
            REPO / "tests/expected_logits_first10.hex",
            dtype=np.uint32,
            converters=lambda word: int(word, 16),
        )
        np.testing.assert_array_equal(all_scores.view(np.uint32).ravel(), golden)
        np.testing.assert_array_equal(all_scores.argmax(axis=1), labels[:10])


if __name__ == "__main__":
    unittest.main()
