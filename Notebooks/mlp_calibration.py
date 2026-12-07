"""Reproducible MNIST splits, Float32 references and PTQ calibration statistics."""

from hashlib import file_digest, sha256
from operator import index
from pathlib import Path
import warnings

import numpy as np

from mlp_fixed_point import WEIGHT_FRACTION_BITS
from mlp_quantization import FixedFormat, dequantize, effective_signed_bits, quantize


SPLIT_NAMES = ("train", "calibration", "validation")
SPLIT_SIZES = (50_000, 5_000, 5_000)
NORMALIZATION = "divide_255"
CHECKPOINT_SCHEMA = 1


def stratified_split(labels, seed=42, sizes=SPLIT_SIZES):
    """Allocate exact split sizes by class, breaking quota ties by label order."""
    labels = np.asarray(labels)
    sizes = tuple(map(index, sizes))
    if labels.ndim != 1 or labels.dtype.kind not in "iu":
        raise ValueError("labels must be a one-dimensional integer array")
    if len(sizes) != len(SPLIT_NAMES) or min(sizes) <= 0 or sum(sizes) != labels.size:
        raise ValueError("three positive split sizes must sum to the number of labels")

    rng = np.random.Generator(np.random.PCG64(seed))
    _, class_ids = np.unique(labels, return_inverse=True)
    groups = [rng.permutation(np.flatnonzero(class_ids == i)) for i in np.unique(class_ids)]
    remaining = np.array([len(group) for group in groups], dtype=np.int64)
    offsets = np.zeros_like(remaining)
    result = {}
    for name, size in zip(SPLIT_NAMES, sizes, strict=True):
        quotas, remainders = np.divmod(remaining * size, remaining.sum())
        unallocated = size - quotas.sum()
        quotas[np.argsort(-remainders, kind="stable")[:unallocated]] += 1
        next_offsets = offsets + quotas
        selected = np.concatenate([
            group[start:end]
            for group, start, end in zip(groups, offsets, next_offsets, strict=True)
        ])
        result[name] = rng.permutation(selected).astype(np.int64, copy=False)
        remaining -= quotas
        offsets = next_offsets
    return result


def split_fingerprint(indices):
    """Hash ordered indices stored as consecutive little-endian signed 64-bit values."""
    return sha256(np.asarray(indices, dtype="<i8").tobytes(order="C")).hexdigest()


def load_mnist(data_dir, *, train, download=True):
    """Load one official split as row-major raw pixels and labels in original order."""
    from torchvision.datasets import MNIST

    dataset = MNIST(Path(data_dir).expanduser(), train=train, download=download)
    pixels = dataset.data.numpy().reshape(len(dataset), -1)
    labels = dataset.targets.numpy()
    expected_count = 60_000 if train else 10_000
    if pixels.shape != (expected_count, 784) or labels.shape != (expected_count,):
        raise ValueError("unexpected official MNIST dimensions")
    return pixels, labels


def _raw_pixels(pixels, input_size):
    pixels = np.asarray(pixels)
    if pixels.ndim < 2 or not pixels.size or np.prod(pixels.shape[1:]) != input_size:
        raise ValueError(f"expected a nonempty batch with {input_size} pixels per image")
    if pixels.dtype.kind not in "iu" or pixels.min() < 0 or pixels.max() > 255:
        raise ValueError("pixels must be raw integers between 0 and 255")
    return np.ascontiguousarray(pixels.reshape(len(pixels), input_size), dtype=np.uint8)


def _make_model(dimensions, seed):
    import torch
    from torch import nn

    with torch.random.fork_rng(devices=[]):
        torch.random.default_generator.manual_seed(seed)
        layers = [nn.Flatten()]
        for layer, (inputs, outputs) in enumerate(zip(dimensions, dimensions[1:]), 1):
            layers.append(nn.Linear(inputs, outputs, dtype=torch.float32))
            if layer < len(dimensions) - 1:
                layers.append(nn.ReLU())
    return nn.Sequential(*layers)


def _state_for_model(state, model):
    from collections.abc import Mapping
    import torch

    reference = model.state_dict()
    if (not isinstance(state, Mapping) or len(state) != len(reference)
            or any(not isinstance(name, str) for name in state)):
        raise ValueError("checkpoint must contain only the topology's Linear weights and biases")
    if set(state) != set(reference):
        # Support a state_dict from the historical notebook's fc1, fc2, ... model.
        prefixes = [name.removesuffix(".weight") for name in state if name.endswith(".weight")]
        keys = [f"{prefix}.{kind}" for prefix in prefixes for kind in ("weight", "bias")]
        if set(keys) != set(state):
            raise ValueError("checkpoint Linear layers require both a weight and a bias")
        state = dict(zip(reference, (state[key] for key in keys), strict=True))
    for name, value in reference.items():
        tensor = state[name]
        if (not isinstance(tensor, torch.Tensor) or tensor.dtype != torch.float32
                or tensor.shape != value.shape or not torch.isfinite(tensor).all()):
            raise ValueError(f"checkpoint tensor {name} must be finite Float32 with shape {tuple(value.shape)}")
    return state


def prepare_float_model(
    dimensions, train_pixels=None, train_labels=None, *, checkpoint_path,
    load_checkpoint=None, epochs=15, learning_rate=1e-3, batch_size=64, seed=42,
    device="cpu", split_digest=None, verbose=True,
):
    """Train once or load an FP32 state_dict, then save the reference before PTQ.

    Checkpoint metadata is available as ``model.ptq_metadata``. Bare state_dicts
    have no dataset provenance and are marked unverified.
    """
    import torch
    from torch import nn
    from torch.utils.data import DataLoader, TensorDataset

    dimensions = tuple(map(index, dimensions))
    if len(dimensions) < 2 or min(dimensions) <= 0:
        raise ValueError("dimensions must include positive input and output sizes")
    target = Path(checkpoint_path).expanduser()
    if target.exists():
        raise FileExistsError(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    model = _make_model(dimensions, seed)

    if load_checkpoint is None:
        epochs, batch_size = index(epochs), index(batch_size)
        if epochs < 1 or batch_size < 1 or not np.isfinite(learning_rate) or learning_rate <= 0:
            raise ValueError("training requires positive epochs, batch size and learning rate")
        pixels = _raw_pixels(train_pixels, dimensions[0])
        labels = np.asarray(train_labels)
        if (labels.shape != (len(pixels),) or labels.dtype.kind not in "iu"
                or labels.min() < 0 or labels.max() >= dimensions[-1]):
            raise ValueError("expected one integer class label per training image")
        batches = DataLoader(
            TensorDataset(torch.from_numpy(pixels), torch.tensor(labels, dtype=torch.int64)),
            batch_size=batch_size, shuffle=True, generator=torch.Generator().manual_seed(seed),
        )
        model.to(device).train()
        criterion = nn.CrossEntropyLoss()
        optimizer = torch.optim.Adam(model.parameters(), lr=learning_rate)
        history = []
        for epoch in range(1, epochs + 1):
            total_loss = 0.0
            correct = 0
            for raw, labels_batch in batches:
                inputs = raw.to(device=device, dtype=torch.float32).div_(255)
                labels_batch = labels_batch.to(device)
                optimizer.zero_grad()
                logits = model(inputs)
                loss = criterion(logits, labels_batch)
                loss.backward()
                optimizer.step()
                total_loss += loss.item() * len(labels_batch)
                correct += logits.detach().argmax(dim=1).eq(labels_batch).sum().item()
            row = {"epoch": epoch, "loss": total_loss / len(pixels), "accuracy": correct / len(pixels)}
            history.append(row)
            if verbose:
                print(f"Época {epoch}/{epochs} | perda {row['loss']:.4f} | acurácia {row['accuracy']:.2%}", flush=True)
        training = {
            "epochs": epochs, "learning_rate": float(learning_rate), "batch_size": batch_size,
            "seed": int(seed), "device": str(device), "torch_version": str(torch.__version__),
        }
        recorded_split = split_digest
        source = None
        source_sha256 = None
    else:
        source = Path(load_checkpoint).expanduser().resolve()
        with source.open("rb") as stream:
            source_sha256 = file_digest(stream, "sha256").hexdigest()
            stream.seek(0)
            payload = torch.load(stream, map_location="cpu", weights_only=True)
        if not isinstance(payload, dict):
            raise ValueError("expected a state_dict or a structured PyTorch checkpoint")
        metadata = payload if "state_dict" in payload or "model_state_dict" in payload else {}
        if metadata.get("dimensions") is not None and tuple(metadata["dimensions"]) != dimensions:
            raise ValueError("checkpoint dimensions do not match the selected topology")
        if metadata.get("normalization", NORMALIZATION) != NORMALIZATION:
            raise ValueError("checkpoint preprocessing must divide raw pixels by 255")
        recorded_split = metadata.get("training_split_sha256")
        if recorded_split is not None and split_digest is not None and recorded_split != split_digest:
            raise ValueError("checkpoint training indices do not match the experimental split")
        if recorded_split is None:
            warnings.warn(
                "Checkpoint sem índices verificáveis. Confirme que o treino não usou as imagens "
                "reservadas para calibração, validação ou teste antes de interpretar os resultados.",
                stacklevel=2,
            )
        state = metadata.get("state_dict", metadata.get("model_state_dict", payload))
        model.load_state_dict(_state_for_model(state, model), strict=True)
        history = metadata.get("training_history", [])
        training = metadata.get("training")

    model.eval().cpu()
    state = _state_for_model(model.state_dict(), model)
    metadata = {
        "schema_version": CHECKPOINT_SCHEMA,
        "dimensions": list(dimensions),
        "normalization": NORMALIZATION,
        "training_split_sha256": recorded_split,
        "split_verified": recorded_split is not None and recorded_split == split_digest,
        "training": training,
        "training_history": history,
    }
    stream = target.open("xb")
    try:
        with stream:
            torch.save({**metadata, "state_dict": state}, stream)
    except Exception:
        target.unlink(missing_ok=True)
        raise
    model.ptq_metadata = {
        **metadata,
        "source_checkpoint": str(source) if source else None,
        "source_checkpoint_sha256": source_sha256,
    }
    return model.to(device), history


def _linear_layers(model):
    from torch import nn

    return [layer for layer in model if isinstance(layer, nn.Linear)]


def model_parameters(model):
    """Extract independent row-major copies of the original Float32 parameters."""
    layers = _linear_layers(model)
    return (
        tuple(layer.weight.detach().cpu().numpy().copy() for layer in layers),
        tuple(layer.bias.detach().cpu().numpy().copy() for layer in layers),
    )


def float_trace(
    model, pixels, *, batch_size=256, weight_overrides=None,
    activation_transform=None, input_transform=None,
):
    """Return Float32 inputs, hidden pre/post-ReLU tensors and logits in sample order.

    Sensitivity studies may substitute dequantized weights or apply transformations
    to ``(tensor_name, numpy_values)`` after ReLU and at the logit output. The
    optional input transform receives raw uint8 pixels and returns Float32 values.
    """
    import torch
    from torch.nn import functional

    layers = _linear_layers(model)
    raw_pixels = _raw_pixels(pixels, layers[0].in_features)
    batch_size = index(batch_size)
    if batch_size < 1:
        raise ValueError("batch size must be positive")
    device = layers[0].weight.device
    if weight_overrides is None:
        weights = [layer.weight for layer in layers]
    else:
        weights = [torch.as_tensor(weight, device=device, dtype=torch.float32) for weight in weight_overrides]
        if len(weights) != len(layers) or any(
            weight.shape != layer.weight.shape for weight, layer in zip(weights, layers, strict=True)
        ):
            raise ValueError("weight override dimensions must match all Linear layers")

    trace = {"input": np.empty(raw_pixels.shape, dtype=np.float32)}
    for layer_number, layer in enumerate(layers[:-1], 1):
        for stage in ("pre", "post"):
            trace[f"layer_{layer_number}_{stage}"] = np.empty((len(raw_pixels), layer.out_features), dtype=np.float32)
    trace["logits"] = np.empty((len(raw_pixels), layers[-1].out_features), dtype=np.float32)

    def transformed_tensor(values, expected_shape):
        values = np.asarray(values, dtype=np.float32)
        if values.shape != expected_shape or not np.isfinite(values).all():
            raise ValueError("transformation must return finite Float32 values of the same shape")
        return torch.tensor(values, device=device)

    with torch.inference_mode():
        for start in range(0, len(raw_pixels), batch_size):
            section = slice(start, start + batch_size)
            raw = raw_pixels[section]
            if input_transform is None:
                outputs = torch.from_numpy(raw).to(device=device, dtype=torch.float32).div_(255)
            else:
                outputs = transformed_tensor(input_transform(raw), raw.shape)
            trace["input"][section] = outputs.cpu().numpy()
            for layer_number, (layer, weight) in enumerate(zip(layers, weights, strict=True), 1):
                outputs = functional.linear(outputs, weight, layer.bias)
                key = "logits"
                if layer_number < len(layers):
                    trace[f"layer_{layer_number}_pre"][section] = outputs.cpu().numpy()
                    outputs = functional.relu(outputs)
                    key = f"layer_{layer_number}_post"
                if activation_transform is not None:
                    array = outputs.cpu().numpy()
                    outputs = transformed_tensor(activation_transform(key, array), array.shape)
                trace[key][section] = outputs.cpu().numpy()
    return trace


def _tensor_statistics(values):
    array = np.asarray(values)
    if not np.isrealobj(array):
        raise ValueError("statistics require real values")
    array = array.astype(np.float64, copy=False)
    if not array.size or not np.isfinite(array).all():
        raise ValueError("statistics require a nonempty, finite tensor")
    minimum, maximum = float(array.min()), float(array.max())
    absolute = np.abs(array)
    max_abs = float(absolute.max())
    p01, p05, p25, median, p75, p95, p99, p999 = np.percentile(array, (1, 5, 25, 50, 75, 95, 99, 99.9))
    abs_p99, abs_p999 = np.percentile(absolute, (99, 99.9))
    zero_count = array.size - int(np.count_nonzero(array))
    return {
        "count": array.size, "min": minimum, "max": maximum,
        "observed_range": maximum - minimum,
        "mean": float(array.mean()), "median": float(median), "std": float(array.std()),
        "max_abs": max_abs, "p01": float(p01), "p05": float(p05), "p25": float(p25),
        "p75": float(p75), "p95": float(p95), "p99": float(p99), "p999": float(p999),
        "abs_p99": float(abs_p99), "abs_p999": float(abs_p999),
        "max_abs_to_p999_ratio": max_abs / float(abs_p999) if abs_p999 else None,
        "zero_count": zero_count, "zero_fraction": zero_count / array.size,
    }


def parameter_statistics(weights, biases):
    """Describe parameters and quantify representational error in each legacy format."""
    rows = []
    for layer, (weight, bias) in enumerate(zip(weights, biases, strict=True), 1):
        for name, values in (("weight", weight), ("bias", bias)):
            row = {"layer": layer, "tensor": name, **_tensor_statistics(values)}
            for label, frac_bits in WEIGHT_FRACTION_BITS.items():
                prefix = label.lower().replace(".", "_")
                fmt = FixedFormat(32, frac_bits, symmetric=False)
                integers, saturation_count = quantize(values, fmt)
                error = np.abs(dequantize(integers, fmt) - values)
                row.update({
                    f"{prefix}_nominal_bits": fmt.bits,
                    f"{prefix}_effective_bits": effective_signed_bits(integers),
                    f"{prefix}_resolution": fmt.step,
                    f"{prefix}_range_min": fmt.qmin * fmt.step,
                    f"{prefix}_range_max": fmt.qmax * fmt.step,
                    f"{prefix}_mae": float(error.mean()),
                    f"{prefix}_mse": float(np.square(error).mean()),
                    f"{prefix}_max_error": float(error.max()),
                    f"{prefix}_saturation_count": saturation_count,
                    f"{prefix}_saturation_fraction": saturation_count / error.size,
                })
            rows.append(row)
    return rows


def activation_statistics(trace):
    """Describe the calibrated input, hidden pre/post-ReLU tensors and logits."""
    return [{"tensor": name, **_tensor_statistics(values)} for name, values in trace.items()]
