"""Exercise the Vivado project input boundary, including older notebook exports."""

import json
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory
import unittest

import numpy as np

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))
from prepare_ptq_sources import stage
from ptq_pixel_lut import write_lut

sys.path.insert(0, str(REPO / "Notebooks"))
from mlp_quantization import FixedFormat, quantize_pixels
from mlp_ptq_legacy import PIXEL_CODES


class ProjectInputTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.config = self.root / "configuration"
        shutil.copytree(REPO / "Vivado/ptq/64_32/E8_acc32", self.config)
        self.output = self.root / "sources"
        self.metadata = json.loads((self.config / "quantization.json").read_text())

    def test_batch_pixel_conversion_matches_notebook_for_all_bytes(self):
        raw = np.arange(256)
        recovered = (PIXEL_CODES.astype(np.int64) * 255 + (1 << 21)) >> 22
        np.testing.assert_array_equal(recovered, raw)
        manifest = self.config / "quantization.json"
        lut = self.root / "lut.mem"
        for mode in ("divide_255", "divide_256"):
            for signed, bits, frac in ((True, 8, 9), (False, 8, 7), (False, 16, 16),
                                       (True, 8, -1)):
                self.metadata.update(input_mode=mode, input_signed=signed,
                                     input_bits=bits, input_frac_bits=frac)
                manifest.write_text(json.dumps(self.metadata))
                write_lut(manifest, lut)
                codes = [int(word, 16) for word in lut.read_text().splitlines()[1:]]
                expected, _ = quantize_pixels(raw, FixedFormat(bits, frac, signed=signed), mode)
                np.testing.assert_array_equal(codes, expected)

    def test_rejects_nonzero_padding_in_six_bit_weights(self):
        path = self.config / self.metadata["layers"][0]["weight_file"]
        with path.open("r+b") as stream:
            stream.write(b"ff")
        with self.assertRaisesRegex(ValueError, "invalid 6-bit hexadecimal"):
            stage(self.config, self.output)
        self.assertFalse(self.output.exists())

    def test_requires_aligned_bias_and_connected_scales(self):
        self.metadata["layers"][1]["input_frac_bits"] += 1
        (self.config / "quantization.json").write_text(json.dumps(self.metadata))
        with self.assertRaisesRegex(ValueError, "fixed-point scales"):
            stage(self.config, self.output)

    def test_older_export_uses_npz_codes_and_sign_extends_logits(self):
        sim = self.config / "sim"
        inputs = np.loadtxt(sim / "inputs.mem", dtype=np.uint32, converters=lambda v: int(v, 16))
        logits = np.loadtxt(sim / "expected.mem", dtype=np.uint32, converters=lambda v: int(v, 16))
        np.savez(self.config / "quantized_reference.npz", input_codes=inputs.reshape(2, 784),
                 logits=logits.view(np.int32).reshape(2, 10))
        original = self.root / "expected_vectors"
        sim.rename(original)
        stage(self.config, self.output)
        for path in original.iterdir():
            self.assertEqual((self.output / path.name).read_bytes(), path.read_bytes())
