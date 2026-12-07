"""Visualizações compartilhadas pelos notebooks de experimentação PTQ."""

import math
from pathlib import Path

import matplotlib.pyplot as plt
from matplotlib.ticker import EngFormatter, MaxNLocator
import numpy as np

from mlp_hardware_estimation import BRAM36_COUNT, DSP48E1_COUNT


STUDIES = {
    "legacy": ("Referência legada", "#72549d", "D"),
    "integer": ("Inferência inteira", "#246b87", "o"),
    "weights_only": ("Somente pesos", "#246b87", "o"),
    "activations_only": ("Somente ativações", "#be6228", "s"),
    "input_only": ("Somente entrada", "#397d67", "^"),
}


def save_figure(figure, run_dir, name):
    """Grave a figura em formato vetorial e como imagem PNG."""
    directory = Path(run_dir) / "figures"
    directory.mkdir(parents=True, exist_ok=True)
    figure.savefig(directory / f"{name}.pdf", bbox_inches="tight")
    figure.savefig(directory / f"{name}.png", dpi=200, bbox_inches="tight")
    return figure


def plot_training(history):
    """Mostre perda e acurácia de treino por época."""
    epochs = [row["epoch"] for row in history]
    figure, axes = plt.subplots(1, 2, figsize=(9, 3.6), layout="constrained")
    axes[0].plot(epochs, [row["loss"] for row in history], ".-", color="#246b87")
    axes[0].set(title="Entropia cruzada média", ylabel="Perda")
    axes[1].plot(epochs, [100 * row["accuracy"] for row in history], ".-", color="#397d67")
    axes[1].set(title="Acurácia durante o treino", ylabel="Acurácia (%)")
    for axis in axes:
        axis.set_xlabel("Época")
        axis.xaxis.set_major_locator(MaxNLocator(integer=True))
        axis.grid(axis="y", alpha=0.25)
    return figure


def _histogram_grid(tensors, title, columns):
    rows = math.ceil(len(tensors) / columns)
    figure, grid = plt.subplots(
        rows, columns, figsize=(4.3 * columns, 2.8 * rows), squeeze=False, layout="constrained"
    )
    figure.suptitle(title)
    axes = grid.ravel()
    for axis, (label, values) in zip(axes, tensors):
        axis.hist(np.asarray(values).ravel(), bins=48, color="#246b87", log=True)
        axis.set(title=label, xlabel="Valor Float32", ylabel="Contagem (log)")
        axis.grid(axis="y", alpha=0.2)
    for axis in axes[len(tensors):]:
        axis.set_visible(False)
    return figure


def plot_parameters(weights, biases):
    """Exiba pesos e vieses da mesma camada lado a lado."""
    tensors = []
    for layer, (weight, bias) in enumerate(zip(weights, biases, strict=True), start=1):
        tensors.extend(((f"Camada {layer} · pesos", weight), (f"Camada {layer} · vieses", bias)))
    return _histogram_grid(tensors, "Distribuições dos parâmetros treinados", 2)


def plot_activations(trace):
    """Mostre a distribuição observada em cada estágio da calibração."""
    tensors = []
    for name, values in trace.items():
        if name == "input":
            label = "Entrada"
        elif name == "logits":
            label = "Logits"
        else:
            _, layer, position = name.split("_")
            phase = {"pre": "pré-ReLU", "post": "pós-ReLU"}[position]
            label = f"Camada {layer} · {phase}"
        tensors.append((label, values))
    return _histogram_grid(tensors, "Distribuições na calibração", 3)


def _configuration_label(configuration_id):
    if configuration_id == "Input_only_div256_float":
        return "Entrada Float32 · divisão por 256"
    if configuration_id.startswith("Input_only_"):
        _, _, bits, polarity, _, divisor = configuration_id.split("_")
        sign = "com sinal" if polarity == "signed" else "sem sinal"
        return f"Entrada {bits} bits · {sign} · divisão por {divisor}"
    return configuration_id


def plot_accuracy(rows, *, sensitivity=False, max_accuracy_drop_pp=None):
    """Compare medições de validação, incluindo a perda máxima aceitável."""
    groups = ("weights_only", "activations_only", "input_only") if sensitivity else ("legacy", "integer")
    plotted = [row for row in rows if row["study"] in groups and row.get("accuracy") is not None]
    title = "Estudos de sensibilidade · validação" if sensitivity else "Matriz principal · validação"
    height = max(3.6, 0.34 * len(plotted) + 1.65)
    figure, axis = plt.subplots(figsize=(9, height), layout="constrained")
    baseline = next(row for row in rows if row["study"] == "float")
    axis.axvline(100 * baseline["accuracy"], color="#344054", linestyle="--", label="Float32")
    if max_accuracy_drop_pp is not None:
        axis.axvline(100 * baseline["accuracy"] - max_accuracy_drop_pp, color="#be6228",
                     linestyle=":", label="Limite de acurácia para seleção")
    for group in groups:
        selected = [(i, row) for i, row in enumerate(plotted) if row["study"] == group]
        if selected:
            label, color, marker = STUDIES[group]
            positions = [i for i, _ in selected]
            accuracies = [100 * row["accuracy"] for _, row in selected]
            axis.scatter(accuracies, positions, label=label, color=color, marker=marker, zorder=3)
    invalid = [(100 * row["accuracy"], i) for i, row in enumerate(plotted) if not row["valid"]]
    if invalid:
        accuracies, positions = zip(*invalid)
        axis.scatter(accuracies, positions, color="#a42636", marker="x", s=75, label="Inválido", zorder=4)
    axis.set(title=title, xlabel="Acurácia medida (%)")
    axis.set_yticks(range(len(plotted)), [_configuration_label(row["configuration_id"]) for row in plotted])
    axis.invert_yaxis()
    axis.grid(axis="x", alpha=0.25)
    axis.legend(loc="best")
    return figure


def plot_logit_errors(rows):
    """Compare magnitudes de erro nas saídas, nas unidades dos logits Float32."""
    plotted = [row for row in rows if row["study"] != "float" and row.get("logit_mae") is not None]
    figure, axis = plt.subplots(figsize=(9, max(3.6, 0.34 * len(plotted) + 1.65)), layout="constrained")
    positions = np.arange(len(plotted))
    series = (
        ("logit_mae", "Erro absoluto médio", "#246b87", "o"),
        ("logit_mse", "Raiz do erro quadrático médio", "#397d67", "s"),
        ("logit_max_abs_error", "Erro absoluto máximo", "#72549d", "^"),
    )
    positive_minima = []
    for (name, label, color, marker), offset in zip(series, (-0.17, 0, 0.17), strict=True):
        values = np.asarray([np.nan if row.get(name) is None else row[name] for row in plotted])
        if name == "logit_mse":
            values = np.sqrt(values)
        positive = values[np.isfinite(values) & (values > 0)]
        if positive.size:
            positive_minima.append(float(positive.min()))
        axis.scatter(values, positions + offset, marker=marker, color=color, label=label, s=25)
    axis.set(title="Erro numérico dos logits · validação", xlabel="Magnitude do erro (unidades dos logits)")
    axis.set_xscale("symlog", linthresh=min(positive_minima, default=1e-3))
    axis.set_yticks(positions, [_configuration_label(row["configuration_id"]) for row in plotted])
    axis.invert_yaxis()
    axis.grid(axis="x", alpha=0.25)
    axis.legend(loc="best")
    return figure


def plot_hardware(rows):
    """Compare o armazenamento e a demanda de BRAM36 estimados."""
    plotted = [row for row in rows if row.get("weight_bits_total") is not None]
    count = len(plotted)
    figure, (storage, bram, dsp) = plt.subplots(
        1, 3, figsize=(15, max(4.2, 0.43 * count + 1.8)), sharey=True, layout="constrained"
    )
    positions = np.arange(count)
    left = np.zeros(count)
    series = (
        ("weight_bits_total", "Pesos", "#246b87"),
        ("bias_bits_total", "Vieses", "#72549d"),
        ("input_bits_total", "Entrada", "#be6228"),
        ("activation_bits_total", "Ativações ocultas", "#397d67"),
        ("logit_bits_total", "Logits", "#797d88"),
    )
    for key, label, color in series:
        values = np.asarray([row.get(key) or 0 for row in plotted])
        storage.barh(positions, values, left=left, label=label, color=color)
        left += values
    storage.xaxis.set_major_formatter(EngFormatter(unit="bit"))
    storage.set(title="Armazenamento lógico", xlabel="Capacidade estimada")
    storage.set_yticks(positions, [row["configuration_id"] for row in plotted])
    storage.invert_yaxis()
    storage.legend(loc="upper center", bbox_to_anchor=(0.5, -0.11), ncols=2)
    bram.barh(positions, [row["bram36_parameter_lower_bound"] for row in plotted], color="#b2c9d3",
              label="Limite inferior dos parâmetros")
    geometry = [(i, row["bram36_total_geometry"]) for i, row in enumerate(plotted)
                if row.get("bram36_total_geometry") is not None]
    if geometry:
        indices, units = zip(*geometry)
        bram.scatter(units, indices, marker="D", color="#246b87", label="Geometria total", zorder=3)
    bram.axvline(BRAM36_COUNT, color="#a42636", linestyle="--", label=f"PYNQ-Z1 ({BRAM36_COUNT})")
    bram.set(title="Capacidade de BRAM36", xlabel="BRAM36 estimados (blocos)")
    bram.legend(loc="upper center", bbox_to_anchor=(0.5, -0.11))
    lanes = [(i, row["dsp_lanes_total"]) for i, row in enumerate(plotted)
             if row.get("dsp_lanes_total") is not None]
    if lanes:
        indices, units = zip(*lanes)
        bars = dsp.barh(indices, units, color="#246b87", label="Multiplicações em paralelo")
        dsp.bar_label(bars, padding=9, fontsize=8)
        incompatible = [(i, count) for i, count in lanes if not plotted[i].get("dsp48e1_compatible")]
        if incompatible:
            lane_indices, lane_counts = zip(*incompatible)
            dsp.scatter(lane_counts, lane_indices, color="#a42636", marker="x",
                        label="Larguras fora do DSP48E1", zorder=3)
    dsp.axvline(DSP48E1_COUNT, color="#a42636", linestyle="--", label=f"PYNQ-Z1 ({DSP48E1_COUNT})")
    dsp.set(title="Paralelismo aritmético", xlabel="Multiplicações simultâneas (estimativa)")
    dsp.legend(loc="upper center", bbox_to_anchor=(0.5, -0.11))
    for axis in (storage, bram, dsp):
        axis.xaxis.set_major_locator(MaxNLocator(nbins=4, integer=True))
        axis.grid(axis="x", alpha=0.25)
    return figure


def plot_pareto(rows, pareto_rows):
    """Mostre projeções da fronteira multidimensional sobre três métricas de custo."""
    pareto_ids = {row["configuration_id"] for row in pareto_rows}
    candidates = [row for row in rows if row["study"] == "integer" and row["valid"]]
    figure, axes = plt.subplots(1, 3, figsize=(13, 4.1), sharey=True, layout="constrained")
    figure.suptitle("Acurácia de validação e custos estimados")
    for axis, (field, label, unit) in zip(axes, (
        ("weight_bits_total", "Armazenamento dos pesos", "bit"),
        ("activation_bits_total", "Armazenamento das ativações ocultas", "bit"),
        ("mac_cost_proxy", "Custo aritmético", ""),
    ), strict=True):
        for is_pareto, color, marker, legend in (
            (False, "#9da5ae", "o", "Configurações dominadas"),
            (True, "#246b87", "D", "Fronteira de Pareto"),
        ):
            subset = [row for row in candidates if (row["configuration_id"] in pareto_ids) == is_pareto]
            if subset:
                axis.scatter([row[field] for row in subset], [100 * row["accuracy"] for row in subset],
                             color=color, marker=marker, label=legend)
                if is_pareto and field == "mac_cost_proxy" and len(subset) <= 6:
                    annotations = {}
                    for row in subset:
                        point = (row[field], 100 * row["accuracy"])
                        annotations.setdefault(point, []).append(row["configuration_id"])
                    for point, names in annotations.items():
                        axis.annotate(", ".join(names), point, xytext=(4, -6), textcoords="offset points",
                                      va="top", fontsize=8)
        axis.set(xlabel=label if unit else f"{label} (indicador de MAC)")
        axis.xaxis.set_major_formatter(EngFormatter(unit=unit))
        axis.xaxis.set_major_locator(MaxNLocator(nbins=4, integer=True))
        axis.grid(alpha=0.25)
    axes[0].set_ylabel("Acurácia medida (%)")
    handles, labels = axes[-1].get_legend_handles_labels()
    if handles:
        axes[-1].legend(handles, labels, loc="best")
    return figure


def plot_confusion(matrix, configuration_id):
    """Mostre os valores absolutos da matriz de confusão no teste oficial."""
    matrix = np.asarray(matrix)
    figure, axis = plt.subplots(figsize=(6.2, 5.6), layout="constrained")
    image = axis.imshow(matrix, cmap="Blues", vmin=0)
    axis.set_xticks(range(matrix.shape[1]))
    axis.set_yticks(range(matrix.shape[0]))
    axis.set(title=f"Matriz de confusão · {configuration_id}", xlabel="Classe predita", ylabel="Classe real")
    threshold = matrix.max() * 0.6
    for (row, column), count in np.ndenumerate(matrix):
        axis.text(column, row, str(count), ha="center", va="center", fontsize=8,
                  color="white" if count > threshold else "#1a2631")
    figure.colorbar(image, ax=axis, label="Imagens de teste")
    return figure
