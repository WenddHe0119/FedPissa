# FedPissa

FedPissa is a research codebase for federated parameter-efficient fine-tuning
with LoRA-style adapters on GLUE sequence-classification tasks. The code
supports multi-task non-IID client partitioning, warmup training, clustered
adapter routing, and several server aggregation baselines.

## Repository Contents

- `main_fed.py`: legacy training entry point retained for compatibility.
- `args.py`: command-line argument definitions.
- `aggregation/`: server-side aggregation implementations.
- `local/`: client-to-adapter mapping utilities.
- `peft/`: local PEFT/LoRA implementation used by the training code.
- `transformers/`: local Transformers implementation used by the training code.
- `utils/`: analysis and helper utilities.

## Environment

Create a conda virtual environment named `fedpissa`. If Miniconda is already
installed, skip the first three commands.

```bash
conda create -n fedpissa python=3.10 -y
conda activate fedpissa
```

Install the Python dependencies:

```bash
pip install torch torchvision torchaudio --index-url https://download.pytorch.org/whl/cu118
pip install datasets evaluate accelerate scikit-learn scipy pandas openpyxl tqdm matplotlib sentencepiece protobuf
```

Then enter the project directory:

```bash
cd FedPissa
```

## Basic Usage

Run a 12-client label non-IID experiment over the default GLUE task pool:

```bash
python main_fed.py \
  --aggregation router_avg \
  --local_method single-lora \
  --round_warmup 5 \
  --global_rounds 25 \
  --local_epochs 2 \
  --lr 1e-3 \
  --beta 0.5 \
  --task_nums 12 \
  --device 0
```

Use a custom task pool by passing comma-separated task names. For example,
`qqp,rte,mnli,qnli` with 12 clients assigns 3 clients to each task:

```bash
python main_fed.py \
  --aggregation only_rank \
  --local_method single-lora \
  --round_warmup 5 \
  --global_rounds 25 \
  --local_epochs 2 \
  --lr 1e-3 \
  --beta 0.5 \
  --task_pool qqp,rte,mnli,qnli \
  --task_nums 12 \
  --diff_lambda 0.1 \
  --subspace_rank 5 \
  --device 0
```

Supported aggregation/local-method combinations include FedIT-style averaging
(`router_avg` + `single-lora`), FedLEASE (`router_avg` + `fedlease`),
FedSA-LoRA (`fedsa` + `single-lora`), FFA-LoRA (`only_B_avg` + `ffa`),
and the FedPissa (`only_rank` + `single-lora`).

## Outputs

Training writes experiment artifacts under `output/<task-pool><client-count>/`.
Model downloads are cached under `model_cache/` in the local workspace. Both
directories are ignored by git because they can become large and are generated
at runtime.
