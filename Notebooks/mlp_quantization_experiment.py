"""Run a train/calibrate/validate/test PTQ study with one frozen Float32 model."""

from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4
import hashlib
import json
import platform
import re
import subprocess

import numpy as np

from mlp_calibration import (
    activation_statistics, float_trace, load_mnist, model_parameters,
    parameter_statistics, prepare_float_model, split_fingerprint, stratified_split,
)
from mlp_hardware_estimation import estimate_hardware, estimate_integer_hardware
from mlp_integer_inference import infer_integer, prepare_layer
from mlp_fixed_point import LEGACY_BIAS_SHIFT, WEIGHT_FORMAT_FILE
from mlp_ptq_export import refresh_manifest, sha256_file, write_csv, write_hex_words, write_json
from mlp_ptq_legacy import infer_legacy, prepare_legacy
from mlp_ptq_metrics import classification_metrics, layer_error
from mlp_ptq_selection import select_configurations
from mlp_quantization import FixedFormat, choose_format, dequantize, quantize, quantize_pixels


NOTEBOOKS = Path(__file__).resolve().parent
TOPOLOGY_CATALOG = NOTEBOOKS.parent / "Vivado" / "topologies" / "topologies.json"
OFFICIAL_SPLIT = (50_000, 5_000, 5_000)
BASELINE_IDS = ("E0", "E1", "E2")
OVERFLOW_EVENTS = ("multiplication_overflow", "accumulation_overflow", "bias_add_overflow")
ID_PATTERN = re.compile(r"[A-Za-z0-9_-]+")
LayerWidths = int | tuple[int, ...]
LayerExponents = int | None | tuple[int | None, ...]


@dataclass(frozen=True)
class QuantizationSpec:
    configuration_id: str
    weight_bits: LayerWidths = 8
    activation_bits: LayerWidths = 8
    input_bits: int = 8
    logit_bits: int = 16
    accumulator_bits: LayerWidths = 48
    bias_bits: LayerExponents = None
    input_signed: bool = False
    input_mode: str = "divide_255"
    activation_signed: bool = True
    activation_percentile: float | None = None
    weight_percentile: float | None = None
    input_percentile: float | None = None
    logit_percentile: float | None = None
    input_frac_bits: int | None = None
    weight_frac_bits: LayerExponents = None
    activation_frac_bits: LayerExponents = None
    logit_frac_bits: int | None = None
    n_mult: LayerWidths = 1
    product_bits: LayerExponents = None
    observe_partials: bool = False


@dataclass(frozen=True)
class SensitivityConfig:
    weight_bits: tuple[int, ...] = (16, 12, 8, 6, 4)
    activation_bits: tuple[int, ...] = (16, 12, 8)
    input_bits: tuple[int, ...] = (8, 16)
    input_modes: tuple[str, ...] = ("divide_255", "divide_256")
    include_signed_input: bool = True


def default_matrix():
    """Integer candidate rows. E0, E1 and E2 are evaluated by the runner."""
    widths = ((16, 16), (12, 16), (8, 16), (8, 12), (8, 8), (6, 8), (4, 8))
    candidates = tuple(
        QuantizationSpec(f"E{number}", weights, activations, input_bits=16 if number < 6 else 8)
        for number, (weights, activations) in enumerate(widths, 3)
    )
    return candidates + (
        replace(candidates[4], configuration_id="E7_div256", input_mode="divide_256"),
        replace(candidates[4], configuration_id="E7_input16", input_bits=16),
        replace(candidates[4], configuration_id="E7_bias32", bias_bits=32),
    )


@dataclass(frozen=True)
class ExperimentConfig:
    topology_id: str
    model_mode: str = "train"
    checkpoint_path: str | Path | None = None
    epochs: int = 15
    learning_rate: float = 1e-3
    batch_size: int = 64
    seed: int = 42
    max_accuracy_drop_pp: float = 0.5
    matrix: tuple[QuantizationSpec, ...] = field(default_factory=default_matrix)
    run_sensitivity: bool = True
    run_acc32: bool = True
    sensitivity: SensitivityConfig = field(default_factory=SensitivityConfig)
    data_dir: str | Path | None = None
    output_dir: str | Path | None = None
    device: str = "cpu"
    download: bool = True
    tie_break: tuple[str, ...] = (
        "-accuracy", "storage_bits_total", "mac_cost_proxy", "max_operand_bits", "configuration_id",
    )


def topology_dimensions(topology_id):
    entries = json.loads(TOPOLOGY_CATALOG.read_text(encoding="utf-8"))
    if topology_id not in entries:
        raise ValueError(f"Unknown topology {topology_id!r}. Available: {', '.join(entries)}")
    entry = entries[topology_id]
    return (entry["input_size"], *entry["hidden_sizes"], entry["output_size"])


def _versions():
    versions = {"python": platform.python_version(), "platform": platform.platform()}
    for dependency in ("numpy", "torch", "torchvision", "pandas", "matplotlib", "nbformat"):
        try:
            versions[dependency] = version(dependency)
        except PackageNotFoundError:
            versions[dependency] = None
    return versions


def _commit():
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=NOTEBOOKS.parent,
            text=True, stderr=subprocess.DEVNULL,
        ).strip()
    except (FileNotFoundError, subprocess.CalledProcessError):
        return None


def _per_layer(value, count, name):
    if isinstance(value, (tuple, list)):
        if len(value) != count:
            raise ValueError(f"{name} requires {count} entries, got {len(value)}")
        return value
    return [value] * count


def _format(values, bits, frac_bits, *, signed=True, percentile=None):
    if frac_bits is not None:
        if percentile is not None:
            raise ValueError("choose a fixed exponent or percentile calibration for a tensor")
        return FixedFormat(bits, frac_bits, signed=signed)
    return choose_format(values, bits, signed=signed, percentile=percentile)


def _input_format(pixels, bits, signed, mode, frac_bits=None, percentile=None):
    if mode not in ("divide_255", "divide_256"):
        raise ValueError(f"Unknown input normalization: {mode!r}")
    if frac_bits is None and percentile is None and mode == "divide_256" and not signed:
        # Unsigned 8-bit stores the original pixel code at F=8.
        frac_bits = bits
    divisor = 255 if mode == "divide_255" else 256
    return _format(pixels.astype(np.float64) / divisor, bits, frac_bits,
                   signed=signed, percentile=percentile)


def _size_ratio(count, size):
    return count / size if size else 0.0


def _layer_formats(configuration_id, input_format, layers, dimensions):
    rows = []
    for layer_number, layer in enumerate(layers, 1):
        weight, bias, output = layer.weight_format, layer.bias_format, layer.output_format
        rows.append({
            "configuration_id": configuration_id,
            "layer": layer_number,
            "inputs": dimensions[layer_number - 1],
            "outputs": dimensions[layer_number],
            "input_bits": input_format.bits,
            "input_frac_bits": input_format.frac_bits,
            "input_signed": input_format.signed,
            "input_qmin": input_format.qmin,
            "input_qmax": input_format.qmax,
            "weight_bits": weight.bits,
            "weight_frac_bits": weight.frac_bits,
            "weight_signed": weight.signed,
            "weight_qmin": weight.qmin,
            "weight_qmax": weight.qmax,
            "bias_bits": bias.bits,
            "bias_frac_bits": bias.frac_bits,
            "bias_signed": bias.signed,
            "bias_qmin": bias.qmin,
            "bias_qmax": bias.qmax,
            "bias_required_bits": layer.bias_required_bits,
            "output_bits": output.bits,
            "output_frac_bits": output.frac_bits,
            "output_signed": output.signed,
            "output_qmin": output.qmin,
            "output_qmax": output.qmax,
            "accumulator_bits": layer.accumulator_bits,
            "product_bits": layer.product_bits if layer.product_bits is not None else input_format.bits + weight.bits,
            "requant_left_shift": output.frac_bits - bias.frac_bits,
            "activation": layer.activation,
            "n_mult": layer.n_mult,
        })
        input_format = output
    return rows


def _prediction_rows(labels, predictions, raw_logits, batch_size=1000):
    ids = list(predictions)
    columns = {name: predictions[name] for name in ids}
    for name, logits in raw_logits.items():
        for digit in range(logits.shape[1]):
            columns[f"{name}_logit_{digit}"] = logits[:, digit]
    return [
        {"image_index": index, "batch": index // batch_size, "label": int(label),
         **{name: int(values[index]) for name, values in columns.items()}}
        for index, label in enumerate(labels)
    ]


class ExperimentRunner:
    """Keep official test data outside preparation, sweep and selection."""

    def __init__(self, config, *, split_sizes=OFFICIAL_SPLIT):
        self.config = config
        self.dimensions = topology_dimensions(config.topology_id)
        self.split_sizes = tuple(split_sizes)
        self.data_dir = Path(config.data_dir or NOTEBOOKS / ".local" / "data").expanduser()
        self.output_dir = Path(config.output_dir or NOTEBOOKS / ".local" / "ptq_runs").expanduser()
        self.run_dir = None
        self._stage = "new"
        self._integer_candidates = {}
        self._formats_by_id = {}
        self.validation_rows = []
        self.validation_metrics = {}
        self.format_rows = []
        self.test_rows = []
        self.test_metrics = {}

    def _require(self, stage):
        if self._stage != stage:
            raise RuntimeError(f"Expected stage {stage!r}, found {self._stage!r}")

    def prepare(self):
        self._require("new")
        config = self.config
        if config.model_mode not in ("train", "load") or (
            (config.model_mode == "load") != (config.checkpoint_path is not None)
        ):
            raise ValueError("choose train without checkpoint_path or load with checkpoint_path")
        if not np.isfinite(config.max_accuracy_drop_pp) or not 0 <= config.max_accuracy_drop_pp <= 100:
            raise ValueError("max_accuracy_drop_pp must be between 0 and 100")
        names = [spec.configuration_id for spec in config.matrix]
        if any(
            not ID_PATTERN.fullmatch(name) or name in BASELINE_IDS
            or name.startswith(("W_only_", "A_only_", "Input_only_"))
            or name.endswith("_acc32") for name in names
        ) or len(set(names)) != len(names):
            raise ValueError("candidate IDs must be unique, filesystem-safe and avoid reserved names")

        pixels, labels = load_mnist(self.data_dir, train=True, download=config.download)
        indices = stratified_split(labels, seed=config.seed, sizes=self.split_sizes)
        split_record = {name: values.tolist() for name, values in indices.items()}
        split_digest = hashlib.sha256(
            json.dumps(split_record, separators=(",", ":"), sort_keys=True).encode()
        ).hexdigest()
        training_split_digest = split_fingerprint(indices["train"])
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        self.run_dir = self.output_dir / config.topology_id / f"{stamp}-{uuid4().hex[:10]}"
        self.run_dir.mkdir(parents=True)
        (self.run_dir / "figures").mkdir()
        write_json(self.run_dir / "dataset_split.json", {
            "dataset": "MNIST",
            "source": "official training split",
            "seed": config.seed,
            "algorithm": "stratified exact sizes, deterministic NumPy generator",
            "sizes": {name: len(values) for name, values in indices.items()},
            "indices_sha256": split_digest,
            "training_indices_sha256": training_split_digest,
            "indices": split_record,
            "test_order": "official order; batch index is image_index // 1000",
        })
        config_record = asdict(config)
        for key in ("data_dir", "output_dir", "checkpoint_path"):
            config_record[key] = str(config_record[key]) if config_record[key] is not None else None
        config_record.update({
            "dimensions": self.dimensions, "commit": _commit(),
            "versions": _versions(), "split_sha256": split_digest,
            "topology_catalog_sha256": sha256_file(TOPOLOGY_CATALOG),
            "source_sha256": {
                source.name: sha256_file(source)
                for source in sorted(NOTEBOOKS.glob("mlp_*.py"))
            },
            "float_preprocessing": "uint8 converted to Float32 and divided by 255",
            "folds": dict(zip(("training", "calibration", "validation"), self.split_sizes)),
            "rounding": "nearest_even",
            "overflow_policy": "flag accumulator, product or bias overflow and disqualify",
            "output_policy": "saturate to selected symmetric signed or unsigned range",
            "legacy_reference_ids": BASELINE_IDS,
        })
        train_index = indices["train"]
        self.model, self.history = prepare_float_model(
            self.dimensions, pixels[train_index], labels[train_index],
            checkpoint_path=self.run_dir / "float_model.pt", load_checkpoint=config.checkpoint_path,
            epochs=config.epochs, learning_rate=config.learning_rate, batch_size=config.batch_size,
            seed=config.seed, device=config.device, split_digest=training_split_digest,
        )
        config_record["float_model_provenance"] = self.model.ptq_metadata
        write_json(self.run_dir / "experiment_config.json", config_record)
        write_csv(self.run_dir / "training_history.csv", self.history,
                  fields=("epoch", "loss", "accuracy"))
        self.weights, self.biases = model_parameters(self.model)
        self._calibration_pixels = pixels[indices["calibration"]]
        validation = indices["validation"]
        self._validation_pixels = pixels[validation]
        self._validation_labels = labels[validation]
        self.calibration_trace = float_trace(self.model, self._calibration_pixels,
                                             batch_size=config.batch_size)
        self.parameter_stats = parameter_statistics(self.weights, self.biases)
        self.activation_stats = activation_statistics(self.calibration_trace)
        write_csv(self.run_dir / "parameter_statistics.csv", self.parameter_stats)
        write_csv(self.run_dir / "activation_statistics.csv", self.activation_stats)
        self._stage = "prepared"
        return self

    def _prepare_integer(self, spec):
        layer_count = len(self.weights)
        hidden_count = layer_count - 1
        inputs = _input_format(
            self._calibration_pixels, spec.input_bits, spec.input_signed, spec.input_mode,
            spec.input_frac_bits, spec.input_percentile,
        )
        weight_bits = _per_layer(spec.weight_bits, layer_count, "weight_bits")
        weight_frac = _per_layer(spec.weight_frac_bits, layer_count, "weight_frac_bits")
        hidden_bits = _per_layer(spec.activation_bits, hidden_count, "activation_bits")
        hidden_frac = _per_layer(spec.activation_frac_bits, hidden_count, "activation_frac_bits")
        bias_bits = _per_layer(spec.bias_bits, layer_count, "bias_bits")
        acc_bits = _per_layer(spec.accumulator_bits, layer_count, "accumulator_bits")
        products = _per_layer(spec.product_bits, layer_count, "product_bits")
        mults = _per_layer(spec.n_mult, layer_count, "n_mult")

        layers, incoming = [], inputs
        for index, (weight, bias) in enumerate(zip(self.weights, self.biases, strict=True)):
            weights = _format(
                weight, weight_bits[index], weight_frac[index], percentile=spec.weight_percentile,
            )
            if index < hidden_count:
                output = _format(
                    self.calibration_trace[f"layer_{index + 1}_post"], hidden_bits[index],
                    hidden_frac[index], signed=spec.activation_signed,
                    percentile=spec.activation_percentile,
                )
                activation = "relu"
            else:
                output = _format(self.calibration_trace["logits"], spec.logit_bits,
                                 spec.logit_frac_bits, percentile=spec.logit_percentile)
                activation = "linear"

            layers.append(prepare_layer(
                weight, bias, incoming, weights, output, bias_bits=bias_bits[index],
                accumulator_bits=acc_bits[index], activation=activation, n_mult=mults[index],
                product_bits=products[index],
            ))
            incoming = output
        hardware = estimate_integer_hardware(inputs, layers)
        self._formats_by_id[spec.configuration_id] = _layer_formats(
            spec.configuration_id, inputs, layers, self.dimensions,
        )
        return inputs, layers, hardware

    def _evaluate_integer(self, spec, prepared, pixels, reference):
        input_format, layers, _ = prepared
        inputs, input_saturated = quantize_pixels(pixels, input_format, mode=spec.input_mode)
        result = infer_integer(inputs, input_format, layers, observe_partials=spec.observe_partials)
        numeric = {
            **layer_error(reference["input"], dequantize(inputs, input_format), "input"),
            "input_saturated": input_saturated,
            "input_saturated_fraction": _size_ratio(input_saturated, inputs.size),
            "layers": [],
        }
        for i, (layer, pre, output, diagnostic) in enumerate(
            zip(layers, result.preactivations, result.outputs, result.diagnostics, strict=True), 1,
        ):
            report = asdict(diagnostic)
            observed = dequantize(output, layer.output_format)
            post_key = "logits" if i == len(layers) else f"layer_{i}_post"
            pre_key = "logits" if i == len(layers) else f"layer_{i}_pre"
            numeric["layers"].append({
                "layer": i,
                **layer_error(self.weights[i - 1], dequantize(layer.weights, layer.weight_format), "weight"),
                **layer_error(self.biases[i - 1], dequantize(layer.bias, layer.bias_format), "bias"),
                **layer_error(reference[pre_key], dequantize(pre, layer.bias_format), "preactivation"),
                **layer_error(reference[post_key], observed, "activation"),
                "weight_saturated": layer.weight_saturated,
                "bias_saturated": layer.bias_saturated,
                "bias_required_bits": layer.bias_required_bits,
                "weight_saturated_fraction": _size_ratio(layer.weight_saturated, layer.weights.size),
                "bias_saturated_fraction": _size_ratio(layer.bias_saturated, layer.bias.size),
                "output_saturated_fraction": _size_ratio(report["output_saturated"], output.size),
                **report,
            })
        logits = dequantize(result.logits, layers[-1].output_format)
        numeric.update(layer_error(reference["logits"], logits, "logit"))
        validity = "ok" if result.valid else "integer_overflow_or_bias_saturation"
        return result.logits.argmax(axis=1), numeric, validity, inputs, result.logits

    def _store_metrics(self, configuration_id, study, labels, predictions, float_predictions,
                       numeric, hardware, validity, *, test=False):
        classification = classification_metrics(labels, predictions, float_predictions, self.dimensions[-1])
        metrics = {
            "classification": classification,
            "numeric": numeric,
            "hardware": hardware,
            "confusion_matrix": classification["confusion_matrix"],
            "valid": validity == "ok",
            "validity": validity,
        }
        rows = self.test_rows if test else self.validation_rows
        details = self.test_metrics if test else self.validation_metrics
        details[configuration_id] = metrics
        layer_reports = numeric["layers"]
        row = {
            "configuration_id": configuration_id,
            "study": study,
            "valid": metrics["valid"],
            "validity": validity,
            "selectable": study == "integer",
            **{key: value for key, value in classification.items()
               if key not in ("per_class", "confusion_matrix")},
            **{key: value for key, value in numeric.items() if key != "layers"},
            **{key: value for key, value in (hardware or {}).items() if key != "layers"},
        }
        for event in OVERFLOW_EVENTS:
            row[event] = sum(report.get(event, 0) for report in layer_reports)
        for event in ("weight_saturated", "bias_saturated", "output_saturated", "activation_saturated", "output_wrap"):
            row[event] = sum(report.get(event, 0) for report in layer_reports)
        rows.append(row)

    def _store_float(self, labels, reference, *, test=False):
        predictions = reference["logits"].argmax(axis=1)
        hardware = estimate_hardware(
            self.dimensions, [
                {"input_bits": 32, "weight_bits": 32, "bias_bits": 32,
                 "output_bits": 32, "accumulator_bits": 32}
                for _ in self.weights
            ], arithmetic="float",
        )
        zero_errors = {f"logit_{key}": 0.0 for key in ("mae", "mse", "max_abs_error")}
        self._store_metrics("E0", "float", labels, predictions, predictions,
                            {**zero_errors, "layers": []}, hardware, "ok", test=test)
        return predictions

    def _evaluate_legacy(self, configuration_id, pixels, labels, reference, float_predictions):
        params = prepare_legacy(self.weights, self.biases, configuration_id)
        result = infer_legacy(pixels, params)
        scale = 2.0 ** (-params.weight_frac_bits)
        input_scale = 2.0 ** (-params.input_frac_bits)
        legacy_bias_shift = LEGACY_BIAS_SHIFT if configuration_id == "E1" else params.input_frac_bits
        numeric = {
            **layer_error(reference["input"], result.input_codes * input_scale, "input"),
            "input_saturated": result.input_saturated,
            "input_saturated_fraction": _size_ratio(result.input_saturated, result.input_codes.size),
            "layers": [],
        }
        hardware_layers = []
        for i, ((weights, bias), pre, output, diagnostic) in enumerate(
            zip(params.layers, result.preactivations, result.outputs, result.diagnostics, strict=True), 1,
        ):
            final = i == len(params.layers)
            pre_key = "logits" if final else f"layer_{i}_pre"
            post_key = "logits" if final else f"layer_{i}_post"
            bias_signed = bias.view(np.int32)
            adder_bias = bias if configuration_id == "E1" else bias_signed
            adder_scale = scale * input_scale * (1 << legacy_bias_shift)
            numeric["layers"].append({
                "layer": i,
                **layer_error(self.weights[i - 1], weights * scale, "weight"),
                **layer_error(self.biases[i - 1], bias_signed * scale, "bias"),
                **layer_error(self.biases[i - 1], adder_bias * adder_scale, "adder_bias"),
                **layer_error(reference[pre_key], pre * scale * input_scale, "preactivation"),
                **layer_error(reference[post_key], output * input_scale, "activation"),
                "weight_saturated": params.weight_saturated[i - 1],
                "bias_saturated": params.bias_saturated[i - 1],
                "weight_saturated_fraction": _size_ratio(params.weight_saturated[i - 1], weights.size),
                "bias_saturated_fraction": _size_ratio(params.bias_saturated[i - 1], bias.size),
                "output_saturated_fraction": 0.0,
                "output_wrap_fraction": _size_ratio(diagnostic.output_wrap, output.size),
                **asdict(diagnostic),
            })
            hardware_layers.append({
                "configuration_id": configuration_id, "layer": i,
                "input_bits": 32, "input_signed": True, "input_frac_bits": params.input_frac_bits,
                "weight_bits": 32, "weight_signed": True, "weight_frac_bits": params.weight_frac_bits,
                "bias_bits": 32, "bias_signed": True, "bias_frac_bits": params.weight_frac_bits,
                "output_bits": 32, "output_signed": True, "output_frac_bits": params.input_frac_bits,
                "accumulator_bits": 64, "product_bits": 64, "n_mult": 1,
                "activation": "linear" if final else "relu", "legacy_bias_shift": legacy_bias_shift,
                "legacy_bias_extension": "zero" if configuration_id == "E1" else "sign",
                "legacy_output_policy": "arithmetic_shift_then_signed_wrap",
            })
        self._formats_by_id[configuration_id] = hardware_layers
        numeric.update(layer_error(reference["logits"], result.logits * input_scale, "logit"))
        wrapped = any(
            any(report[event] for event in OVERFLOW_EVENTS) or report["output_wrap"]
            for report in numeric["layers"]
        )
        validity = "legacy_wrap_observed" if wrapped else "ok"
        hardware = estimate_hardware(self.dimensions, hardware_layers)
        self._store_metrics(configuration_id, "legacy", labels, result.logits.argmax(axis=1),
                            float_predictions, numeric, hardware, validity)

    def _sensitivity_trials(self, pixels, labels, reference, float_predictions):
        config = self.config
        sensitivity = config.sensitivity

        def score(name, study, *, parameter_errors=None, counts=None,
                  activation_formats=None, input_settings=None, **transforms):
            trace = float_trace(self.model, pixels, batch_size=config.batch_size, **transforms)
            counts = {} if counts is None else counts
            layers = []
            for i in range(1, len(self.weights) + 1):
                final = i == len(self.weights)
                pre = "logits" if final else f"layer_{i}_pre"
                post = "logits" if final else f"layer_{i}_post"
                saturated = counts.get(post, 0)
                fmt = (activation_formats or {}).get(post)
                layers.append({
                    "layer": i,
                    **({} if parameter_errors is None else parameter_errors[i - 1]),
                    **({"activation_bits": fmt.bits, "activation_frac_bits": fmt.frac_bits}
                       if fmt is not None else {}),
                    **layer_error(reference[pre], trace[pre], "preactivation"),
                    **layer_error(reference[post], trace[post], "activation"),
                    "output_saturated": saturated,
                    "activation_saturated": 0 if final else saturated,
                    "output_saturated_fraction": _size_ratio(saturated, trace[post].size),
                })
            numeric = {
                **layer_error(reference["input"], trace["input"], "input"),
                **layer_error(reference["logits"], trace["logits"], "logit"),
                "input_saturated": counts.get("input", 0),
                "input_saturated_fraction": _size_ratio(counts.get("input", 0), trace["input"].size),
                **(input_settings or {}),
                "layers": layers,
            }
            self._store_metrics(name, study, labels, trace["logits"].argmax(axis=1),
                                float_predictions, numeric, None, "ok")

        for bits in sensitivity.weight_bits:
            overrides, errors = [], []
            for weight in self.weights:
                fmt = choose_format(weight, bits)
                codes, saturated = quantize(weight, fmt)
                restored = dequantize(codes, fmt).astype(np.float32)
                overrides.append(restored)
                errors.append({
                    **layer_error(weight, restored, "weight"),
                    "weight_bits": fmt.bits, "weight_frac_bits": fmt.frac_bits,
                    "weight_saturated": saturated,
                    "weight_saturated_fraction": _size_ratio(saturated, codes.size),
                })
            score(f"W_only_{bits}", "weights_only", parameter_errors=errors, weight_overrides=overrides)

        for bits in sensitivity.activation_bits:
            formats = {
                key: choose_format(values, bits)
                for key, values in self.calibration_trace.items() if key.endswith("_post")
            }
            counts = {}

            def transform(key, values):
                if key not in formats:
                    return values
                fmt = formats[key]
                codes, saturated = quantize(values, fmt)
                counts[key] = counts.get(key, 0) + saturated
                return dequantize(codes, fmt)

            score(f"A_only_{bits}", "activations_only", counts=counts,
                  activation_formats=formats, activation_transform=transform)

        polarities = (False, True) if sensitivity.include_signed_input else (False,)
        for mode in sensitivity.input_modes:
            for bits in sensitivity.input_bits:
                for signed in polarities:
                    fmt = _input_format(self._calibration_pixels, bits, signed, mode)
                    counts = {}

                    def transform_input(raw):
                        codes, saturated = quantize_pixels(raw, fmt, mode=mode)
                        counts["input"] = counts.get("input", 0) + saturated
                        return dequantize(codes, fmt)

                    sign = "signed" if signed else "unsigned"
                    score(f"Input_only_{bits}_{sign}_{mode}", "input_only", counts=counts,
                          input_settings={"input_bits": fmt.bits, "input_frac_bits": fmt.frac_bits,
                                          "input_signed": signed, "input_mode": mode},
                          input_transform=transform_input)

        if "divide_256" in sensitivity.input_modes:
            score("Input_only_div256_float", "input_only",
                  input_settings={"input_bits": 32, "input_mode": "divide_256"},
                  input_transform=lambda raw: raw.astype(np.float32) / np.float32(256))

    def sweep(self):
        self._require("prepared")
        config = self.config
        self.validation_rows.clear()
        self.validation_metrics.clear()
        self._integer_candidates.clear()
        self._formats_by_id.clear()
        pixels, labels = self._validation_pixels, self._validation_labels
        reference = float_trace(self.model, pixels, batch_size=config.batch_size)
        float_predictions = self._store_float(labels, reference)
        for configuration_id in BASELINE_IDS[1:]:
            self._evaluate_legacy(configuration_id, pixels, labels, reference, float_predictions)

        trials = list(config.matrix)
        for spec in trials:
            name = spec.configuration_id
            try:
                prepared = self._prepare_integer(spec)
                predicted, numeric, validity, _, _ = self._evaluate_integer(spec, prepared, pixels, reference)
            except (TypeError, ValueError, OverflowError) as error:
                self.validation_rows.append({
                    "configuration_id": name, "study": "integer", "valid": False,
                    "selectable": False, "validity": f"{type(error).__name__}: {error}",
                })
                continue
            self._integer_candidates[name] = (spec, prepared)
            self._store_metrics(name, "integer", labels, predicted, float_predictions,
                                numeric, prepared[2], validity)
            if config.run_acc32 and validity == "ok" and not name.endswith("_acc32"):
                *_, hardware = prepared
                if (
                    any(layer.accumulator_bits > 32 for layer in prepared[1])
                    and hardware["max_required_accumulator_range_bits"] <= 32
                ):
                    trials.append(replace(spec, configuration_id=f"{name}_acc32", accumulator_bits=32))
        if config.run_sensitivity:
            self._sensitivity_trials(pixels, labels, reference, float_predictions)
        self.format_rows = [row for formats in self._formats_by_id.values() for row in formats]
        write_csv(self.run_dir / "layer_formats.csv", self.format_rows)
        write_csv(self.run_dir / "validation_sweep.csv", self.validation_rows)
        write_json(self.run_dir / "validation_metrics.json", self.validation_metrics)
        self._stage = "swept"
        return self

    def select(self):
        self._require("swept")
        result = select_configurations(
            self.validation_rows, self.validation_rows[0]["accuracy"],
            self.config.max_accuracy_drop_pp, tie_break=self.config.tie_break,
        )
        self.eligible_ids = result.eligible_ids
        self.recommendations = result.recommendations
        self.pareto_rows = result.pareto
        write_csv(self.run_dir / "pareto_front.csv", self.pareto_rows,
                  fields=list(dict.fromkeys(
                      key for row in self.pareto_rows or self.validation_rows for key in row
                  )))
        write_json(self.run_dir / "selection.json", {
            "split": "validation", "float_accuracy": self.validation_rows[0]["accuracy"],
            "max_accuracy_drop_pp": self.config.max_accuracy_drop_pp,
            "eligible_ids": self.eligible_ids, "recommendations": self.recommendations,
            "pareto_ids": [row["configuration_id"] for row in self.pareto_rows],
            "status": "ok" if self.recommendations else "no_eligible_configuration",
            "tie_break": self.config.tie_break,
        })
        self._stage = "selected"
        return self

    def _export_candidate(self, path, spec, prepared, inputs, logits, labels, validity, *, split="test"):
        path.mkdir()
        mem_dir = path / "mem"
        mem_dir.mkdir()
        name = spec.configuration_id
        input_format, layers, hardware = prepared
        basename = f"mlp_{self.config.topology_id}_{name}"
        records = []
        arrays = {
            "input_codes": inputs, "logits": logits, "labels": labels,
            "image_index": np.arange(labels.size, dtype=np.int64),
        }
        for record, layer in zip(self._formats_by_id[name], layers, strict=True):
            i = record["layer"]
            weight_file = f"{basename}_H{i}W.mem"
            bias_file = f"{basename}_H{i}B.mem"
            write_hex_words(mem_dir / weight_file, layer.weights, layer.weight_format.bits,
                            signed=layer.weight_format.signed)
            write_hex_words(mem_dir / bias_file, layer.bias, layer.bias_format.bits,
                            signed=layer.bias_format.signed)
            records.append({
                **record, "weight_file": f"mem/{weight_file}", "bias_file": f"mem/{bias_file}",
            })
            arrays[f"layer_{i}_weights"] = layer.weights
            arrays[f"layer_{i}_bias"] = layer.bias
        write_json(path / "quantization.json", {
            "configuration_id": name, "topology_id": self.config.topology_id,
            "topology": self.dimensions, "quantization_method": "symmetric_power_of_two",
            "rounding": "nearest_even", "overflow_policy": "flag_and_disqualify",
            "requantization_policy": "saturate", "validation_status": "ok",
            "test_status": validity if split == "test" else None,
            "reference_split": split,
            "reference_vector_status": (
                "valid" if validity == "ok" else "diagnostic_only_accumulator_or_bias_overflow"
            ),
            "input_bits": input_format.bits, "input_signed": input_format.signed,
            "input_frac_bits": input_format.frac_bits, "input_mode": spec.input_mode,
            "logit_bits": layers[-1].output_format.bits,
            "logit_frac_bits": layers[-1].output_format.frac_bits,
            "memory_encoding": "hexadecimal, two's complement when signed, C/row-major (outputs, inputs)",
            "weights_saturation_policy": "clip to weight_qmin and weight_qmax",
            "bias_alignment": "bias_frac_bits equals input_frac_bits + weight_frac_bits",
            "relu_before_requantization": True, "classes": self.dimensions[-1],
            "prediction_rule": "argmax, first index on ties",
            "specification": asdict(spec), "layers": records, "hardware": hardware,
            "rtl_directly_compatible": (validity == "ok" and input_format.bits <= 32
                                        and layers[-1].output_format.bits <= 32),
        })
        if validity == "ok" and max(input_format.bits, layers[-1].output_format.bits) <= 32:
            sim = path / "sim"
            sim.mkdir()
            for filename, codes in (("inputs", inputs), ("expected", logits)):
                # AXI carries one code per word, sign-extended for signed logits.
                frames = codes[:2] if len(codes) >= 2 else np.repeat(codes, 2, axis=0)
                write_hex_words(sim / f"{filename}.mem", frames.astype(np.uint32), 32,
                                signed=False)
        np.savez_compressed(path / "quantized_reference.npz", **arrays)

    def _export_legacy(self, directory):
        for name in BASELINE_IDS[1:]:
            mem = directory / name / "mem"
            mem.mkdir(parents=True)
            params = prepare_legacy(self.weights, self.biases, name)
            (mem / WEIGHT_FORMAT_FILE).write_text(params.weight_format + "\n", encoding="ascii")
            for i, (weights, bias) in enumerate(params.layers, 1):
                prefix = f"mlp_{self.config.topology_id}_H{i}"
                write_hex_words(mem / f"{prefix}W.mem", weights, 32)
                write_hex_words(mem / f"{prefix}B.mem", bias, 32, signed=False)

    def test_and_export(self):
        self._require("selected")
        config = self.config
        pixels, labels = load_mnist(self.data_dir, train=False, download=config.download)
        if self.split_sizes == OFFICIAL_SPLIT and len(labels) != 10_000:
            raise ValueError("official MNIST test data must contain exactly 10,000 samples")
        reference = float_trace(self.model, pixels, batch_size=config.batch_size)
        self.test_rows.clear()
        self.test_metrics.clear()
        predictions = {"E0": self._store_float(labels, reference, test=True)}
        raw_logits = {}
        chosen = list(dict.fromkeys(self.recommendations.values()))
        with TemporaryDirectory(prefix=".test-", dir=self.run_dir) as stage:
            staging = Path(stage)
            self._export_legacy(staging / "legacy_configurations")
            selected = staging / "selected_configurations"
            selected.mkdir()
            for name in chosen:
                spec, prepared = self._integer_candidates[name]
                pred, numeric, validity, input_codes, logits = self._evaluate_integer(
                    spec, prepared, pixels, reference,
                )
                self._store_metrics(name, "integer", labels, pred, predictions["E0"],
                                    numeric, prepared[2], validity, test=True)
                predictions[name], raw_logits[name] = pred, logits
                self._export_candidate(selected / name, spec, prepared, input_codes, logits,
                                       labels, validity)
            # Preserve validation-only model selection. Other deployable rows
            # get two validation vectors and never consume official test images.
            validation = staging / "validation_configurations"
            validation.mkdir()
            for row in self.validation_rows:
                name = row["configuration_id"]
                if row["study"] != "integer" or not row["valid"] or name in chosen:
                    continue
                spec, prepared = self._integer_candidates[name]
                input_format, layers, _ = prepared
                codes, _ = quantize_pixels(self._validation_pixels[:2], input_format,
                                           mode=spec.input_mode)
                logits = infer_integer(codes, input_format, layers).logits
                self._export_candidate(validation / name, spec, prepared, codes, logits,
                                       self._validation_labels[:2], "ok", split="validation")
            write_csv(staging / "test_summary.csv", self.test_rows)
            write_json(staging / "test_metrics.json", self.test_metrics)
            write_csv(staging / "predictions.csv", _prediction_rows(labels, predictions, raw_logits))
            for path in staging.iterdir():
                path.replace(self.run_dir / path.name)
        self.refresh_hashes()
        self._stage = "finished"
        return self

    def refresh_hashes(self):
        if self.run_dir is None:
            raise RuntimeError("Prepare a run before hashing exported files")
        return refresh_manifest(self.run_dir)
