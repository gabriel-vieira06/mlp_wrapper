"""Check fixed-point preparation, integer inference and hexadecimal words."""

from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

import numpy as np


REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "Notebooks"))

from mlp_integer_inference import infer_integer, prepare_layer
from mlp_ptq_export import read_hex_words, write_hex_words
from mlp_ptq_legacy import infer_legacy, legacy_input_codes, prepare_legacy
from mlp_quantization import (
    FixedFormat,
    choose_format,
    dequantize,
    effective_signed_bits,
    quantize,
    quantize_pixels,
    requantize,
    round_shift_even,
    sign_extend,
)


class QuantizationTests(unittest.TestCase):
    def test_calibration_preserves_range_and_handles_zero_and_negative_exponent(self):
        for values, bits, expected_frac in (
            ([-1.0, 1.0], 4, 2),
            ([-7.0, 7.0], 4, 0),
            ([-7.00001, 7.0], 4, -1),
            ([-16.0, 28.0], 4, -2),
        ):
            with self.subTest(values=values, bits=bits):
                fmt = choose_format(values, bits)
                self.assertEqual(fmt.frac_bits, expected_frac)
                _, saturated = quantize(values, fmt)
                self.assertEqual(saturated, 0)

        fmt = choose_format(np.zeros((2, 2)), 8)
        quantized, saturated = quantize(np.zeros((2, 2)), fmt)
        self.assertEqual(saturated, 0)
        np.testing.assert_array_equal(quantized, np.zeros((2, 2), dtype=np.int64))

    def test_invalid_ranges_rejected(self):
        for bad in (np.nan, np.inf, -np.inf):
            with self.subTest(value=bad):
                with self.assertRaises(ValueError):
                    choose_format([0.0, bad], 8)
                with self.assertRaises(ValueError):
                    quantize([bad], FixedFormat(8, 3))
        with self.assertRaises(ValueError):
            FixedFormat(1, 0)

    def test_rounding_clipping_and_signed_limits(self):
        fmt = FixedFormat(3, 1)
        self.assertEqual((fmt.qmin, fmt.qmax), (-3, 3))
        actual, saturated = quantize([-2, -1.5, -1.25, -0.75, -0.25, 0.25, 0.75, 1.25, 1.5, 2], fmt)
        np.testing.assert_array_equal(actual, [-3, -3, -2, -2, 0, 0, 2, 2, 3, 3])
        np.testing.assert_array_equal(dequantize(actual, fmt), actual / 2)
        self.assertEqual(saturated, 2)
        self.assertEqual(FixedFormat(3, 1, symmetric=False).qmin, -4)

    def test_integer_right_shift_ties_and_requantization(self):
        numerators = [-7, -5, -3, -1, 1, 3, 5, 7]
        expected = [-4, -2, -2, 0, 0, 2, 2, 4]
        self.assertEqual([round_shift_even(value, 1) for value in numerators], expected)
        self.assertEqual(round_shift_even(2**63 + 3, 1), 2**62 + 2)
        np.testing.assert_array_equal(
            requantize(np.array(numerators), 3, FixedFormat(8, 2))[0], expected
        )
        actual, saturated = requantize(np.array([-3, 0, 2]), 1, FixedFormat(3, 3))
        np.testing.assert_array_equal(actual, [-3, 0, 3])
        self.assertEqual(saturated, 2)

    def test_sign_extension_and_effective_width(self):
        np.testing.assert_array_equal(sign_extend([0, 7, 8, 15], 4), [0, 7, -8, -1])
        self.assertEqual(effective_signed_bits(np.array([0, -1])), 1)
        self.assertEqual(effective_signed_bits(np.array([-8, 7])), 4)
        self.assertEqual(effective_signed_bits(np.array([-8, 8])), 5)

    def test_percentile_is_optional_and_reports_saturation(self):
        values = np.array([0.25] * 99 + [8.0])
        default = choose_format(values, 4)
        clipped = choose_format(values, 4, percentile=95)
        self.assertGreater(clipped.frac_bits, default.frac_bits)
        self.assertEqual(quantize(values, default)[1], 0)
        self.assertEqual(quantize(values, clipped)[1], 1)

    def test_unsigned_pixels_are_encoded_with_exact_distinct_normalizations(self):
        pixels = np.array([[0, 1, 127, 128, 254, 255]], dtype=np.uint8)
        fmt = FixedFormat(8, 8, signed=False)
        q255, saturation255 = quantize_pixels(pixels, fmt, mode="divide_255")
        q256, saturation256 = quantize_pixels(pixels, fmt, mode="divide_256")
        np.testing.assert_array_equal(q255, [[0, 1, 127, 129, 255, 255]])
        np.testing.assert_array_equal(q256, pixels)
        self.assertEqual((saturation255, saturation256), (1, 0))


class IntegerInferenceTests(unittest.TestCase):
    def test_alignment_relu_and_two_layer_hand_calculation(self):
        input_format = FixedFormat(8, 2)
        hidden = prepare_layer(
            [[0.5, -1.0], [0.5, 0.0]], [0.25, -1.0],
            input_format, FixedFormat(8, 3), FixedFormat(8, 2),
        )
        output = prepare_layer(
            [[1.5, -0.5], [-1.0, 0.5]], [0.5, -0.125],
            hidden.output_format, FixedFormat(8, 2), FixedFormat(8, 3),
            activation="linear", bias_bits=32,
        )
        self.assertEqual(hidden.bias_format.frac_bits, 5)
        np.testing.assert_array_equal(hidden.bias, [8, -32])
        self.assertEqual(output.bias_format.frac_bits, 4)
        self.assertEqual(output.bias_format.bits, 32)
        np.testing.assert_array_equal(output.bias, [8, -2])

        result = infer_integer(np.array([[4, -2], [0, 4]]), input_format, [hidden, output])
        self.assertTrue(result.valid)
        np.testing.assert_array_equal(result.preactivations[0], [[40, -16], [-24, -32]])
        np.testing.assert_array_equal(result.outputs[0], [[5, 0], [0, 0]])
        np.testing.assert_array_equal(result.logits, [[19, -11], [4, -1]])
        self.assertTrue(np.issubdtype(result.logits.dtype, np.signedinteger))

    def test_partial_overflow_even_when_the_final_sum_fits(self):
        fmt = FixedFormat(3, 0)
        layer = prepare_layer([[3, 3, -3]], [0], fmt, fmt, FixedFormat(8, 0),
                              accumulator_bits=5, activation="linear")
        result = infer_integer(np.array([[3, 3, 3]]), fmt, [layer])
        self.assertFalse(result.valid)
        self.assertEqual(result.diagnostics[0].accumulation_overflow, 1)
        self.assertEqual(result.diagnostics[0].partial_max, 18)
        self.assertEqual(result.diagnostics[0].accumulator_max, 9)
        np.testing.assert_array_equal(result.logits, [[9]])

    def test_multiplier_bias_overflow_and_output_saturation_are_distinct(self):
        fmt = FixedFormat(4, 0)
        layer = prepare_layer([[7]], [7], fmt, fmt, FixedFormat(4, 0),
                              accumulator_bits=7, product_bits=6, activation="linear")
        result = infer_integer(np.array([[7]]), fmt, [layer])
        diagnostic = result.diagnostics[0]
        self.assertFalse(result.valid)
        self.assertEqual(diagnostic.multiplication_overflow, 1)
        self.assertEqual(diagnostic.accumulation_overflow, 0)
        self.assertEqual(diagnostic.bias_add_overflow, 0)
        self.assertEqual(diagnostic.output_saturated, 1)
        np.testing.assert_array_equal(result.logits, [[7]])

        layer = prepare_layer([[7]], [15], fmt, fmt, FixedFormat(8, 0),
                              accumulator_bits=7, activation="linear")
        result = infer_integer(np.array([[7]]), fmt, [layer])
        diagnostic = result.diagnostics[0]
        self.assertEqual(diagnostic.multiplication_overflow, 0)
        self.assertEqual(diagnostic.accumulation_overflow, 0)
        self.assertEqual(diagnostic.bias_add_overflow, 1)
        self.assertEqual(diagnostic.output_saturated, 0)
        np.testing.assert_array_equal(result.logits, [[64]])

    def test_large_partial_sums_use_arbitrary_precision(self):
        fmt = FixedFormat(32, 0)
        maximum = (1 << 31) - 1
        layer = prepare_layer(
            [[maximum, maximum, maximum, -maximum, -maximum, -maximum]],
            [0], fmt, fmt, FixedFormat(8, 0), accumulator_bits=64, activation="linear",
        )
        result = infer_integer(np.full((1, 6), maximum, dtype=np.int64), fmt, [layer])
        self.assertFalse(result.valid)
        self.assertEqual(result.diagnostics[0].partial_max, 3 * maximum**2)
        np.testing.assert_array_equal(result.logits, [[0]])

    def test_fast_and_observed_partial_paths_agree(self):
        fmt = FixedFormat(8, 1)
        layer = prepare_layer([[1, -0.5, 1], [0, 1, 0]], [0.5, -1],
                              fmt, fmt, fmt, n_mult=2, activation="linear")
        values = np.array([[2, 4, 6], [-2, 6, 2]])
        fast = infer_integer(values, fmt, [layer])
        checked = infer_integer(values, fmt, [layer], observe_partials=True)
        self.assertTrue(fast.valid)
        self.assertTrue(checked.valid)
        np.testing.assert_array_equal(fast.logits, checked.logits)
        np.testing.assert_array_equal(fast.preactivations[0], checked.preactivations[0])


class HexMemoryTests(unittest.TestCase):
    def test_non_nibble_width_words_are_row_major_and_sign_extended(self):
        words = np.array([[15, -1, -16], [2, 0, -2]], dtype=np.int64)
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "weights.mem"
            write_hex_words(path, words, 5)
            self.assertEqual(path.read_text().splitlines(), ["0f", "1f", "10", "02", "00", "1e"])
            np.testing.assert_array_equal(read_hex_words(path, 5, shape=(2, 3)), words)
            with self.assertRaises(ValueError):
                read_hex_words(path, 5, shape=(3, 3))

    def test_invalid_hex_and_out_of_range_words_fail(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "words.mem"
            for source in ("20\n", "g0\n"):
                path.write_text(source)
                with self.subTest(source=source), self.assertRaises(ValueError):
                    read_hex_words(path, 5)
            with self.assertRaises(OverflowError):
                write_hex_words(path, [16], 5)
            with self.assertRaises(OverflowError):
                write_hex_words(path, [-1], 5, signed=False)


class LegacyConventionTests(unittest.TestCase):
    def test_q10_22_and_q4_28_align_negative_biases_differently(self):
        weights, biases = [np.array([[0.0]], dtype=np.float32)], [np.array([-1.0], dtype=np.float32)]
        pixels = np.array([[0]], dtype=np.uint8)
        q10 = infer_legacy(pixels, prepare_legacy(weights, biases, "E1"))
        q4 = infer_legacy(pixels, prepare_legacy(weights, biases, "E2"))
        np.testing.assert_array_equal(q10.logits, [[1_047_552]])
        np.testing.assert_array_equal(q4.logits, [[-4_194_304]])

    def test_legacy_inputs_follow_float32_preprocessing(self):
        pixels = np.array([[0, 49, 128, 133, 255]], dtype=np.uint8)
        codes = legacy_input_codes(pixels)
        expected = np.rint(pixels.astype(np.float32) / np.float32(255) * np.float32(2**22))
        np.testing.assert_array_equal(codes, expected)
        self.assertEqual(codes.dtype, np.int32)
        self.assertEqual(codes[0, 3], 2_187_618)
        self.assertEqual(quantize_pixels(pixels, FixedFormat(32, 22))[0][0, 3], 2_187_617)


if __name__ == "__main__":
    unittest.main()
