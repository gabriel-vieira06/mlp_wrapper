"""Read, export, and evaluate the 32-bit fixed-point MLP used by the RTL."""

from operator import index as integer_index
from pathlib import Path
import re
from tempfile import TemporaryDirectory

import numpy as np


FRACTION_BITS = 22
SCALE = 1 << FRACTION_BITS
LEGACY_WEIGHT_FORMAT = "Q10.22"
EXPORT_WEIGHT_FORMAT = "Q4.28"
WEIGHT_FORMAT_FILE = "weight_format.txt"
WEIGHT_FRACTION_BITS = {LEGACY_WEIGHT_FORMAT: FRACTION_BITS, EXPORT_WEIGHT_FORMAT: 28}
WEIGHT_SCALE = 1 << WEIGHT_FRACTION_BITS[EXPORT_WEIGHT_FORMAT]
LEGACY_BIAS_SHIFT = 10
MIN_WORD = -(1 << 31)
MAX_WORD = (1 << 31) - 1
MAX_UNSIGNED_WORD = (1 << 32) - 1
PIXELS = 784
IMAGES_PER_BATCH = 1000
BATCH_COUNT = 10
CLASSES = 10

HEX_WORD = re.compile(rb"[0-9a-fA-F]{8}(?:\r?\n)?")
HEX_LABEL = re.compile(rb"(?:0[xX])?[0-9a-fA-F]+(?:\r?\n)?")


def _validate_preset(preset):
    if re.fullmatch(r"[A-Za-z0-9_]+", preset) is None:
        raise ValueError("preset must contain only letters, digits, and underscores")


def _memory_path(directory, preset, layer, kind):
    return directory / f"mlp_{preset}_H{layer}{kind}.mem"


def _validated_layers(layers):
    result = []
    for weights, bias in layers:
        weights, bias = np.asarray(weights), np.asarray(bias)
        if weights.ndim != 2 or not weights.size or bias.shape != (weights.shape[0],):
            raise ValueError("each layer requires (out, in) weights and an (out,) bias")
        if result and weights.shape[1] != result[-1][0].shape[0]:
            raise ValueError("adjacent layers must have matching input and output widths")
        result.append((weights, bias))
    if not result:
        raise ValueError("at least one layer is required")
    return result


def _fixed_words(values):
    if not np.isrealobj(values):
        raise ValueError("weights and biases must be real")
    values = values.astype(np.float64, copy=False)
    if not np.isfinite(values).all():
        raise ValueError("weights and biases must be finite")
    # Clip before scaling so even large finite values saturate without overflow.
    scaled = np.clip(values, MIN_WORD / WEIGHT_SCALE, MAX_WORD / WEIGHT_SCALE) * WEIGHT_SCALE
    return np.rint(scaled).astype(np.int32).view(np.uint32)


def export_memories(directory, preset, layers):
    """Export row-major 32-bit Q4.28 memories and their Vivado format marker."""
    _validate_preset(preset)
    layers = _validated_layers(layers)
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    paths = []
    # Stage all files before replacing existing exports, including validation.
    with TemporaryDirectory(dir=directory) as temporary:
        staging = Path(temporary)
        for index, (weights, bias) in enumerate(layers, 1):
            for kind, values in (("W", weights), ("B", bias)):
                path = _memory_path(directory, preset, index, kind)
                words = _fixed_words(values)
                with (staging / path.name).open("w", encoding="ascii", newline="\n") as stream:
                    np.savetxt(stream, words.ravel(), fmt="%08x")
                paths.append(path)
        marker = staging / WEIGHT_FORMAT_FILE
        marker.write_text(f"{EXPORT_WEIGHT_FORMAT}\n", encoding="ascii")
        for path in paths:
            (staging / path.name).replace(path)
        marker.replace(directory / WEIGHT_FORMAT_FILE)
    return tuple(paths)


def _read_words(path, count, pattern=HEX_WORD, maximum=MAX_UNSIGNED_WORD):
    with path.open("rb") as stream:
        def words():
            for line in range(1, count + 1):
                token = stream.readline()
                if pattern.fullmatch(token) is None:
                    raise ValueError(f"{path}: missing or invalid hex word at line {line}")
                value = int(token, 16)
                if value > maximum:
                    raise ValueError(f"{path}: value out of range at line {line}")
                yield value

        values = np.fromiter(words(), dtype=np.uint32, count=count)
        if stream.read(1):
            raise ValueError(f"{path}: expected exactly {count} words")
    return values


def load_memories(directory, preset, widths):
    """Load signed weights and raw bias words for the full width sequence."""
    _validate_preset(preset)
    widths = tuple(map(integer_index, widths))
    if len(widths) < 2 or min(widths) < 1:
        raise ValueError("widths must contain positive input and output sizes")
    directory = Path(directory)
    result = []
    for index, (inputs, outputs) in enumerate(zip(widths, widths[1:]), 1):
        weights = _read_words(_memory_path(directory, preset, index, "W"), inputs * outputs)
        bias = _read_words(_memory_path(directory, preset, index, "B"), outputs)
        result.append((weights.view(np.int32).reshape(outputs, inputs), bias))
    return result


def read_weight_format(directory):
    """Read the format marker, with unmarked directories treated as legacy."""
    marker = Path(directory) / WEIGHT_FORMAT_FILE
    try:
        weight_format = marker.read_text(encoding="ascii").strip()
    except FileNotFoundError:
        return LEGACY_WEIGHT_FORMAT
    if weight_format not in WEIGHT_FRACTION_BITS:
        raise ValueError(f"{marker}: expected Q4.28 or Q10.22")
    return weight_format


def load_test_batch(directory, index):
    """Load a complete canonical MNIST batch of 1,000 images and labels."""
    index = integer_index(index)
    if not 0 <= index < BATCH_COUNT:
        raise ValueError(f"batch index must be between 0 and {BATCH_COUNT - 1}")
    directory = Path(directory)
    samples = _read_words(
        directory / f"test_samples_{index:02d}.mem", IMAGES_PER_BATCH * PIXELS
    )
    labels = _read_words(
        directory / f"test_labels_{index:02d}.mem", IMAGES_PER_BATCH, HEX_LABEL, CLASSES - 1
    )
    return samples.view(np.int32).reshape(IMAGES_PER_BATCH, PIXELS), labels.astype(np.intp)


def rtl_logits(pixels, layers, *, weight_format=LEGACY_WEIGHT_FORMAT):
    """Return signed Q10.22 scores using the RTL arithmetic of the chosen format."""
    shift = WEIGHT_FRACTION_BITS[weight_format]
    layers = _validated_layers(layers)
    values = np.asarray(pixels, dtype=np.int32)
    if values.ndim not in (1, 2) or values.shape[-1] != layers[0][0].shape[1]:
        raise ValueError("pixel width must match the first input layer")

    for index, (weights, bias) in enumerate(layers):
        weights = weights.astype(np.int32, copy=False)
        bias = bias.astype(np.uint32, copy=False)
        # Integer matmul and addition wrap modulo 2**64, like the RTL accumulator.
        accumulated = values.astype(np.int64) @ weights.T.astype(np.int64)
        if weight_format == LEGACY_WEIGHT_FORMAT:
            accumulated += bias.astype(np.int64) << LEGACY_BIAS_SHIFT
        else:
            # Align the signed Q4.28 bias to the product's 50 fraction bits.
            accumulated += bias.view(np.int32).astype(np.int64) << FRACTION_BITS
        if index < len(layers) - 1:
            np.maximum(accumulated, 0, out=accumulated)
        # Return to Q10.22 by discarding the weight's fractional scaling.
        values = (accumulated >> shift).astype(np.int32)
    return values
