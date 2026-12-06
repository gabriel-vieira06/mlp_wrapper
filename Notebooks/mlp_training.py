"""Train an MNIST topology, export its memories, and benchmark it against the RTL."""

import csv
import hashlib
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory

import numpy as np
import pandas as pd
from sklearn.metrics import classification_report, confusion_matrix
import torch
from torch import nn
from torch.utils.data import DataLoader
from torchvision import datasets, transforms

from mlp_fixed_point import (
    BATCH_COUNT, CLASSES, IMAGES_PER_BATCH, SCALE, WEIGHT_FORMAT_FILE,
    export_memories, load_memories, load_test_batch, read_weight_format, rtl_logits,
)


PRESETS_DIR = Path(__file__).resolve().parents[1] / "Vivado/topologies"
TEST_DIR = PRESETS_DIR / "test_data/mnist_batches"
DIGITS = list(range(CLASSES))
BATCH_IDS = range(BATCH_COUNT)


def _train(widths, data_dir, epochs, learning_rate, batch_size, seed):
    torch.manual_seed(seed)
    network_layers = [nn.Flatten()]
    for index, (inputs, outputs) in enumerate(zip(widths, widths[1:])):
        network_layers.append(nn.Linear(inputs, outputs))
        if index < len(widths) - 2:
            network_layers.append(nn.ReLU())
    model = nn.Sequential(*network_layers)

    dataset = datasets.MNIST(
        root=str(data_dir), train=True, download=True, transform=transforms.ToTensor()
    )
    batches = DataLoader(
        dataset, batch_size=batch_size, shuffle=True,
        generator=torch.Generator().manual_seed(seed),
    )
    criterion = nn.CrossEntropyLoss()
    optimizer = torch.optim.Adam(model.parameters(), lr=learning_rate)
    losses = []
    model.train()
    for epoch in range(epochs):
        total_loss = 0.0
        for pixels, labels in batches:
            optimizer.zero_grad()
            loss = criterion(model(pixels), labels)
            loss.backward()
            optimizer.step()
            total_loss += loss.item() * len(labels)
        mean_loss = total_loss / len(dataset)
        losses.append(mean_loss)
        print(f"Época {epoch + 1}/{epochs} | perda média de treino {mean_loss:.4f}", flush=True)
    return model.eval(), losses


def _score_metrics(labels, predictions, batch_ids):
    scores = classification_report(
        labels, predictions, labels=DIGITS, output_dict=True, zero_division=0
    )
    matches = labels == predictions
    per_batch = []
    for batch in BATCH_IDS:
        batch_matches = matches[batch_ids == batch]
        per_batch.append({
            "batch": batch,
            "samples": len(batch_matches),
            "correct": int(batch_matches.sum()),
            "accuracy": float(batch_matches.mean()),
        })
    return {
        "accuracy": float(matches.mean()),
        "macro_f1": float(scores["macro avg"]["f1-score"]),
        "weighted_f1": float(scores["weighted avg"]["f1-score"]),
        "per_class": [
            {
                "digit": digit,
                "precision": float(scores[str(digit)]["precision"]),
                "recall": float(scores[str(digit)]["recall"]),
                "f1": float(scores[str(digit)]["f1-score"]),
                "support": int(scores[str(digit)]["support"]),
            }
            for digit in DIGITS
        ],
        "confusion_matrix": confusion_matrix(labels, predictions, labels=DIGITS).tolist(),
        "per_batch": per_batch,
    }


def _file_record(path):
    return {"filename": path.name, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}


@torch.inference_mode()
def _evaluate(model, layers, predictions_path, weight_format):
    true_batches = []
    batch_ids = []
    rtl_predictions = []
    float_predictions = []
    test_files = []

    with predictions_path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow([
            "image_index", "batch", "label", "float_prediction", "rtl_prediction",
            *(f"rtl_score_{digit}" for digit in DIGITS),
        ])

        for batch in BATCH_IDS:
            pixels, labels = load_test_batch(TEST_DIR, batch)
            scores = rtl_logits(pixels, layers, weight_format=weight_format)
            predicted_rtl = scores.argmax(axis=1)
            if model is not None:
                float_inputs = torch.from_numpy(pixels.astype(np.float32) / np.float32(SCALE))
                predicted_float = model(float_inputs).argmax(dim=1).numpy()
                float_predictions.append(predicted_float)
            else:
                predicted_float = [None] * len(labels)

            true_batches.append(labels)
            rtl_predictions.append(predicted_rtl)
            batch_ids.append(np.full(len(labels), batch))
            test_files.extend(
                _file_record(TEST_DIR / f"test_{kind}_{batch:02d}.mem")
                for kind in ("samples", "labels")
            )

            for idx, (label, cpu, rtl, raw) in enumerate(
                zip(labels, predicted_float, predicted_rtl, scores, strict=True)
            ):
                writer.writerow([batch * IMAGES_PER_BATCH + idx, batch, label, cpu, rtl, *raw])
            print(f"Lote {batch:02d} avaliado | {len(labels)} imagens", flush=True)

    labels = np.concatenate(true_batches)
    batch_ids = np.concatenate(batch_ids)
    predicted_rtl = np.concatenate(rtl_predictions)
    modes = {"rtl": _score_metrics(labels, predicted_rtl, batch_ids)}
    agreement = None
    if model is not None:
        predicted_float = np.concatenate(float_predictions)
        modes["float"] = _score_metrics(labels, predicted_float, batch_ids)
        agreement = float((predicted_float == predicted_rtl).mean())
    return modes, agreement, test_files


def run_experiment(
    preset, output_dir, data_dir, *, epochs=15, learning_rate=1e-3,
    batch_size=64, seed=42, existing_memories=None,
):
    """Evaluate every committed test batch and publish results to a new folder."""
    configs = json.loads((PRESETS_DIR / "topologies.json").read_text())
    if preset not in configs:
        raise ValueError(f"Topologia desconhecida: {preset}. Opções: {', '.join(configs)}")
    config = configs[preset]
    widths = [config["input_size"], *config["hidden_sizes"], config["output_size"]]
    output_dir = Path(output_dir).expanduser().resolve()
    if output_dir.exists():
        raise FileExistsError(f"Escolha um novo diretório de saída: {output_dir}")

    if existing_memories is None:
        if epochs < 1 or batch_size < 1 or not np.isfinite(learning_rate) or learning_rate <= 0:
            raise ValueError("Épocas, tamanho do lote e taxa de aprendizado devem ser positivos.")
        model, losses = _train(
            widths, Path(data_dir).expanduser(), epochs, learning_rate, batch_size, seed
        )
        trained = {
            "seed": seed, "epochs": epochs, "learning_rate": learning_rate,
            "batch_size": batch_size, "training_loss": losses, "torch_version": str(torch.__version__),
        }
    else:
        existing_memories = Path(existing_memories).expanduser().resolve()
        model = trained = None

    output_dir.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".mlp-export-", dir=output_dir.parent) as work:
        run_dir = Path(work) / "run"
        mem_dir = run_dir / "mem"
        mem_dir.mkdir(parents=True)
        if model is not None:
            layers = [
                (layer.weight.detach().numpy(), layer.bias.detach().numpy())
                for layer in model if isinstance(layer, nn.Linear)
            ]
            export_memories(mem_dir, preset, layers)
        else:
            for layer in range(1, len(widths)):
                for kind in ("W", "B"):
                    name = f"mlp_{preset}_H{layer}{kind}.mem"
                    shutil.copyfile(existing_memories / name, mem_dir / name)
            marker = existing_memories / WEIGHT_FORMAT_FILE
            if marker.exists():
                shutil.copyfile(marker, mem_dir / WEIGHT_FORMAT_FILE)

        # Evaluate the exact words that Vivado will use from the export directory.
        weight_format = read_weight_format(mem_dir)
        fixed_layers = load_memories(mem_dir, preset, widths)
        modes, agreement, test_files = _evaluate(
            model, fixed_layers, run_dir / "predictions.csv", weight_format
        )
        report = {
            "preset": preset, "widths": widths, "output_dir": str(output_dir),
            "weight_format": weight_format,
            "training": trained, "exported_memories": [
                _file_record(path) for path in sorted(mem_dir.glob("*.mem"))
            ],
            "test_files": test_files, "modes": modes,
        }
        if agreement is not None:
            report["float_rtl_agreement"] = agreement
        (run_dir / "metrics.json").write_text(
            json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
        run_dir.rename(output_dir)

    print(f"Memórias e relatórios em {output_dir}", flush=True)
    return report


def display_results(report):
    """Show aggregate, per-class, per-batch and confusion statistics in Jupyter."""
    from IPython.display import display

    print(f"Formato dos pesos e vieses: {report['weight_format']}")
    names = {"float": "Ponto flutuante", "rtl": "Ponto fixo (RTL)"}
    summary = pd.DataFrame([
        {
            "Modelo": names[mode],
            "Acurácia": stats["accuracy"],
            "F1 macro": stats["macro_f1"],
            "F1 ponderado": stats["weighted_f1"],
        }
        for mode, stats in report["modes"].items()
    ]).set_index("Modelo")
    display(summary.style.format({"Acurácia": "{:.2%}", "F1 macro": "{:.4f}", "F1 ponderado": "{:.4f}"}))
    if "float_rtl_agreement" in report:
        print(f"Concordância das previsões float e RTL: {report['float_rtl_agreement']:.2%}")

    for mode, stats in report["modes"].items():
        print(names[mode])
        per_class = pd.DataFrame(stats["per_class"]).set_index("digit")
        per_class.index.name = "Dígito"
        per_class.columns = ["Precisão", "Recall", "F1-score", "Total"]
        display(per_class.style.format({"Precisão": "{:.4f}", "Recall": "{:.4f}", "F1-score": "{:.4f}"}))

        per_batch = pd.DataFrame(stats["per_batch"]).set_index("batch")
        per_batch.index.name = "Lote"
        per_batch.columns = ["Imagens", "Acertos", "Acurácia"]
        display(per_batch.style.format({"Acurácia": "{:.2%}"}))

        matrix = pd.DataFrame(stats["confusion_matrix"], index=DIGITS, columns=DIGITS)
        matrix = matrix.rename_axis(index="Classe real", columns="Classe prevista")
        display(matrix.style.background_gradient(cmap="Blues", axis=None))
