"""Evaluate E1 and E2 with the repository's two 32-bit RTL conventions."""

from dataclasses import dataclass

import numpy as np

from mlp_fixed_point import (
    EXPORT_WEIGHT_FORMAT,
    FRACTION_BITS,
    LEGACY_BIAS_SHIFT,
    LEGACY_WEIGHT_FORMAT,
    MAX_WORD,
    MIN_WORD,
    SCALE,
    WEIGHT_FRACTION_BITS,
    _fixed_words,
    rtl_logits,
)


# The committed test memories used torchvision ToTensor (Float32 pixel / 255)
# before converting to Q10.22. Use the same 256-entry mapping on validation and
# test, including the values that differ from rounding the exact quotient.
PIXEL_CODES = np.rint(
    np.arange(256, dtype=np.float32) / np.float32(255) * np.float32(SCALE)
).astype(np.int32)
PIXEL_CODES.flags.writeable = False
MAX_ACCUMULATOR = (1 << 63) - 1


@dataclass(frozen=True)
class LegacyParameters:
    configuration_id: str
    weight_format: str
    weight_frac_bits: int
    layers: tuple[tuple[np.ndarray, np.ndarray], ...]
    weight_saturated: tuple[int, ...]
    bias_saturated: tuple[int, ...]
    input_frac_bits: int = FRACTION_BITS


@dataclass(frozen=True)
class LegacyDiagnostics:
    multiplication_overflow: int
    accumulation_overflow: int
    bias_add_overflow: int
    output_wrap: int
    output_saturated: int
    activation_saturated: int
    accumulator_min: int
    accumulator_max: int
    partial_min: int | None
    partial_max: int | None
    conservative_accumulator_bits: int
    output_elements: int
    product_bits: int
    product_operations: int


@dataclass(frozen=True)
class LegacyResult:
    logits: np.ndarray
    outputs: tuple[np.ndarray, ...]
    preactivations: tuple[np.ndarray, ...]
    diagnostics: tuple[LegacyDiagnostics, ...]
    input_codes: np.ndarray
    input_saturated: int = 0


def legacy_input_codes(pixels):
    """Convert original byte-valued MNIST pixels with the legacy lookup table."""
    pixels = np.asarray(pixels)
    if (pixels.dtype.kind not in 'iu' or pixels.ndim not in (1, 2)
            or not pixels.size or np.any(pixels < 0) or np.any(pixels > 255)):
        raise ValueError('expected a nonempty vector or matrix of integer pixels in [0, 255]')
    return PIXEL_CODES[pixels]


def _legacy_words(values, weight_format):
    values = np.asarray(values)
    if values.dtype.kind not in 'fiu' or not np.isfinite(values).all():
        raise ValueError('weights and biases must be real and finite')
    values = values.astype(np.float64, copy=False)
    scale = 1 << WEIGHT_FRACTION_BITS[weight_format]
    low, high = MIN_WORD / scale, MAX_WORD / scale
    clipped = int(np.count_nonzero((values < low) | (values > high)))
    if weight_format == EXPORT_WEIGHT_FORMAT:
        return _fixed_words(values), clipped
    # The Q10.22 exporter in c634f3d used the same conversion at scale 2**22.
    words = np.rint(np.clip(values, low, high) * scale).astype(np.int32).view(np.uint32)
    return words, clipped


def prepare_legacy(weights, biases, experiment_id):
    """Generate both legacy references from the same Float32 parameters as PTQ."""
    weight_formats = {'E1': LEGACY_WEIGHT_FORMAT, 'E2': EXPORT_WEIGHT_FORMAT}
    if experiment_id not in weight_formats:
        raise ValueError('legacy configuration must be E1 or E2')
    weight_format = weight_formats[experiment_id]
    layers, weight_saturated, bias_saturated = [], [], []
    previous_outputs = None
    for weight, bias in zip(weights, biases, strict=True):
        weight, bias = np.asarray(weight), np.asarray(bias)
        if weight.ndim != 2 or not weight.size or bias.shape != (weight.shape[0],):
            raise ValueError('expected (outputs, inputs) weights and one bias per output')
        if previous_outputs is not None and previous_outputs != weight.shape[1]:
            raise ValueError('adjacent layers must have matching widths')
        w_codes, w_clipped = _legacy_words(weight, weight_format)
        b_codes, b_clipped = _legacy_words(bias, weight_format)
        layers.append((w_codes.view(np.int32), b_codes))
        weight_saturated.append(w_clipped)
        bias_saturated.append(b_clipped)
        previous_outputs = weight.shape[0]
    if not layers:
        raise ValueError('at least one layer is required')
    return LegacyParameters(
        experiment_id, weight_format, WEIGHT_FRACTION_BITS[weight_format],
        tuple(layers), tuple(weight_saturated), tuple(bias_saturated),
    )


def _wrapped_add(left, right):
    """Return the modulo-2**64 result and count signed overflows of this add."""
    result = left + right
    overflowed = ((left ^ result) & (right ^ result)) < 0
    return result, int(np.count_nonzero(overflowed))


def _audit_layer(values, weights, bias, weight_format, activation):
    values = values.astype(np.int64, copy=False)
    weights = weights.astype(np.int64, copy=False)
    if weight_format == LEGACY_WEIGHT_FORMAT:
        aligned_bias = bias.astype(np.int64) << LEGACY_BIAS_SHIFT
    else:
        aligned_bias = bias.view(np.int32).astype(np.int64) << FRACTION_BITS

    # The two operands are sign-extended 32-bit words. Their product always
    # fits int64. Using Python integers for the bounds avoids overflow here.
    input_max = int(np.abs(values).max())
    abs_weights = np.abs(weights)
    if weights.shape[1] <= MAX_ACCUMULATOR // (1 << 31):
        max_row_l1 = int(abs_weights.sum(axis=1, dtype=np.int64).max())
    else:
        max_row_l1 = max(sum(map(int, row)) for row in abs_weights)
    partial_bound = input_max * max_row_l1
    bias_bound = int(np.abs(aligned_bias).max())
    full_bound = partial_bound + bias_bound
    accumulation_overflow = 0
    partial_min = partial_max = None
    if partial_bound <= MAX_ACCUMULATOR:
        sums = values @ weights.T
    else:
        # This matches the ascending input order of every neuron in dense.sv.
        # Count overflows of individual adds, even when the final sum fits.
        sums = np.zeros((values.shape[0], weights.shape[0]), dtype=np.int64)
        for input_index in range(weights.shape[1]):
            terms = values[:, input_index, None] * weights[None, :, input_index]
            sums, count = _wrapped_add(sums, terms)
            accumulation_overflow += count
            low, high = int(sums.min()), int(sums.max())
            partial_min = low if partial_min is None else min(partial_min, low)
            partial_max = high if partial_max is None else max(partial_max, high)
    if full_bound <= MAX_ACCUMULATOR:
        accumulated, bias_add_overflow = sums + aligned_bias, 0
    else:
        accumulated, bias_add_overflow = _wrapped_add(sums, aligned_bias)
    active = np.maximum(accumulated, 0) if activation else accumulated
    shifted = active >> WEIGHT_FRACTION_BITS[weight_format]
    output_wrap = int(np.count_nonzero((shifted < MIN_WORD) | (shifted > MAX_WORD)))
    diagnostics = LegacyDiagnostics(
        multiplication_overflow=0,
        accumulation_overflow=accumulation_overflow,
        bias_add_overflow=bias_add_overflow,
        output_wrap=output_wrap,
        output_saturated=0,
        activation_saturated=0,
        accumulator_min=int(accumulated.min()),
        accumulator_max=int(accumulated.max()),
        partial_min=partial_min,
        partial_max=partial_max,
        conservative_accumulator_bits=max(
            64 + (weights.shape[1] - 1).bit_length(), full_bound.bit_length() + 1
        ),
        output_elements=shifted.size,
        product_bits=64,
        product_operations=shifted.size * weights.shape[1],
    )
    return accumulated, shifted.astype(np.int32), diagnostics


def infer_legacy(pixels, prepared):
    """Score raw MNIST pixels with the unchanged legacy oracle and audit its layers.

    Preactivations and observed accumulator extrema are signed 64-bit words
    after any intentional wrap, at fraction scale 22 + weight_frac_bits.
    Partial extrema are traced when the conservative bound cannot prove safety.
    """
    codes = legacy_input_codes(pixels)
    vector = codes.ndim == 1
    values = np.atleast_2d(codes)
    logits = rtl_logits(codes, prepared.layers, weight_format=prepared.weight_format)
    outputs, preactivations, diagnostics = [], [], []
    for index, (weight, bias) in enumerate(prepared.layers):
        active = index < len(prepared.layers) - 1
        accumulated, values, audit = _audit_layer(values, weight, bias, prepared.weight_format, active)
        preactivations.append(accumulated[0] if vector else accumulated)
        outputs.append(values[0] if vector else values)
        diagnostics.append(audit)
    if not np.array_equal(outputs[-1], logits):
        raise RuntimeError('the legacy layer audit disagrees with the RTL reference')
    return LegacyResult(logits, tuple(outputs), tuple(preactivations), tuple(diagnostics), codes)
