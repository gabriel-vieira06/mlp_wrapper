"""Analytical storage and arithmetic estimates for the Zynq XC7Z020."""

from operator import index

import numpy as np

from mlp_quantization import effective_signed_bits

BRAM36_COUNT = 140
BRAM36_CAPACITY_BITS = 36_864
DSP48E1_COUNT = 220
DSP48E1_OPERAND_BITS = (25, 18)
DSP48E1_ACCUMULATOR_BITS = 48

# RAMB36E1 aspect ratios with a single active read port. The last mode is SDP.
BRAM36_MODES = ((1, 32_768), (2, 16_384), (4, 8_192), (9, 4_096),
                (18, 2_048), (36, 1_024), (72, 512))


def _ceil_div(numerator, denominator):
    return (numerator + denominator - 1) // denominator


def _positive_integer(value, name):
    value = index(value)
    if value <= 0:
        raise ValueError(f"{name} must be positive")
    return value


def _bram36_geometry(word_bits, depth, *, dual_read=False):
    modes = BRAM36_MODES[:-1] if dual_read else BRAM36_MODES
    return min(
        _ceil_div(word_bits, physical_width) * _ceil_div(depth, physical_depth)
        for physical_width, physical_depth in modes
    )


def _range(bits, signed, symmetric=False):
    if not signed:
        return 0, (1 << bits) - 1
    maximum = (1 << (bits - 1)) - 1
    return (-maximum if symmetric else -maximum - 1), maximum


def _signed_bits_for_range(minimum, maximum):
    return effective_signed_bits(np.array([minimum, maximum], dtype=object))


def _rom_layout(n_inputs, n_outputs, lanes, weight_bits, bias_bits):
    # A word contains one group of weights fetched together. Pad the end of
    # each neuron, or the last group of neurons, to keep aligned ROM addresses.
    if lanes < 2 * n_inputs:
        weight_words_per_read = min(lanes, n_inputs)
        bias_words_per_read = 1
        weight_depth = n_outputs * _ceil_div(n_inputs, weight_words_per_read)
        bias_depth = n_outputs
    else:
        bias_words_per_read = min(lanes // n_inputs, n_outputs)
        weight_words_per_read = bias_words_per_read * n_inputs
        weight_depth = bias_depth = _ceil_div(n_outputs, bias_words_per_read)

    weight_geometry = _bram36_geometry(weight_words_per_read * weight_bits, weight_depth)
    bias_geometry = _bram36_geometry(bias_words_per_read * bias_bits, bias_depth)

    # Alternative layout: complete narrow copies with up to two independent
    # read ports each. This avoids wide-word padding at the cost of replication.
    replicated_weights = _ceil_div(weight_words_per_read, 2) * _bram36_geometry(
        weight_bits, n_inputs * n_outputs, dual_read=weight_words_per_read > 1
    )
    replicated_bias = _ceil_div(bias_words_per_read, 2) * _bram36_geometry(
        bias_bits, n_outputs, dual_read=bias_words_per_read > 1
    )
    return {
        "weight_read_values": weight_words_per_read,
        "bias_read_values": bias_words_per_read,
        "weight_packed_depth": weight_depth,
        "bias_packed_depth": bias_depth,
        "weight_packed_word_bits": weight_words_per_read * weight_bits,
        "bias_packed_word_bits": bias_words_per_read * bias_bits,
        "weight_dual_port_copies": _ceil_div(weight_words_per_read, 2),
        "bias_dual_port_copies": _ceil_div(bias_words_per_read, 2),
        "bram36_weight_geometry": weight_geometry,
        "bram36_bias_geometry": bias_geometry,
        "bram36_parameter_replication_geometry": replicated_weights + replicated_bias,
    }


def _integer_cost(layer, n_inputs, n_outputs, input_bits, weight_bits, bias_bits, accumulator_bits):
    input_signed = layer.get("input_signed", True)
    weight_signed = layer.get("weight_signed", True)
    # The ports of the signed DSP multiplier need a leading zero for an
    # unsigned operand.
    input_dsp_bits = input_bits + int(not input_signed)
    weight_dsp_bits = weight_bits + int(not weight_signed)
    operands = sorted((input_dsp_bits, weight_dsp_bits), reverse=True)
    dsp_fit = all(used <= limit for used, limit in zip(operands, DSP48E1_OPERAND_BITS))
    dsp_fit &= accumulator_bits <= DSP48E1_ACCUMULATOR_BITS

    input_range = _range(input_bits, input_signed, layer.get("input_symmetric", False))
    weight_range = _range(weight_bits, weight_signed, layer.get("weight_symmetric", False))
    products = [x * w for x in input_range for w in weight_range]
    product_min, product_max = min(products), max(products)
    sum_min, sum_max = product_min * n_inputs, product_max * n_inputs
    bias_min, bias_max = _range(bias_bits, True)
    bias_min, bias_max = map(index, layer.get("bias_range", (bias_min, bias_max)))
    range_min = min(sum_min, sum_min + bias_min)
    range_max = max(sum_max, sum_max + bias_max)
    width_formula = input_bits + weight_bits + (n_inputs - 1).bit_length()
    full_range_width = max(width_formula, _signed_bits_for_range(range_min, range_max))

    # For PTQ, fixed weights give tighter bounds over every allowed input,
    # including intermediate sums and bias addition. A generic legacy row
    # can report only the type-based calculation.
    actual_range = layer.get("accumulator_range")
    actual_range_width = None
    if actual_range is not None:
        actual_range_width = _signed_bits_for_range(*actual_range)

    product_bits = layer.get("product_bits")
    return {
        "input_dsp_bits": input_dsp_bits,
        "weight_dsp_bits": weight_dsp_bits,
        "product_bits": input_bits + weight_bits if product_bits is None else product_bits,
        "max_operand_bits": max(operands),
        "dsp48e1_compatible": dsp_fit,
        "accumulator_formula_bits": width_formula,
        "required_accumulator_bits": full_range_width,
        "required_accumulator_range_bits": actual_range_width,
        "accumulator_range_min": None if actual_range is None else actual_range[0],
        "accumulator_range_max": None if actual_range is None else actual_range[1],
        "accumulator_range_fits": (
            None if actual_range_width is None else actual_range_width <= accumulator_bits
        ),
        "mac_cost_proxy": n_outputs * (
            n_inputs * (input_dsp_bits * weight_dsp_bits + accumulator_bits) + accumulator_bits
        ),
    }


def estimate_hardware(dimensions, layers, *, n_mult=1, arithmetic="integer"):
    """Return modeled storage, BRAM36 geometry and arithmetic for one configuration.

    Each layer provides its input, weight, bias, output and accumulator widths.
    Optional fields describe signedness, product width, per-layer N_MULT and
    analytically bounded bias and accumulator ranges.
    """
    dimensions = tuple(_positive_integer(size, "layer dimension") for size in dimensions)
    layers = tuple(layers)
    n_mult = _positive_integer(n_mult, "n_mult")
    if len(dimensions) < 2 or len(layers) != len(dimensions) - 1:
        raise ValueError("layer widths and network dimensions do not match")
    if arithmetic not in {"integer", "float"}:
        raise ValueError("arithmetic must be 'integer' or 'float'")

    estimates = []
    previous_output_bits = None
    for layer_number, (n_inputs, n_outputs, layer) in enumerate(
        zip(dimensions, dimensions[1:], layers), start=1
    ):
        input_bits, weight_bits, bias_bits, output_bits, accumulator_bits = (
            _positive_integer(layer[key], key)
            for key in ("input_bits", "weight_bits", "bias_bits", "output_bits", "accumulator_bits")
        )
        if previous_output_bits is not None and input_bits != previous_output_bits:
            raise ValueError(f"input width for layer {layer_number} does not match its predecessor")
        previous_output_bits = output_bits
        lanes = _positive_integer(layer.get("n_mult", n_mult), "n_mult")
        costs = _integer_cost(
            layer, n_inputs, n_outputs, input_bits, weight_bits, bias_bits, accumulator_bits
        ) if arithmetic == "integer" else {}
        estimates.append({
            "layer": layer_number,
            "n_inputs": n_inputs,
            "n_outputs": n_outputs,
            "n_mult": lanes,
            "input_bits": input_bits,
            "weight_bits": weight_bits,
            "bias_bits": bias_bits,
            "output_bits": output_bits,
            "accumulator_bits": accumulator_bits,
            "weight_bits_total": n_inputs * n_outputs * weight_bits,
            "bias_bits_total": n_outputs * bias_bits,
            "output_bits_total": n_outputs * output_bits,
            # The shared RTL instantiates a bank of this size in each layer.
            "dsp_lanes": lanes if arithmetic == "integer" else None,
            **_rom_layout(n_inputs, n_outputs, lanes, weight_bits, bias_bits),
            **costs,
        })

    weights = sum(layer["weight_bits_total"] for layer in estimates)
    biases = sum(layer["bias_bits_total"] for layer in estimates)
    input_bits_total = dimensions[0] * estimates[0]["input_bits"]
    hidden = sum(layer["output_bits_total"] for layer in estimates[:-1])
    logits = estimates[-1]["output_bits_total"]
    geometry_w = sum(layer["bram36_weight_geometry"] for layer in estimates)
    geometry_b = sum(layer["bram36_bias_geometry"] for layer in estimates)
    geometry_input = (
        _bram36_geometry(estimates[0]["input_bits"], dimensions[0])
        if estimates[0]["n_mult"] == 1 else 0
    )
    geometry_total = geometry_w + geometry_b + geometry_input
    is_integer = arithmetic == "integer"
    dsp_fit = is_integer and all(layer["dsp48e1_compatible"] for layer in estimates)
    dsp_lanes = sum(layer["dsp_lanes"] for layer in estimates) if is_integer else None
    checked_ranges = [layer.get("required_accumulator_range_bits") for layer in estimates]
    has_all_ranges = is_integer and all(value is not None for value in checked_ranges)
    return {
        "arithmetic": arithmetic,
        "weight_bits_total": weights,
        "bias_bits_total": biases,
        "input_bits_total": input_bits_total,
        "activation_bits_total": hidden,
        "logit_bits_total": logits,
        "storage_bits_total": weights + biases + input_bits_total + hidden + logits,
        "bram36_weight_lower_bound": _ceil_div(weights, BRAM36_CAPACITY_BITS),
        "bram36_bias_lower_bound": _ceil_div(biases, BRAM36_CAPACITY_BITS),
        "bram36_parameter_lower_bound": _ceil_div(weights + biases, BRAM36_CAPACITY_BITS),
        "bram36_weight_geometry": geometry_w,
        "bram36_bias_geometry": geometry_b,
        "bram36_parameter_geometry": geometry_w + geometry_b,
        "bram36_input_geometry": geometry_input,
        "bram36_total_geometry": geometry_total,
        "bram36_parameter_replication_geometry": sum(
            layer["bram36_parameter_replication_geometry"] for layer in estimates
        ),
        "mac_cost_proxy": sum(layer["mac_cost_proxy"] for layer in estimates) if is_integer else None,
        "max_operand_bits": max(layer["max_operand_bits"] for layer in estimates) if is_integer else None,
        "max_accumulator_bits": max(layer["accumulator_bits"] for layer in estimates),
        "max_required_accumulator_bits": (
            max(layer["required_accumulator_bits"] for layer in estimates) if is_integer else None
        ),
        "max_required_accumulator_range_bits": max(checked_ranges) if has_all_ranges else None,
        "accumulator_range_fits": (
            all(layer["accumulator_range_fits"] for layer in estimates) if has_all_ranges else None
        ),
        "dsp48e1_compatible": dsp_fit,
        "dsp_lanes_total": dsp_lanes,
        "pynq_compatible": (
            dsp_fit and dsp_lanes <= DSP48E1_COUNT and geometry_total <= BRAM36_COUNT
        ),
        "layers": estimates,
    }


def _actual_accumulator_range(weights, bias, input_format):
    # Each stored weight has a known sign. Inputs are independently bounded
    # by the input format, so all partial sums lie within the full-sum range.
    # Use native sums only after proving that each signed sum fits into int64.
    max_abs_weight = max(abs(int(weights.min())), abs(int(weights.max())))
    dtype = np.int64
    if max_abs_weight * weights.shape[1] > np.iinfo(np.int64).max:
        dtype = object
    positive = np.maximum(weights, 0).sum(axis=1, dtype=dtype)
    negative = np.minimum(weights, 0).sum(axis=1, dtype=dtype)
    minima, maxima = [], []
    for pos, neg, bias_value in zip(positive, negative, bias):
        pos, neg, bias_value = int(pos), int(neg), int(bias_value)
        lower = input_format.qmin * pos + input_format.qmax * neg
        upper = input_format.qmax * pos + input_format.qmin * neg
        minima.append(lower + min(0, bias_value))
        maxima.append(upper + max(0, bias_value))
    return min(minima), max(maxima)


def estimate_integer_hardware(input_format, layers):
    """Use the stored PTQ operands to supplement the type-based estimates."""
    dimensions = []
    widths = []
    previous_outputs = None
    for layer in layers:
        n_outputs, n_inputs = layer.weights.shape
        if layer.bias.shape != (n_outputs,) or min(n_outputs, n_inputs) <= 0:
            raise ValueError("expected nonempty (outputs, inputs) weights and an (outputs,) bias")
        if previous_outputs is not None and n_inputs != previous_outputs:
            raise ValueError("adjacent layers must have matching dimensions")
        previous_outputs = n_outputs
        dimensions.append(n_inputs)
        widths.append({
            "input_bits": input_format.bits,
            "input_signed": input_format.signed,
            "input_symmetric": input_format.symmetric,
            "weight_bits": layer.weight_format.bits,
            "weight_signed": layer.weight_format.signed,
            "weight_symmetric": layer.weight_format.symmetric,
            "bias_bits": layer.bias_format.bits,
            "output_bits": layer.output_format.bits,
            "accumulator_bits": layer.accumulator_bits,
            "product_bits": layer.product_bits,
            "n_mult": layer.n_mult,
            "accumulator_range": _actual_accumulator_range(layer.weights, layer.bias, input_format),
        })
        input_format = layer.output_format
    if not dimensions:
        raise ValueError("at least one quantized layer is required")
    dimensions.append(n_outputs)
    return estimate_hardware(dimensions, widths)
