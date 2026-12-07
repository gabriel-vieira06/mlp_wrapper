"""Integer MLP inference with explicit layer formats and overflow accounting."""

from dataclasses import dataclass
from operator import index

import numpy as np

from mlp_quantization import (
    FixedFormat, effective_signed_bits, quantize, requantize, round_shift_even, signed_limits,
)


INT64_MIN, INT64_MAX = signed_limits(64)


def _checked_codes(values, fmt, name):
    codes = np.asarray(values)
    if not codes.size or codes.dtype.kind not in "iu":
        raise ValueError(f"{name} must contain integer codes")
    if int(codes.min()) < fmt.qmin or int(codes.max()) > fmt.qmax:
        raise ValueError(f"{name} contains codes outside its declared format")
    return codes.astype(np.int64, copy=False)


@dataclass(frozen=True)
class QuantizedLayer:
    weights: np.ndarray
    bias: np.ndarray
    weight_format: FixedFormat
    bias_format: FixedFormat
    output_format: FixedFormat
    accumulator_bits: int = 48
    activation: str = "relu"
    n_mult: int = 1
    product_bits: int | None = None
    weight_saturated: int = 0
    bias_saturated: int = 0
    bias_required_bits: int | None = None

    def __post_init__(self):
        weights = _checked_codes(self.weights, self.weight_format, "weights")
        bias = _checked_codes(self.bias, self.bias_format, "bias")
        accumulator_bits = index(self.accumulator_bits)
        n_mult = index(self.n_mult)
        product_bits = None if self.product_bits is None else index(self.product_bits)
        if weights.ndim != 2 or bias.shape != (weights.shape[0],):
            raise ValueError("a layer requires (outputs, inputs) weights and an (outputs,) bias")
        if not self.weight_format.signed or not self.bias_format.signed:
            raise ValueError("weights and biases must use signed formats")
        if self.bias_format.bits > 48:
            raise ValueError("bias storage must use at most 48 bits")
        if accumulator_bits < 2 or n_mult < 1:
            raise ValueError("accumulator_bits must be >= 2 and n_mult must be positive")
        if product_bits is not None and product_bits < 1:
            raise ValueError("product_bits must be positive")
        if self.activation not in {"relu", "linear"}:
            raise ValueError("layer activation must be relu or linear")
        if self.activation == "linear" and not self.output_format.signed:
            raise ValueError("linear outputs must use a signed format")
        object.__setattr__(self, "weights", weights)
        object.__setattr__(self, "bias", bias)
        object.__setattr__(self, "accumulator_bits", accumulator_bits)
        object.__setattr__(self, "n_mult", n_mult)
        object.__setattr__(self, "product_bits", product_bits)


def _rounded_signed_width(value, frac_bits):
    numerator, denominator = float(value).as_integer_ratio()
    if not numerator:
        return 1
    shift = frac_bits - (denominator.bit_length() - 1)
    if shift < 0:
        rounded = round_shift_even(numerator, -shift)
        return effective_signed_bits(np.array([rounded], dtype=object))

    magnitude = abs(numerator)
    magnitude_bits = magnitude.bit_length() + shift
    if numerator < 0 and (magnitude & (magnitude - 1)) == 0:
        magnitude_bits -= 1
    return magnitude_bits + 1


def prepare_layer(weights, bias, input_format, weight_format, output_format, *,
                  bias_bits=None, accumulator_bits=48, activation="relu", n_mult=1,
                  product_bits=None):
    """Quantize weights and align the bias directly to the product scale.

    An explicit bias width can model a restricted implementation. Bias clipping
    is counted and makes the layer ineligible. Automatic widths use up to 48
    bits and report the width required before clipping.
    """
    quantized_weights, weight_saturated = quantize(weights, weight_format)
    bias = np.asarray(bias)
    if not np.isrealobj(bias) or not bias.size or not np.isfinite(bias).all():
        raise ValueError("bias must contain finite real values")
    frac_bits = input_format.frac_bits + weight_format.frac_bits
    required = max(_rounded_signed_width(bias.min(), frac_bits),
                   _rounded_signed_width(bias.max(), frac_bits))
    stored_bits = min(required, 48) if bias_bits is None else index(bias_bits)
    if not 1 <= stored_bits <= 48:
        raise ValueError("bias storage width must be between 1 and 48 bits")
    bias_format = FixedFormat(stored_bits, frac_bits, signed=True, symmetric=False)
    quantized_bias, bias_saturated = quantize(bias, bias_format)
    return QuantizedLayer(
        weights=quantized_weights,
        bias=quantized_bias,
        weight_format=weight_format,
        bias_format=bias_format,
        output_format=output_format,
        accumulator_bits=accumulator_bits,
        activation=activation,
        n_mult=n_mult,
        product_bits=product_bits,
        weight_saturated=weight_saturated,
        bias_saturated=bias_saturated,
        bias_required_bits=required,
    )


def conservative_accumulator_bits(input_format, layer):
    """Bound required signed width from operand widths and aligned bias limits."""
    weight = layer.weight_format
    fan_in = layer.weights.shape[1]
    conventional = input_format.bits + weight.bits + (fan_in - 1).bit_length()
    products = [x * w for x in (input_format.qmin, input_format.qmax)
                for w in (weight.qmin, weight.qmax)]
    limits = np.array([
        fan_in * min(products) + layer.bias_format.qmin,
        fan_in * max(products) + layer.bias_format.qmax,
    ], dtype=object)
    return max(conventional, effective_signed_bits(limits))


@dataclass(frozen=True)
class LayerDiagnostics:
    multiplication_overflow: int
    accumulation_overflow: int
    bias_add_overflow: int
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
    bias_saturated: int
    partial_abs_bound: int

    @property
    def valid(self):
        return not (self.multiplication_overflow or self.accumulation_overflow
                    or self.bias_add_overflow or self.bias_saturated)


@dataclass(frozen=True)
class IntegerResult:
    logits: np.ndarray
    outputs: tuple[np.ndarray, ...]
    preactivations: tuple[np.ndarray, ...]
    diagnostics: tuple[LayerDiagnostics, ...]

    @property
    def valid(self):
        return all(layer.valid for layer in self.diagnostics)


def _max_abs(values):
    return max(abs(int(values.min())), abs(int(values.max())))


def _overflows(values, limits):
    lower, upper = limits
    if values.dtype == np.int64 and lower <= INT64_MIN and upper >= INT64_MAX:
        return 0
    return int(np.count_nonzero((values < lower) | (values > upper)))


def _accumulate(inputs, layer, product_limits, acc_limits, observe_partials):
    weights = layer.weights
    fan_in = weights.shape[1]
    input_abs, weight_abs = _max_abs(inputs), _max_abs(weights)
    row_abs_bound = weight_abs * fan_in
    if row_abs_bound <= INT64_MAX:
        row_abs_bound = int(np.abs(weights).sum(axis=1).max())
    partial_abs_bound = input_abs * row_abs_bound
    product_abs_bound = input_abs * weight_abs
    host_safe = partial_abs_bound <= INT64_MAX
    product_safe = product_abs_bound <= product_limits[1]
    partial_safe = partial_abs_bound <= acc_limits[1]

    if host_safe and product_safe and partial_safe and not observe_partials:
        return inputs @ weights.T, 0, 0, None, None, partial_abs_bound

    if not host_safe:
        inputs = inputs.astype(object)
        weights = weights.astype(object)
    total = np.zeros((inputs.shape[0], weights.shape[0]), dtype=inputs.dtype)
    multiplication_overflow = accumulation_overflow = 0
    partial_min = partial_max = 0

    # dense.sv visits consecutive products within each N_MULT group. When a
    # group holds several outputs, each output still follows this input order.
    for start in range(0, fan_in, layer.n_mult):
        for feature in range(start, min(start + layer.n_mult, fan_in)):
            products = inputs[:, feature, None] * weights[:, feature]
            if not product_safe:
                multiplication_overflow += _overflows(products, product_limits)
            total += products
            if not partial_safe:
                accumulation_overflow += _overflows(total, acc_limits)
            partial_min = min(partial_min, int(total.min()))
            partial_max = max(partial_max, int(total.max()))

    return (total, multiplication_overflow, accumulation_overflow,
            partial_min, partial_max, partial_abs_bound)


def infer_integer(inputs, input_format, layers, *, observe_partials=False):
    """Evaluate the fixed-point datapath and preserve integer intermediates.

    A bounded matmul is used only after proving product and partial sums fit.
    Ordered exact arithmetic counts each out-of-range operation otherwise.
    Values continue with mathematical precision after an overflow for diagnosis
    and make the configuration invalid. Bias addition is audited separately.
    Set observe_partials to measure every partial even when the bound suffices.
    """
    layers = tuple(layers)
    if not layers:
        raise ValueError("integer inference requires at least one layer")
    if layers[-1].activation != "linear":
        raise ValueError("the last layer must be linear")
    inputs = _checked_codes(inputs, input_format, "inputs")
    if inputs.ndim not in (1, 2):
        raise ValueError("inputs must have shape (features,) or (samples, features)")
    single_sample = inputs.ndim == 1
    values = np.atleast_2d(inputs)
    outputs, preactivations, diagnostics = [], [], []
    for layer in layers:
        if values.shape[1] != layer.weights.shape[1]:
            raise ValueError("adjacent layer sizes are incompatible")
        product_frac = input_format.frac_bits + layer.weight_format.frac_bits
        if layer.bias_format.frac_bits != product_frac:
            raise ValueError("bias must be aligned to the input and weight product scale")
        acc_limits = signed_limits(layer.accumulator_bits)
        product_bits = layer.product_bits or input_format.bits + layer.weight_format.bits
        product_limits = signed_limits(product_bits)
        total, product_ovf, partial_ovf, partial_min, partial_max, bound = _accumulate(
            values, layer, product_limits, acc_limits, observe_partials,
        )

        add_min = int(total.min()) + int(layer.bias.min())
        add_max = int(total.max()) + int(layer.bias.max())
        if total.dtype == np.int64 and (add_min < INT64_MIN or add_max > INT64_MAX):
            total = total.astype(object)
        accumulated = total + layer.bias
        bias_ovf = _overflows(accumulated, acc_limits)
        activated = np.maximum(accumulated, 0) if layer.activation == "relu" else accumulated
        values, saturated = requantize(activated, product_frac, layer.output_format)
        outputs.append(values[0] if single_sample else values)
        preactivations.append(accumulated[0] if single_sample else accumulated)
        diagnostics.append(LayerDiagnostics(
            multiplication_overflow=product_ovf,
            accumulation_overflow=partial_ovf,
            bias_add_overflow=bias_ovf,
            output_saturated=saturated,
            activation_saturated=saturated if layer.activation == "relu" else 0,
            accumulator_min=int(accumulated.min()),
            accumulator_max=int(accumulated.max()),
            partial_min=partial_min,
            partial_max=partial_max,
            conservative_accumulator_bits=conservative_accumulator_bits(input_format, layer),
            output_elements=values.size,
            product_bits=product_bits,
            product_operations=values.size * layer.weights.shape[1],
            bias_saturated=layer.bias_saturated,
            partial_abs_bound=bound,
        ))
        input_format = layer.output_format
    return IntegerResult(outputs[-1], tuple(outputs), tuple(preactivations), tuple(diagnostics))
