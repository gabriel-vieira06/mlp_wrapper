# mlp_wrapper

MNIST MLP accelerator for the PYNQ-Z1, with a PyTorch training/export notebook
and scripts that generate Vivado 2022.2 projects from source.

Generate each topology, simulate the MNIST batches, compare routed resource
reports, and export the board overlay with the
[Vivado and PYNQ-Z1 reproduction guide (Português)](docs/roteiro_vivado_pynq.md).

See the [scripts guide](scripts/README.md) for project creation, MNIST batch
preparation and standalone synthesis commands. The
[PYNQ-Z1 validation notebooks](PYNQ/notebooks/README.md) benchmark all five
overlays on the board with the same ten MNIST batches.

Train the five topologies, export Vivado weight and bias memories, and measure
per-class recall and F1 with the [training notebooks](Notebooks/README.md).

For calibrated integer PTQ, choose a trained configuration and generate its
Vivado project using the [PTQ project catalog](Vivado/ptq/README.md).

See [resource optimization and verification](docs/resource_optimization.md) for
the block RAM implementation, simulation checks, and reproducible synthesis
commands.

The [Vivado topology presets](Vivado/topologies/README.md) include `64_32`,
`500_500`, `256_128`, `256`, and `512_256_128`. Each project script selects
its trained weights and biases and configures the shared MNIST batch testbench.
Run this command from the repository root to generate the `64_32` project.

```sh
vivado -mode batch -source Vivado/topologies/64_32/create_project.tcl
```

Open `../mlp_64_32_vivado/mlp_64_32.xpr` for synthesis or simulation. Generated
projects and their build and simulation outputs belong outside the checkout.
The repository holds the RTL, Tcl, memory files, tests, notebooks, and selected
reference artifacts. Project generation uses `PYNQ/mlp.tcl` to recreate the
Zynq and DMA block design. The `mlp` and `debug_mlp` exports in `PYNQ/` include
historical bitstreams and hardware metadata. Use a fresh bitstream and matching
metadata from the same build when validating a current topology on the board.
Place overlay exports selected for versioning in `PYNQ/overlays/` and selected
reports and logs in `results/`.

## Python environment

Use the Python version in [.python-version](.python-version) for the host-side
training notebook and Python tools. From the repository root, create a local
Python 3.12 environment and install the pinned packages.

```sh
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install --extra-index-url https://download.pytorch.org/whl/cpu -r requirements.txt
python -m jupyterlab
```

The PYNQ notebooks run in the [board's existing Python kernel](PYNQ/notebooks/README.md).
