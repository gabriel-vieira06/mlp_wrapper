"""Build the simulation LUT from an MNIST byte to the exported PTQ input code."""

import argparse
from fractions import Fraction
import json
from pathlib import Path
import re


def write_lut(manifest, destination):
    meta = json.loads(manifest.read_text())
    topology, config = meta["topology_id"], meta["configuration_id"]
    if not all(re.fullmatch(r"[a-zA-Z0-9_-]+", name) for name in (topology, config)):
        raise ValueError("invalid PTQ topology or configuration identifier")
    divisor = {"divide_255": 255, "divide_256": 256}[meta["input_mode"]]
    maximum = (1 << (meta["input_bits"] - int(meta["input_signed"]))) - 1
    scale = Fraction(2) ** max(-4096, min(4096, meta["input_frac_bits"]))
    words = (min(maximum, round(pixel * scale / divisor)) for pixel in range(256))
    destination.write_text(f"// {topology} {config}\n" + "".join(f"{q:08x}\n" for q in words))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    write_lut(args.manifest, args.destination)
