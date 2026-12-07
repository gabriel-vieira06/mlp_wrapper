"""Output formats for reproducible PTQ runs and SystemVerilog reference vectors."""

from pathlib import Path
from tempfile import NamedTemporaryFile
import csv
import hashlib
import json
import re

import numpy as np


def write_json(path, value):
    """Atomically publish a portable JSON document."""
    path = Path(path)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            json.dump(value, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.write("\n")
            stream.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def write_csv(path, rows, *, fields=None):
    """Write a table with stable column order and flattened scalar fields."""
    if fields is None:
        fields = list(dict.fromkeys(key for row in rows for key in row))
    with Path(path).open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def _limits(bits, signed):
    if not isinstance(bits, int) or isinstance(bits, bool) or not 1 <= bits <= 64:
        raise ValueError("bits must be an integer between 1 and 64")
    return (-(1 << (bits - 1)), (1 << (bits - 1)) - 1) if signed else (0, (1 << bits) - 1)


def write_hex_words(path, values, bits, *, signed=True):
    """Write C-order words with exactly ceil(bits/4) hexadecimal digits."""
    minimum, maximum = _limits(bits, signed)
    words = np.asarray(values).ravel(order="C")
    if words.dtype.kind not in "iu" and not (
        words.dtype.kind == "O" and all(isinstance(word, (int, np.integer)) for word in words)
    ):
        raise TypeError("hex words require integer values")
    if words.size and (int(words.min()) < minimum or int(words.max()) > maximum):
        raise OverflowError("hex word does not fit the stated width and sign")
    mask = (1 << bits) - 1
    digits = (bits + 3) // 4
    with Path(path).open("w", encoding="ascii", newline="\n") as stream:
        stream.writelines(f"{int(word) & mask:0{digits}x}\n" for word in words)


def read_hex_words(path, bits, *, signed=True, shape=None):
    """Read and sign-extend the stored width, checking padding and word count."""
    _limits(bits, signed)
    digits = (bits + 3) // 4
    pattern = re.compile(rf"[0-9A-Fa-f]{{{digits}}}")
    modulus = 1 << bits
    sign_bit = modulus >> 1

    def words(stream):
        for line_number, raw in enumerate(stream, 1):
            token = raw.rstrip("\r\n")
            if pattern.fullmatch(token) is None or int(token, 16) >= modulus:
                raise ValueError(f"{path}:{line_number}: invalid {bits}-bit word")
            code = int(token, 16)
            yield code - modulus if signed and code >= sign_bit else code

    with Path(path).open(encoding="ascii") as stream:
        result = np.fromiter(words(stream), dtype=np.uint64 if bits == 64 and not signed else np.int64)
    return result if shape is None else result.reshape(shape)


def sha256_file(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def refresh_manifest(run_dir):
    """Hash all current files in the run, excluding the manifest itself."""
    run_dir = Path(run_dir)
    manifest = run_dir / "sha256.json"
    files = {
        path.relative_to(run_dir).as_posix(): sha256_file(path)
        for path in sorted(run_dir.rglob("*"))
        if path.is_file() and path != manifest
    }
    write_json(manifest, {"algorithm": "SHA-256", "files": files})
    return manifest
