"""Uniform power-of-two quantization and exact integer rounding for PTQ."""

from dataclasses import dataclass
from operator import index

import numpy as np


def signed_limits(bits):
    """Return the inclusive limits of a two's-complement integer."""
    bits = index(bits)
    if bits < 1:
        raise ValueError("signed integer width must be positive")
    return -(1 << (bits - 1)), (1 << (bits - 1)) - 1


@dataclass(frozen=True)
class FixedFormat:
    """Store q in the given width and interpret it as q * 2**(-frac_bits)."""

    bits: int
    frac_bits: int
    signed: bool = True
    symmetric: bool = True

    def __post_init__(self):
        bits = index(self.bits)
        frac_bits = index(self.frac_bits)
        minimum = 2 if self.signed and self.symmetric else 1
        maximum = 64 if self.signed else 63
        if not minimum <= bits <= maximum:
            raise ValueError(f"format width must be between {minimum} and {maximum} bits")
        object.__setattr__(self, "bits", bits)
        object.__setattr__(self, "frac_bits", frac_bits)

    @property
    def qmax(self):
        return (1 << (self.bits - int(self.signed))) - 1

    @property
    def qmin(self):
        if not self.signed:
            return 0
        return -self.qmax if self.symmetric else -(1 << (self.bits - 1))

    @property
    def step(self):
        with np.errstate(over="ignore", under="ignore"):
            return float(np.ldexp(1.0, _bounded_float_exponent(-self.frac_bits)))


def _bounded_float_exponent(frac_bits):
    # Further scaling cannot change any representable binary64 result.
    return max(-4096, min(4096, frac_bits))


def _finite(values):
    values = np.asarray(values)
    if not np.isrealobj(values):
        raise ValueError("quantization requires real values")
    values = values.astype(np.float64, copy=False)
    if not values.size or not np.isfinite(values).all():
        raise ValueError("quantization requires nonempty, finite values")
    return values


def choose_format(values, bits, *, signed=True, percentile=None):
    """Fit a Q format to the maximum magnitude or to a calibration percentile."""
    values = _finite(values)
    template = FixedFormat(bits, 0, signed)
    if not signed and values.min() < 0:
        raise ValueError("unsigned calibration requires nonnegative values")
    magnitudes = np.abs(values)
    if percentile is None:
        limit = float(magnitudes.max())
    else:
        if not 0 < percentile <= 100:
            raise ValueError("percentile must be within (0, 100]")
        limit = float(np.percentile(magnitudes, percentile))
    if limit == 0:
        return template

    # Solve limit * 2**F <= qmax exactly at powers-of-two boundaries.
    numerator, denominator = limit.as_integer_ratio()
    capacity = template.qmax * denominator
    frac_bits = capacity.bit_length() - numerator.bit_length()
    if frac_bits >= 0:
        overshoot = numerator << frac_bits > capacity
    else:
        overshoot = numerator > capacity << -frac_bits
    return FixedFormat(bits, frac_bits - int(overshoot), signed)


def quantize(values, fmt):
    """Return the rounded, clipped codes and the count clipped after rounding."""
    values = _finite(values)
    frac_bits = _bounded_float_exponent(fmt.frac_bits)
    with np.errstate(over="ignore", under="ignore"):
        rounded = np.rint(np.ldexp(values, frac_bits))
    if max(abs(fmt.qmin), fmt.qmax) <= 1 << 53:
        saturated = (rounded < fmt.qmin) | (rounded > fmt.qmax)
        codes = np.clip(rounded, fmt.qmin, fmt.qmax).astype(np.int64)
        return codes, int(np.count_nonzero(saturated))

    # Larger code limits are not necessarily representable exactly in binary64.
    codes = np.empty(values.shape, dtype=np.int64)
    clipped = 0
    for idx, value in enumerate(rounded.flat):
        code = int(value) if np.isfinite(value) else value
        clipped += code < fmt.qmin or code > fmt.qmax
        codes.flat[idx] = min(fmt.qmax, max(fmt.qmin, code))
    return codes, int(clipped)


def dequantize(values, fmt):
    """Reconstruct codes as float64 for analysis, outside the integer datapath."""
    frac_bits = _bounded_float_exponent(-fmt.frac_bits)
    with np.errstate(over="ignore", under="ignore"):
        return np.ldexp(np.asarray(values, dtype=np.float64), frac_bits)


def _signed_width(minimum, maximum):
    negative_bits = (~minimum).bit_length() if minimum < 0 else 0
    positive_bits = maximum.bit_length() if maximum > 0 else 0
    return 1 + max(negative_bits, positive_bits)


def effective_signed_bits(values):
    """Width that retains all codes by removing redundant sign bits only."""
    values = np.asarray(values)
    if not values.size:
        raise ValueError("effective width requires nonempty integer codes")
    return _signed_width(index(values.min()), index(values.max()))


def _nearest_even_ratio(numerator, denominator):
    quotient, remainder = divmod(numerator, denominator)
    return quotient + int(2 * remainder > denominator or
                          (2 * remainder == denominator and quotient & 1))


def round_shift_even(value, shift):
    """Shift right with nearest-even rounding, or left for a negative shift."""
    value, shift = index(value), index(shift)
    if not value:
        return 0
    if shift <= 0:
        return value << -shift
    if shift > abs(value).bit_length():
        return 0
    return _nearest_even_ratio(value, 1 << shift)


def sign_extend(values, bits):
    """Decode the low bits of scalar or array words as two's-complement."""
    minimum, maximum = signed_limits(bits)
    if bits > 64:
        raise ValueError("sign extension to int64 requires at most 64 bits")
    values = np.asarray(values)
    sign_bit = -minimum
    word_mask = maximum - minimum
    decoded = ((index(word) & word_mask) ^ sign_bit for word in values.flat)
    return np.fromiter((word - sign_bit for word in decoded),
                       dtype=np.int64, count=values.size).reshape(values.shape)


def _requantize_wide(values, shift, fmt):
    codes = np.empty(values.shape, dtype=np.int64)
    clipped = 0
    for idx, word in enumerate(values.flat):
        value = index(word)
        if shift <= -64 and value:
            codes.flat[idx] = fmt.qmax if value > 0 else fmt.qmin
            clipped += 1
            continue
        code = round_shift_even(value, shift)
        clipped += code < fmt.qmin or code > fmt.qmax
        codes.flat[idx] = min(fmt.qmax, max(fmt.qmin, code))
    return codes, clipped


def requantize(values, source_frac_bits, output_format):
    """Rescale signed integer intermediates, round ties to even, then saturate."""
    values = np.asarray(values)
    shift = index(source_frac_bits) - output_format.frac_bits
    fmt = output_format
    if values.dtype.kind not in "iuO":
        raise ValueError("requantization requires integer codes")
    if values.dtype.kind in "uO":
        return _requantize_wide(values, shift, fmt)

    values = values.astype(np.int64, copy=False)
    if shift >= 64:
        return np.zeros_like(values), 0
    if shift > 0:
        half = 1 << (shift - 1)
        remainder = values & ((1 << shift) - 1)
        quotient = values >> shift
        round_up = (remainder > half) | ((remainder == half) & ((quotient & 1) != 0))
        rounded = quotient + round_up
        saturated = (rounded < fmt.qmin) | (rounded > fmt.qmax)
        return np.clip(rounded, fmt.qmin, fmt.qmax), int(np.count_nonzero(saturated))
    if shift == 0:
        saturated = (values < fmt.qmin) | (values > fmt.qmax)
        return np.clip(values, fmt.qmin, fmt.qmax), int(np.count_nonzero(saturated))

    if shift <= -64:
        below = values < 0
        above = values > 0
        result = np.where(below, fmt.qmin, np.where(above, fmt.qmax, 0))
        return result, int(np.count_nonzero(below | above))

    # Clamp operands before shifting to prevent overflow in the host int64.
    scale = 1 << -shift
    low_limit = -(-fmt.qmin // scale)
    high_limit = fmt.qmax // scale
    below = values < low_limit
    above = values > high_limit
    result = np.clip(values, low_limit, high_limit) << -shift
    result = np.where(below, fmt.qmin, np.where(above, fmt.qmax, result))
    return result, int(np.count_nonzero(below | above))


def quantize_pixels(pixels, fmt, mode="divide_255"):
    """Quantize raw bytes via an exact integer lookup for p/255 or p/256."""
    denominator = {"divide_255": 255, "divide_256": 256}.get(mode)
    if denominator is None:
        raise ValueError("pixel mode must be divide_255 or divide_256")
    pixels = np.asarray(pixels)
    if (pixels.dtype.kind not in "iu" or not pixels.size
            or int(pixels.min()) < 0 or int(pixels.max()) > 255):
        raise ValueError("pixels must be integer intensities in [0, 255]")

    frac_bits = _bounded_float_exponent(fmt.frac_bits)
    numerator = 1 << max(0, frac_bits)
    denominator <<= max(0, -frac_bits)
    codes = [_nearest_even_ratio(pixel * numerator, denominator) for pixel in range(256)]
    clamped = np.array([min(fmt.qmax, code) for code in codes], dtype=np.int64)
    saturated = np.array([code > fmt.qmax for code in codes])
    return clamped[pixels], int(np.count_nonzero(saturated[pixels]))
