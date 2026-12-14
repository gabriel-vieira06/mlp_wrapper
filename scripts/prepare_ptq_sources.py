"""Stage one notebook export for the Vivado PTQ project or an RTL simulator."""

import argparse
import json
from pathlib import Path
import re
import shutil
from tempfile import TemporaryDirectory


REPO = Path(__file__).resolve().parents[1]
RTL = REPO / "Vivado" / "ptq"


def check_memory(path, bits, count):
    pattern = re.compile(rf"[0-9a-fA-F]{{{(bits + 3) // 4}}}")
    words = 0
    with path.open(encoding="ascii") as stream:
        for words, line in enumerate(stream, 1):
            word = line.rstrip("\r\n")
            if not pattern.fullmatch(word) or int(word, 16) >= 1 << bits:
                raise ValueError(f"{path}:{words}: invalid {bits}-bit hexadecimal code")
    if words != count:
        raise ValueError(f"{path}: expected {count} words, found {words}")


def validate(configuration, meta):
    catalog = json.loads((REPO / "Vivado/topologies/topologies.json").read_text())
    topology = catalog[meta["topology_id"]]
    dimensions = [topology["input_size"], *topology["hidden_sizes"], topology["output_size"]]
    if (meta["topology"] != dimensions or len(meta["layers"]) + 1 != len(dimensions)
            or meta["classes"] != dimensions[-1]):
        raise ValueError("dimensions do not match the topology catalog")
    if (meta["rounding"], meta["requantization_policy"], meta["overflow_policy"],
        meta["reference_vector_status"]) != ("nearest_even", "saturate", "flag_and_disqualify", "valid"):
        raise ValueError("expected valid nearest-even, saturating integer PTQ vectors")
    if not meta["relu_before_requantization"]:
        raise ValueError("expected ReLU before requantization")
    previous = (meta["input_bits"], meta["input_signed"], meta["input_frac_bits"])
    if previous[0] > 32 or meta["logit_bits"] > 32:
        raise ValueError("input and logit codes must fit the 32-bit AXI interface")
    memories = []
    for i, layer in enumerate(meta["layers"], 1):
        last = i == len(dimensions) - 1
        if (layer["configuration_id"] != meta["configuration_id"] or layer["layer"] != i
                or [layer["inputs"], layer["outputs"]] != dimensions[i-1:i+1]
                or layer["activation"] != ("linear" if last else "relu")):
            raise ValueError(f"layer {i}: inconsistent topology or configuration")
        for kind in ("input", "output", "weight", "bias"):
            if not 1 <= layer[f"{kind}_bits"] <= 64:
                raise ValueError(f"layer {i}: invalid {kind} width")
        if (previous != tuple(layer[f"input_{k}"] for k in ("bits", "signed", "frac_bits"))
                or layer["bias_frac_bits"] != layer["input_frac_bits"] + layer["weight_frac_bits"]
                or layer["requant_left_shift"] != layer["output_frac_bits"] - layer["bias_frac_bits"]):
            raise ValueError(f"layer {i}: incompatible fixed-point scales")
        previous = tuple(layer[f"output_{k}"] for k in ("bits", "signed", "frac_bits"))
        bits, signed, frac = previous
        maximum = (1 << (bits - int(signed))) - 1
        if (layer["output_qmax"] != maximum or layer["output_qmin"] != (-maximum if signed else 0)
                or not layer["weight_signed"] or not layer["bias_signed"]
                or min(layer["product_bits"], layer["n_mult"]) < 1 or layer["accumulator_bits"] < 2):
            raise ValueError(f"layer {i}: unsupported arithmetic format")
        for kind, depth in (("weight", layer["inputs"] * layer["outputs"]), ("bias", layer["outputs"])):
            path = Path(layer[f"{kind}_file"])
            if path.parent != Path("mem") or not re.fullmatch(r"[A-Za-z0-9_.-]+\.mem", path.name):
                raise ValueError(f"layer {i}: expected a memory under mem/")
            check_memory(configuration / path, layer[f"{kind}_bits"], depth)
            memories.append(configuration / path)
    if previous != (meta["logit_bits"], True, meta["logit_frac_bits"]):
        raise ValueError("final layer must produce the declared signed logits")
    return memories


def wrapper(layers):
    lines = ["""`timescale 1ns/1ps
module mlp(
    input wire clk, rst_n,
    input wire [31:0] s_axis_tdata,
    input wire s_axis_tvalid, s_axis_tlast,
    output wire s_axis_tready,
    output wire [31:0] m_axis_tdata,
    output wire m_axis_tvalid, m_axis_tlast,
    input wire m_axis_tready,
    output wire dbg_valid_in, dbg_valid_out
);
    assign dbg_valid_in = s_axis_tvalid;
    assign dbg_valid_out = m_axis_tvalid;"""]
    first_bits = layers[0]["input_bits"]
    lines.extend([f"    wire [{first_bits-1}:0] x0 = s_axis_tdata[{first_bits-1}:0];",
                  "    wire valid0 = s_axis_tvalid;", "    wire ready0;",
                  "    assign s_axis_tready = ready0;"])
    for i, layer in enumerate(layers, 1):
        lines.append(f"    wire [{layer['output_bits']-1}:0] x{i};")
        lines.append(f"    wire valid{i}, ready{i}, last{i};")
        params = {key: layer[field] for key, field in (
            ("INPUTS", "inputs"), ("OUTPUTS", "outputs"), ("XB", "input_bits"),
            ("WB", "weight_bits"), ("BB", "bias_bits"), ("YB", "output_bits"),
            ("PB", "product_bits"), ("AB", "accumulator_bits"), ("LANES", "n_mult"),
            ("SHIFT", "requant_left_shift"))}
        params.update(X_SIGNED=int(layer["input_signed"]), Y_SIGNED=int(layer["output_signed"]),
                      RELU=int(layer["activation"] == "relu"))
        for kind in ("weight", "bias"):
            params[kind.upper() + "_FILE"] = '"' + Path(layer[kind + "_file"]).name + '"'
        parameters = ",\n        ".join(f".{key}({value})" for key, value in params.items())
        lines.append(f"""    ptq_dense #(
        {parameters}
    ) layer{i} (
        .clk(clk), .rst_n(rst_n),
        .x(x{i-1}), .x_valid(valid{i-1}), .x_ready(ready{i-1}),
        .y(x{i}), .y_valid(valid{i}), .y_ready(ready{i}), .y_last(last{i})
    );""")
    i = len(layers)
    lines.append(f"""    assign ready{i} = m_axis_tready;
    assign m_axis_tvalid = valid{i};
    assign m_axis_tlast = last{i};
    assign m_axis_tdata = $signed(x{i});
endmodule
""")
    return "\n".join(lines)


def stage(configuration, destination):
    meta = json.loads((configuration / "quantization.json").read_text())
    memories = validate(configuration, meta)
    if destination.exists():
        raise ValueError(f"destination already exists: {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=destination.parent) as temporary:
        package = Path(temporary) / "sources"
        package.mkdir()
        for path in memories:
            shutil.copyfile(path, package / path.name)
        shutil.copyfile(configuration / "quantization.json", package / "quantization.json")
        (package / "mlp.v").write_text(wrapper(meta["layers"]))
        for filename in ("ptq_dense.sv", "ptq_tb.sv"):
            shutil.copyfile(RTL / filename, package / filename)
        vectors = (("input_codes", "inputs", meta["topology"][0]),
                   ("logits", "expected", meta["classes"]))
        if (configuration / "sim").is_dir():
            for _, name, count in vectors:
                source = configuration / "sim" / f"{name}.mem"
                check_memory(source, 32, 2 * count)
                shutil.copyfile(source, package / source.name)
        elif (configuration / "quantized_reference.npz").is_file():
            # Older notebooks stored the bit-exact vectors exclusively in NPZ.
            import numpy as np
            with np.load(configuration / "quantized_reference.npz", allow_pickle=False) as ref:
                for key, name, count in vectors:
                    samples = ref[key][:2]
                    if samples.shape != (2, count):
                        raise ValueError(f"expected two reference frames for {key}")
                    (package / f"{name}.mem").write_text(
                        "".join(f"{int(v) & 0xffffffff:08x}\n" for v in samples.flat))
        package.rename(destination)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("configuration", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    stage(args.configuration, args.destination)
