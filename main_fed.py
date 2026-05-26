import os


import datasets
from datasets import load_dataset, DatasetDict
import torch
import json
from peft import LoraConfig, TaskType, get_peft_model, PeftModel, get_peft_model_state_dict
from peft.tuners.lora import LoraLayer
import transformers
from transformers import (
    CONFIG_MAPPING,
    AutoConfig,
    AutoModelForSequenceClassification,
    AutoTokenizer,
    HfArgumentParser,
    Trainer,
    TrainingArguments,
    set_seed,
    DataCollatorWithPadding,
    GenerationConfig
)
from tqdm import tqdm
import numpy as np
from typing import Dict, List, Tuple
from collections import defaultdict
from torch.utils.data import Dataset
from torch.utils.data import DataLoader
import gc
import matplotlib.pyplot as plt
from sklearn.cluster import AgglomerativeClustering
from scipy.cluster.hierarchy import dendrogram, linkage
from scipy.spatial.distance import squareform
import random
import argparse
import importlib
import types

import os
import torch

MODEL_CACHE_DIR = "/data1/hewenwen/FedPissa/model_cache"


def get_model_cache_dir():
    os.makedirs(MODEL_CACHE_DIR, exist_ok=True)
    return MODEL_CACHE_DIR


def parse_args():
    parser = argparse.ArgumentParser(description="Federated LoRA training")
    parser.add_argument("--device", default="0", type=str)
    parser.add_argument(
        "--aggregation",
        choices=[
            "fedavg", "router_avg", "diff_rank", "fedsa", "only_B_avg",
            "only_rank", "only_important", "router_rank", "reweightA_rank",
            "reweightB_rank", "cluster_rank", "aggA_fig", "aggB_fig"
        ],
        default="router_avg",
        help="Server aggregation method to use.",
    )
    parser.add_argument(
        "--local_method",
        choices=["fedlease", "fedalt", "single-lora", "ffa"],
        default="fedlease",
        help="Local training method.",
    )
    parser.add_argument("--round_warmup", type=int, default=5)
    parser.add_argument("--local_epochs", type=int, default=2)
    parser.add_argument("--global_rounds", type=int, default=None)
    parser.add_argument("--lr", type=float, default=1e-3)
    parser.add_argument("--beta", type=float, default=0.1)
    parser.add_argument("--task_nums", type=int, default=6)
    parser.add_argument(
        "--task_pool",
        type=str,
        default="sst2,qnli,mrpc,qqp,rte,mnli",
        help="Comma-separated task pool. Clients are assigned evenly across these tasks.",
    )
    parser.add_argument("--subspace_rank", type=int, default=7)
    parser.add_argument("--diff_lambda", type=float, default=0.1)
    parser.add_argument("--topk", type=int, default=2)
    return parser.parse_args()


def setup_device(args):
    """
    根据 args.device 自动设置 CUDA_VISIBLE_DEVICES 环境变量。
    支持格式：
        --device 0
        --device 1
        --device cuda:1
        --device cpu
    """
    dev = str(args.device).lower()

    if dev in ["cpu", "none"]:
        os.environ["CUDA_VISIBLE_DEVICES"] = ""
        args.device = torch.device("cpu")
        print("[Device] Using CPU.")
    else:
        if dev.startswith("cuda:"):
            gpu_id = dev.split(":")[1]
        else:
            gpu_id = dev

        os.environ["CUDA_VISIBLE_DEVICES"] = gpu_id
        args.device = torch.device("cuda:0")
        print(f"[Device] Using physical GPU {gpu_id} (logical cuda:0).")

    return args


def partition_multi_task_dataset(task_name_list, tokenizer, alpha=0.5, beta=0.5,
                                 train_samples_per_client=None,
                                 test_samples_per_client=None, seed=42):
    """
    Personalized non-IID split.

    For each task, the GLUE train split is first partitioned by class across
    clients assigned to that task with Dirichlet(beta). Each client's local
    pool is then split into train/validation with stratified sampling, so the
    validation distribution follows the same local non-IID distribution as
    training. GLUE validation/test splits are not used as the main client
    validation set here.

    alpha is kept for CLI/API compatibility; beta controls the Dirichlet split.
    """

    import numpy as np
    import random
    from datasets import load_dataset, DatasetDict

    np.random.seed(seed)
    random.seed(seed)

    num_clients = len(task_name_list)
    print(f"Creating datasets for {num_clients} clients with tasks: {task_name_list}")

    unique_tasks = list(dict.fromkeys(task_name_list))
    task_datasets = {}
    task_info = {}

    for task_name in unique_tasks:
        raw_datasets = load_dataset("glue", task_name)

        if task_name == "sst2":
            sentence1_key, sentence2_key = "sentence", None
        elif task_name == "qnli":
            sentence1_key, sentence2_key = "question", "sentence"
        elif task_name == "mnli":
            sentence1_key, sentence2_key = "premise", "hypothesis"
        elif task_name == "qqp":
            sentence1_key, sentence2_key = "question1", "question2"
        elif task_name in ("rte", "mrpc"):
            sentence1_key, sentence2_key = "sentence1", "sentence2"
        else:
            raise ValueError(f"Task {task_name} not supported")

        train_labels = np.array([ex["label"] for ex in raw_datasets["train"]])
        num_labels = len(set(train_labels))

        task_datasets[task_name] = {
            "raw": raw_datasets,
            "num_labels": num_labels,
            "sentence1_key": sentence1_key,
            "sentence2_key": sentence2_key,
            "train_labels": train_labels,
        }
        print(f"Dataset {task_name} has {num_labels} classes")

    task_to_clients = {}
    for cid, t in enumerate(task_name_list):
        task_to_clients.setdefault(t, []).append(cid)

    def stable_task_seed(task_name):
        return seed * 1007 + sum((i + 1) * ord(ch) for i, ch in enumerate(task_name))

    def dirichlet_partition_by_class(indices_by_class, n_clients, beta, rng):
        """
        indices_by_class: List[np.ndarray]，每个类别的样本索引（已打乱）
        返回：List[List[int]]，长度为 n_clients，每个元素是该客户端拿到的索引列表（全类别拼接）。
        """
        client_indices = [[] for _ in range(n_clients)]
        for cls_idxs in indices_by_class:
            if len(cls_idxs) == 0:
                continue
            cls_idxs = np.array(cls_idxs, copy=True)
            rng.shuffle(cls_idxs)
            if n_clients == 1:
                client_indices[0].extend(cls_idxs.tolist())
                continue
            props = rng.dirichlet([beta] * n_clients)
            counts = rng.multinomial(len(cls_idxs), props)
            prev = 0
            for i, count in enumerate(counts):
                cut = prev + count
                take = cls_idxs[prev:cut]
                if len(take) > 0:
                    client_indices[i].extend(take.tolist())
                prev = cut
        for i in range(n_clients):
            rng.shuffle(client_indices[i])
        return client_indices

    def ensure_min_pool_size(client_indices, min_size, rng):
        """Move samples from large pools so every client can form train/validation."""
        if len(client_indices) <= 1:
            return client_indices
        client_indices = [list(pool) for pool in client_indices]
        for i in range(len(client_indices)):
            while len(client_indices[i]) < min_size:
                donors = [
                    j for j, pool in enumerate(client_indices)
                    if j != i and len(pool) > min_size
                ]
                if not donors:
                    return client_indices
                donor = max(donors, key=lambda j: len(client_indices[j]))
                take_pos = int(rng.randint(len(client_indices[donor])))
                client_indices[i].append(client_indices[donor].pop(take_pos))
        for pool in client_indices:
            rng.shuffle(pool)
        return client_indices

    def group_indices_by_label(indices, labels, nlabels):
        groups = [[] for _ in range(nlabels)]
        for idx in indices:
            groups[int(labels[int(idx)])].append(int(idx))
        return groups

    def stratified_take(groups, target_size, rng):
        """Take up to target_size indices while preserving class proportions."""
        total = sum(len(g) for g in groups)
        if total == 0:
            return []
        if target_size is None or target_size >= total:
            out = [int(idx) for g in groups for idx in g]
            rng.shuffle(out)
            return out
        target_size = int(max(0, target_size))
        if target_size == 0:
            return []

        available = np.array([len(g) for g in groups], dtype=int)
        desired = available / available.sum() * target_size
        counts = np.floor(desired).astype(int)
        counts = np.minimum(counts, available)

        remainder = target_size - int(counts.sum())
        order = sorted(
            range(len(groups)),
            key=lambda k: (desired[k] - np.floor(desired[k]), available[k]),
            reverse=True,
        )
        while remainder > 0 and np.any(counts < available):
            progressed = False
            for k in order:
                if remainder == 0:
                    break
                if counts[k] < available[k]:
                    counts[k] += 1
                    remainder -= 1
                    progressed = True
            if not progressed:
                break

        selected = []
        for k, g in enumerate(groups):
            if counts[k] <= 0:
                continue
            arr = np.array(g, copy=True)
            rng.shuffle(arr)
            selected.extend(arr[:counts[k]].astype(int).tolist())
        rng.shuffle(selected)
        return selected

    def split_local_pool(pool_indices, labels, nlabels, train_target, val_target, rng):
        """
        Split a client's local non-IID pool into train/validation. Both splits
        are sampled from the same local pool and keep the local label mixture as
        much as possible.
        """
        pool_indices = [int(idx) for idx in pool_indices]
        rng.shuffle(pool_indices)
        pool_size = len(pool_indices)
        if pool_size == 0:
            return [], []
        if pool_size == 1:
            return pool_indices, []

        if train_target is None and val_target is None:
            requested_val = max(1, int(round(0.2 * pool_size)))
            requested_total = pool_size
        else:
            requested_train = train_target
            requested_val = val_target
            if requested_train is None:
                requested_train = max(1, pool_size - (requested_val or 0))
            if requested_val is None:
                requested_val = max(1, int(round(0.2 * requested_train)))
            requested_total = requested_train + requested_val

        total_take = min(pool_size, int(requested_total))
        val_size = min(int(requested_val), max(1, total_take - 1))

        local_groups = group_indices_by_label(pool_indices, labels, nlabels)
        sampled = stratified_take(local_groups, total_take, rng)
        sampled_groups = group_indices_by_label(sampled, labels, nlabels)
        val_take = stratified_take(sampled_groups, val_size, rng)
        val_set = set(val_take)
        train_candidates = [idx for idx in sampled if idx not in val_set]

        if train_target is not None and len(train_candidates) > train_target:
            train_groups = group_indices_by_label(train_candidates, labels, nlabels)
            train_take = stratified_take(train_groups, train_target, rng)
        else:
            train_take = train_candidates
            rng.shuffle(train_take)

        if len(val_take) == 0 and len(train_take) > 1:
            val_take = [train_take.pop()]
        if len(train_take) == 0 and len(val_take) > 1:
            train_take = [val_take.pop()]

        return train_take, val_take

    max_length = 128
    def make_preprocess_fn(sentence1_key, sentence2_key):
        def preprocess_function(examples):
            texts = (examples[sentence1_key],) if sentence2_key is None else (examples[sentence1_key], examples[sentence2_key])
            result = tokenizer(*texts, padding=False, max_length=max_length, truncation=True)
            if "label" in examples:
                result["labels"] = examples["label"]
            return result
        return preprocess_function

    client_datasets = {}
    for task_name, client_ids in task_to_clients.items():
        td = task_datasets[task_name]
        raw = td["raw"]
        nlabels = td["num_labels"]
        s1, s2 = td["sentence1_key"], td["sentence2_key"]
        train_labels = td["train_labels"]

        rng = np.random.RandomState(stable_task_seed(task_name))

        def per_class_indices_from_train():
            idxs_by_class = []
            for k in range(nlabels):
                idxs = np.where(train_labels == k)[0]
                idxs = idxs.copy()
                rng.shuffle(idxs)
                idxs_by_class.append(idxs)
            return idxs_by_class

        train_by_class = per_class_indices_from_train()

        n_task_clients = len(client_ids)
        local_pools = dirichlet_partition_by_class(train_by_class, n_task_clients, beta, rng)
        local_pools = ensure_min_pool_size(local_pools, min_size=2, rng=rng)

        preprocess_fn = make_preprocess_fn(s1, s2)

        for local_pos, cid in enumerate(client_ids):
            local_pool = local_pools[local_pos]
            train_take, val_take = split_local_pool(
                local_pool,
                train_labels,
                nlabels,
                train_samples_per_client,
                test_samples_per_client,
                rng,
            )

            client_train = raw["train"].select(train_take)
            client_val   = raw["train"].select(val_take)

            tok_train = client_train.map(
                preprocess_fn, batched=True,
                remove_columns=raw["train"].column_names,
                desc=f"Tokenizing train for client {cid} ({task_name})"
            )
            tok_val = client_val.map(
                preprocess_fn, batched=True,
                remove_columns=raw["train"].column_names,
                desc=f"Tokenizing validation for client {cid} ({task_name})"
            )

            client_dict = {"train": tok_train, "validation": tok_val}

            client_datasets[cid] = DatasetDict(client_dict)

            task_info[cid] = {"task_name": task_name, "num_labels": nlabels}

            print(f"\nClient {cid} ({task_name}) dataset sizes:")
            print(f"  Local pool before split: {len(local_pool)}")
            print(f"  Training: {len(client_datasets[cid]['train'])}")
            print(f"  Validation: {len(client_datasets[cid]['validation'])}")

            for split in client_datasets[cid]:
                labels = [ex["labels"] for ex in client_datasets[cid][split]]
                uniq, cnt = np.unique(labels, return_counts=True)
                print(f"  Class distribution in {split}: {dict(zip(uniq, cnt))}")

    for cid in range(num_clients):
        if cid not in client_datasets:
            raise RuntimeError(f"Client {cid} did not receive any dataset. Check task_to_clients logic.")

    return client_datasets, task_info


class Client:
    def __init__(self, client_id, task_name, tokenizer, model_name, num_clients, rank=8, lora_n=4, adaptive=False, cache_path="./output", idx=None, output_file=None):
        self.client_id = client_id
        self.task_name = task_name
        self.tokenizer = tokenizer
        self.model_name = model_name
        self.num_clients = num_clients
        self.rank = rank
        self.lora_n = lora_n
        self.adaptive = adaptive
        self.cache_path = cache_path
        self.local_model = None
        self.current_params = None
        self.datasets = None
        self.num_labels = None
        self.idx = idx
        self.output_file=output_file
        self.warmup_rounds = 5

    def set_dataset(self, dataset, num_labels):
        self.datasets = dataset
        self.num_labels = num_labels

    def load_model(self):
        if self.local_model is None:
            self.local_model = AutoModelForSequenceClassification.from_pretrained(
                self.model_name,
                cache_dir=get_model_cache_dir(),
                num_labels=self.num_labels,
            )

            peft_config = LoraConfig(
                task_type=TaskType.SEQ_CLS,
                target_modules=["query", "value"],
                inference_mode=False,
                r=self.rank,
                lora_alpha=16,
                lora_dropout=0.05,
                lora_nums=self.lora_n,
                adaptive=self.adaptive,
                idx=self.idx,
                k=self.lora_n,
                bias="none"
            )

            self.local_model = get_peft_model(self.local_model, peft_config)

            if self.current_params is not None:
                self.load_params(self.current_params)

    def unload_model(self):
        if self.local_model is not None:
            self.current_params = self.get_lora_params()['params']
            del self.local_model
            self.local_model = None
            torch.cuda.empty_cache()
            gc.collect()

    def get_lora_params(self):
        lora_params = {
            'client_id': self.client_id,
            'params': {}
        }
        for name, param in self.local_model.named_parameters():
            if 'lora_A' in name or 'lora_B' in name or 'lora_route' in name or 'classifier' in name:
                lora_params['params'][name] = param.data.clone()
        return lora_params

    def get_lora_params_and_save_by_module(self, round_id, personal_dir):
        lora_params = {
            'client_id': self.client_id,
            'params': {}
        }

        target_modules = ["query", "value"]
        lora_A_dict = {module: [] for module in target_modules}
        lora_B_dict = {module: [] for module in target_modules}

        for name, param in self.local_model.named_parameters():
            if 'lora_A' in name or 'lora_B' in name or 'lora_route' in name or 'classifier' in name:
                lora_params['params'][name] = param.data.clone()

            for module in target_modules:
                if module in name:
                    if 'lora_A0' in name:
                        lora_A_dict[module].append(param.data.clone().cpu().numpy())
                    elif 'lora_B0' in name:
                        lora_B_dict[module].append(param.data.clone().cpu().numpy())

        param_dir = os.path.join(personal_dir, "lora_params")
        os.makedirs(param_dir, exist_ok=True)

        for module in target_modules:
            if lora_A_dict[module]:
                np.save(os.path.join(param_dir, f'{module}_lora_A_client_{self.client_id}_{round_id}.npy'), np.array(lora_A_dict[module]))
            if lora_B_dict[module]:
                np.save(os.path.join(param_dir, f'{module}_lora_B_client_{self.client_id}_{round_id}.npy'), np.array(lora_B_dict[module]))

        return lora_params

    def load_params(self, params_or_path):
        if isinstance(params_or_path, dict):
            params_to_load = params_or_path['params'] if 'params' in params_or_path else params_or_path
            self.local_model.load_state_dict(params_to_load, strict=False)
        else:
            self.local_model.load_adapter(params_or_path, adapter_name="default")


    def local_training(self, lr=2e-4, epochs=1, batch_size=32, gradient_accumulation_steps=1, lora_client_map=None, freezeA=False, freezeB=False):
        self.local_model.train()

        if lora_client_map is None:
            raise ValueError("lora_client_map is required for local_training after warmup")

        client_lora_group = None
        for lora_idx, client_indices in lora_client_map.items():
            if self.client_id in client_indices:
                client_lora_group = int(lora_idx)
                break

        if client_lora_group is None:
            print(f"Client {self.client_id} is a dummy client or not found in lora_client_map")
            print(f"Training all LoRA modules for client {self.client_id}")

            for name, param in self.local_model.named_parameters():
                if 'lora_A' in name or 'lora_B' in name or 'lora_route' in name:
                    param.requires_grad = True
                else:
                    param.requires_grad = False
        else:
            print(f"Client {self.client_id} belongs to LoRA group {client_lora_group}")
            for name, param in self.local_model.named_parameters():
                lora_a_pattern = f'lora_A{client_lora_group}'
                lora_b_pattern = f'lora_B{client_lora_group}'

                if lora_a_pattern in name or lora_b_pattern in name or 'lora_route' in name:
                    param.requires_grad = True
                else:
                    param.requires_grad = False

        if freezeA:
            for name, param in self.local_model.named_parameters():
                if 'lora_A' in name:
                    param.requires_grad = False
        if freezeB:
            for name, param in self.local_model.named_parameters():
                if 'lora_B' in name:
                    param.requires_grad = False

        trainable_params = [p for p in self.local_model.parameters() if p.requires_grad]
        print(f"Number of trainable parameters: {len(trainable_params)}")
        if len(trainable_params) == 0:
            raise ValueError("No trainable parameters found!")

        import os, torch
        os.environ.setdefault("OMP_NUM_THREADS", "1")
        os.environ.setdefault("MKL_NUM_THREADS", "1")
        os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")
        try:
            torch.set_num_threads(1)
            torch.set_num_interop_threads(1)
        except Exception:
            pass

        try:
            if hasattr(self.datasets["train"], "with_format"):
                self.datasets["train"] = self.datasets["train"].with_format("torch")
        except Exception:
            pass

        training_args = TrainingArguments(
            output_dir=f"{self.cache_path}/{self.rank}_{self.lora_n}_proposed/client_{self.client_id}_checkpoints",
            per_device_train_batch_size=batch_size,
            gradient_accumulation_steps=gradient_accumulation_steps,
            warmup_steps=0,
            num_train_epochs=epochs,
            learning_rate=lr,
            fp16=True,
            logging_steps=5,
            optim="adamw_torch",
            weight_decay=0.05,
            evaluation_strategy="no",
            save_strategy="no",
            save_total_limit=1,
            remove_unused_columns=False,
            gradient_checkpointing=False
        )

        trainer = Trainer(
            model=self.local_model,
            args=training_args,
            train_dataset=self.datasets["train"],
            tokenizer=self.tokenizer,
            data_collator=DataCollatorWithPadding(self.tokenizer)
        )

        train_output = trainer.train()
        metrics = train_output.metrics

        print(f"Training metrics for client {self.client_id}:")
        print(metrics)

        if self.output_file:
            os.makedirs(os.path.dirname(self.output_file), exist_ok=True)

            if os.path.exists(self.output_file):
                try:
                    with open(self.output_file, "r") as f:
                        all_logs = json.load(f)
                except json.JSONDecodeError:
                    all_logs = {}
            else:
                all_logs = {}

            client_key = f"client_{self.client_id}"
            task_key = self.task_name

            if client_key not in all_logs:
                all_logs[client_key] = {}
            if task_key not in all_logs[client_key]:
                all_logs[client_key][task_key] = []

            record = metrics.copy()
            record["epoch"] = float(metrics.get("epoch", 0))
            record["round"] = self.warmup_rounds + len(all_logs[client_key][task_key])

            all_logs[client_key][task_key].append(record)

            with open(self.output_file, "w") as f:
                json.dump(all_logs, f, indent=2)

            print(f"✅ Training log appended for {client_key}/{task_key} at {self.output_file}")


        return metrics

    def evaluate_model(self, output_file=None):
        self.local_model.eval()
        def compute_metrics(eval_pred):
            logits, labels = eval_pred
            predictions = np.argmax(logits, axis=-1)
            return {"accuracy": (predictions == labels).astype(np.float32).mean().item()}

        eval_args = TrainingArguments(
            output_dir=f"{self.cache_path}/temp_eval_output",
            per_device_eval_batch_size=256,
            fp16=True,
            report_to="none"
        )

        metrics = Trainer(
            model=self.local_model,
            args=eval_args,
            eval_dataset=self.datasets["validation"],
            tokenizer=self.tokenizer,
            data_collator=DataCollatorWithPadding(self.tokenizer),
            compute_metrics=compute_metrics
        ).evaluate()

        print(f"Evaluation metrics for client {self.client_id} on validation dataset:")
        print(metrics)

        if output_file:
            with open(output_file, 'w') as f:
                json.dump({
                    'client_id': self.client_id,
                    'task': self.task_name,
                    'dataset_type': 'validation',
                    'metrics': metrics
                }, f, indent=2)
            print(f'The output file is stored at {output_file}')

        return metrics


class WarmupClient(Client):
    def __init__(self, client_id, task_name, tokenizer, model_name, num_clients, rank=8, cache_path="./output", output_file=None):

        super().__init__(client_id, task_name, tokenizer, model_name, num_clients, rank, lora_n=1, adaptive=False, cache_path=cache_path, output_file=None)

    def load_model(self):

        if self.local_model is None:
            self.local_model = AutoModelForSequenceClassification.from_pretrained(
                self.model_name,
                cache_dir=get_model_cache_dir(),
                num_labels=self.num_labels,
            )

            peft_config = LoraConfig(
                task_type=TaskType.SEQ_CLS,
                target_modules=["query", "value"],
                inference_mode=False,
                r=self.rank,
                lora_alpha=16,
                lora_dropout=0.05,
                lora_nums=1,
                adaptive=False,
                idx=0,
                k=1,
                bias="none"
            )

            self.local_model = get_peft_model(self.local_model, peft_config)

            if self.current_params is not None:
                self.load_params(self.current_params)

    def local_training(self, lr=2e-4, epochs=1, batch_size=32, gradient_accumulation_steps=1, freezeA=False, freezeB=False):
        self.local_model.train()

        for name, param in self.local_model.named_parameters():
            if 'lora_A' in name or 'lora_B' in name:
                param.requires_grad = True
            else:
                param.requires_grad = False

        if freezeA:
            for name, param in self.local_model.named_parameters():
                if 'lora_A' in name:
                    param.requires_grad = False
        if freezeB:
            for name, param in self.local_model.named_parameters():
                if 'lora_B' in name:
                    param.requires_grad = False

        trainable_params = [p for p in self.local_model.parameters() if p.requires_grad]
        print(f"Number of trainable parameters: {len(trainable_params)}")
        if len(trainable_params) == 0:
            raise ValueError("No trainable parameters found!")

        import os, torch
        os.environ.setdefault("OMP_NUM_THREADS", "1")
        os.environ.setdefault("MKL_NUM_THREADS", "1")
        os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")
        try:
            torch.set_num_threads(1)
            torch.set_num_interop_threads(1)
        except Exception:
            pass

        try:
            if hasattr(self.datasets["train"], "with_format"):
                self.datasets["train"] = self.datasets["train"].with_format("torch")
        except Exception:
            pass


        training_args = TrainingArguments(
            output_dir=f"{self.cache_path}/warmup/client_{self.client_id}_checkpoints",
            per_device_train_batch_size=batch_size,
            gradient_accumulation_steps=gradient_accumulation_steps,
            warmup_steps=0,
            num_train_epochs=epochs,
            learning_rate=lr,
            fp16=True,
            logging_steps=5,
            optim="adamw_torch",
            weight_decay=0.05,
            evaluation_strategy="no",
            save_strategy="no",
            save_total_limit=1,
            remove_unused_columns=False,
            gradient_checkpointing=False
        )

        trainer = Trainer(
            model=self.local_model,
            args=training_args,
            train_dataset=self.datasets["train"],
            tokenizer=self.tokenizer,
            data_collator=DataCollatorWithPadding(self.tokenizer)
        )

        train_output = trainer.train()
        metrics = train_output.metrics

        print(f"Training metrics for client {self.client_id}:")
        print(metrics)

        if self.output_file:
            os.makedirs(os.path.dirname(self.output_file), exist_ok=True)

            if os.path.exists(self.output_file):
                try:
                    with open(self.output_file, "r") as f:
                        all_logs = json.load(f)
                except json.JSONDecodeError:
                    all_logs = {}
            else:
                all_logs = {}

            client_key = f"client_{self.client_id}"
            task_key = self.task_name

            if client_key not in all_logs:
                all_logs[client_key] = {}
            if task_key not in all_logs[client_key]:
                all_logs[client_key][task_key] = []

            record = metrics.copy()
            record["epoch"] = float(metrics.get("epoch", 0))
            record["round"] = len(all_logs[client_key][task_key])

            all_logs[client_key][task_key].append(record)

            with open(self.output_file, "w") as f:
                json.dump(all_logs, f, indent=2)

            print(f"✅ Training log appended for {client_key}/{task_key} at {self.output_file}")


        return metrics

    def get_lora_params(self):
        lora_params = {
            'client_id': self.client_id,
            'params': {}
        }
        for name, param in self.local_model.named_parameters():
            if 'lora_A' in name or 'lora_B' in name or 'classifier' in name:
                lora_params['params'][name] = param.data.clone()
        return lora_params

    def get_lora_params_and_save_by_module(self, round_id, personal_dir):
        lora_params = {
            'client_id': self.client_id,
            'params': {}
        }

        target_modules = ["query", "value"]
        lora_A_dict = {module: [] for module in target_modules}
        lora_B_dict = {module: [] for module in target_modules}

        for name, param in self.local_model.named_parameters():
            if 'lora_A' in name or 'lora_B' in name or 'lora_route' in name or 'classifier' in name:
                lora_params['params'][name] = param.data.clone()

            for module in target_modules:
                if module in name:
                    if 'lora_A0' in name:
                        lora_A_dict[module].append(param.data.clone().cpu().numpy())
                    elif 'lora_B0' in name:
                        lora_B_dict[module].append(param.data.clone().cpu().numpy())

        param_dir = os.path.join(personal_dir, "lora_params")
        print(param_dir)
        os.makedirs(param_dir, exist_ok=True)

        for module in target_modules:
            if lora_A_dict[module]:
                np.save(os.path.join(param_dir, f'{module}_lora_A_client_{self.client_id}_{round_id}.npy'), np.array(lora_A_dict[module]))
            if lora_B_dict[module]:
                np.save(os.path.join(param_dir, f'{module}_lora_B_client_{self.client_id}_{round_id}.npy'), np.array(lora_B_dict[module]))

        return lora_params


class Server:
    def __init__(self, clients_num: int, aggregation_choice: str, args=None, device: str = "cuda"):
        self.clients_num = clients_num
        self.device = device
        self.lora_client_map = None
        self.aggregation_choice = aggregation_choice
        if args is not None:
            self.subspace_rank = args.subspace_rank
            self.diff_lambda = args.diff_lambda
            self.topk = args.topk
        self.log_flag=True
        self.personal_dir = None
        self.current_epoch = None

    def aggregation_warmup(self, route_aggregation: bool, params: List, lora_client_map=None) -> List[Dict]:
        gpu_params = [
            {k: v.to(self.device) for k, v in client_params.items()}
            for client_params in params
        ]

        num_clients = len(gpu_params)
        aggregated_results = [{} for _ in range(num_clients)]

        final_warmup_round = lora_client_map is not None

        if final_warmup_round:
            self.lora_client_map = lora_client_map
            print("Final warmup round, preparing transition to clustered LoRA")

            for client_idx in range(num_clients):
                for param_name, param_value in gpu_params[client_idx].items():
                    aggregated_results[client_idx][param_name] = param_value

            client_to_group = {}
            for group_idx, clients in lora_client_map.items():
                for client in clients:
                    client_to_group[client] = int(group_idx)

            for group_idx, group_clients in lora_client_map.items():
                group_idx = int(group_idx)

                if not group_clients:
                    continue

                print(f"Processing group {group_idx} with clients {group_clients}")

                valid_clients = [c for c in group_clients if c < num_clients]

                if not valid_clients:
                    continue

                for base_param_name in list(gpu_params[0].keys()):
                    if 'lora_A0' in base_param_name or 'lora_B0' in base_param_name:
                        target_param_name = base_param_name.replace('0', str(group_idx))

                        try:
                            stacked_params = torch.stack([
                                gpu_params[i][base_param_name]
                                for i in valid_clients if base_param_name in gpu_params[i]
                            ]).to(self.device)

                            if stacked_params.size(0) > 0:
                                avg_param = stacked_params.mean(dim=0)

                                for client_idx in group_clients:
                                    if client_idx < num_clients:
                                        aggregated_results[client_idx][target_param_name] = avg_param
                        except Exception as e:
                            print(f"Error aggregating {base_param_name} for group {group_idx}: {e}")
        else:
            for client_idx in range(num_clients):
                for param_name, param_value in gpu_params[client_idx].items():
                    if 'lora_A' in param_name or 'lora_B' in param_name or 'lora_route' in param_name:
                        aggregated_results[client_idx][param_name] = param_value

        return aggregated_results

    def aggregation(self, route_aggregation: bool, params: List, lora_client_map=None, personal_dir=None) -> List[Dict]:
        if lora_client_map is not None:
            self.lora_client_map = lora_client_map

        if self.aggregation_choice == 'router_avg':
            from aggregation.router_avg import Router_Avg
            return Router_Avg(self, route_aggregation=True, params=params, lora_client_map=self.lora_client_map)
        elif self.aggregation_choice == 'fedavg':
            from aggregation.fedavg import FedAvg
            return FedAvg(self, params=params)
        elif self.aggregation_choice == 'fedsa':
            from aggregation.fedsa_lora import Global_A_Avg
            return Global_A_Avg(self, route_aggregation=True, params=params, lora_client_map=self.lora_client_map)
        elif self.aggregation_choice == 'only_B_avg':
            from aggregation.anti_fedsa_lora import Global_B_Avg
            return Global_B_Avg(self, route_aggregation=True, params=params, lora_client_map=self.lora_client_map)
        elif self.aggregation_choice == 'diff_rank':
            from aggregation.diff_rank_avg import DiffRank_B_Avg
            return DiffRank_B_Avg(self, route_aggregation=True, params=params)
        elif self.aggregation_choice == 'only_rank':
            from aggregation.only_rank_avg import OnlyRank_B_Avg
            return OnlyRank_B_Avg(self, route_aggregation=True, params=params)
        elif self.aggregation_choice == 'only_important':
            from aggregation.only_important import OnlyImportant_B_Avg
            return OnlyImportant_B_Avg(self, route_aggregation=True, params=params)
        elif self.aggregation_choice == 'router_rank':
            if personal_dir is not None:
                self.personal_dir = personal_dir
            else:
                raise ValueError(f"We dont have personal dir!")
            from aggregation.router_rank import Router_Rank_Avg
            return Router_Rank_Avg(self, route_aggregation=True, params=params)
        elif self.aggregation_choice == 'reweightA_rank':
            if personal_dir is not None:
                self.personal_dir = personal_dir
            else:
                raise ValueError(f"We dont have personal dir!")
            from aggregation.reweight_rank import ReweightARank_B_Avg
            return ReweightARank_B_Avg(self, route_aggregation=True, params=params)
        elif self.aggregation_choice == 'reweightB_rank':
            if personal_dir is not None:
                self.personal_dir = personal_dir
            else:
                raise ValueError(f"We dont have personal dir!")
            from aggregation.reweight_rank import ReweightBRank_B_Avg
            return ReweightBRank_B_Avg(self, route_aggregation=True, params=params)
        elif self.aggregation_choice == 'cluster_rank':
            if personal_dir is not None:
                self.personal_dir = personal_dir
            else:
                raise ValueError(f"We dont have personal dir!")
            from aggregation.cluster_rank import ClusterRank_B_Avg
            return ClusterRank_B_Avg(self, route_aggregation=True, params=params)
        elif self.aggregation_choice == 'aggA_fig':
            from aggregation.AggA_fig import Agg_A_Avg
            return Agg_A_Avg(self, route_aggregation=True, params=params, lora_client_map=self.lora_client_map)
        elif self.aggregation_choice == 'aggB_fig':
            from aggregation.AggB_fig import Agg_B_Avg
            return Agg_B_Avg(self, route_aggregation=True, params=params, lora_client_map=self.lora_client_map)
        else:
            raise ValueError(f"Unknown aggregation choice: {self.aggregation_choice}")


def load_B_only(proj_type, client_id, round_id, base_dir="./"):
    file_path = os.path.join(base_dir, f"{proj_type}_lora_B_client_{client_id}_{round_id}.npy")
    B = np.load(file_path).astype(np.float32)
    gc.collect()
    return B


def compute_lora_client_map(clients, round_idx, personal_dir="./", max_clusters=10, local_method='fedlease'):
    print("Computing LoRA client map based on B matrix similarity...")

    from sklearn.metrics import silhouette_score, davies_bouldin_score

    proj_types = ["query", "value"]
    if local_method == 'fedlease':
        from local.fedlease_mapping import compute_fedlease_lora_map
        return compute_fedlease_lora_map(clients, round_idx, personal_dir, max_clusters)
    elif local_method == 'fedalt':
        from local.fedalt_mapping import compute_fedalt_lora_map
        return compute_fedalt_lora_map(clients, round_idx, personal_dir)
    elif local_method == 'single-lora':
        return {0: list(range(len(clients)))}, 1
    elif local_method == 'ffa':
        return {0: list(range(len(clients)))}, 1
    else:
        raise ValueError(f"Unknown local_method: {local_method}")


def Local_Training_Init(
    client,
    clients = None,
    lr = None,
    local_epochs = None,
    batch_size = None,
    lora_client_map = None,
    local_method = None,
    round_idx = None
):
    if local_method == 'ffa':
        client.local_training(lr=lr, epochs=local_epochs, batch_size=128,
                            lora_client_map=lora_client_map, freezeA=True)
    elif local_method == 'single-lora':
        client.output_file=f"{client.cache_path}/temp_train_output"
        client.local_training(lr=lr, epochs=local_epochs, batch_size=128,
                            lora_client_map=lora_client_map)
    else:
        client.local_training(lr=lr, epochs=local_epochs, batch_size=128,
                            lora_client_map=lora_client_map)


def train_federated(
    dummy,
    clients,
    server,
    global_rounds,
    local_epochs,
    output_dir,
    lr=3e-4,
    round_warmup=1,
    max_clusters=10,
    task_info=None,
    client_datasets=None,
    local_method=None,
    aggregation_choice=None,
    args=None
):
    import os
    import json
    import datetime
    from tqdm import tqdm

    personal_dir = os.path.join(output_dir, "proposed_m2")
    os.makedirs(personal_dir, exist_ok=True)

    current_time = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    log_file = os.path.join(personal_dir, "training_log.txt")
    with open(log_file, "w") as f:
        f.write(f"[{current_time}] Starting Federated Training with Dummy Client\n")
        f.write(f"Total Rounds: {global_rounds}, Local Epochs: {local_epochs}, Warmup Rounds: {round_warmup}\n")
        f.write("-" * 50 + "\n")

    warmup_clients = clients

    all_client_scores = {client.client_id: [] for client in warmup_clients}

    lora_client_map = None
    saved_params = None
    optimal_n_clusters = None
    clustered_clients = None
    aggregated_params = None

    for round_idx in tqdm(range(global_rounds), desc="Global Rounds"):
        server.current_epoch = round_idx
        current_time = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with open(log_file, "a") as f:
            f.write(f"\n[{current_time}] Starting Global Round {round_idx + 1}/{global_rounds}\n")

        print(f"\nGlobal Round {round_idx + 1}/{global_rounds}")

        if round_idx < round_warmup:
            print(f"Running warmup phase (round {round_idx+1}/{round_warmup})")

            with open(log_file, "a") as f:
                f.write("Starting dummy client warmup\n")

            dummy.load_model()
            dummy.local_training(lr=lr, epochs=local_epochs, batch_size=128)
            dummy.unload_model()

            client_params = []
            for client in tqdm(warmup_clients, desc="Client Training (Warmup)"):
                with open(log_file, "a") as f:
                    f.write(f"Training Warmup Client {client.client_id} ({client.task_name})...\n")

                client.load_model()
                if round_idx > 0 and aggregated_params is not None:
                    client.load_params(aggregated_params[client.client_id])

                client.local_training(lr=lr, epochs=local_epochs, batch_size=128)
                params = client.get_lora_params_and_save_by_module(round_id=round_idx, personal_dir=personal_dir)
                client_params.append(params['params'])

                if (round_idx + 1) == round_warmup:
                    if saved_params is None:
                        saved_params = {}
                    saved_params[client.client_id] = params['params']

                client.unload_model()

            with open(log_file, "a") as f:
                f.write("Starting Server Aggregation (Warmup)...\n")

            agg_lora_client_map = None
            if (round_idx + 1) == round_warmup:
                with open(log_file, "a") as f:
                    f.write("Computing LoRA client mapping for clustering\n")

                lora_client_map, optimal_n_clusters = compute_lora_client_map(
                    warmup_clients,
                    round_idx,
                    personal_dir,
                    max_clusters=max_clusters,
                    local_method=local_method
                )
                agg_lora_client_map = lora_client_map

                with open(log_file, "a") as f:
                    f.write(f"LoRA client mapping computed: {lora_client_map}\n")
                    f.write(f"Optimal number of clusters: {optimal_n_clusters}\n")

                if task_info is not None and client_datasets is not None:
                    clustered_clients = []
                    for client_id in range(len(warmup_clients)):
                        client_task = task_info[client_id]["task_name"]
                        num_labels = task_info[client_id]["num_labels"]

                        client_cluster = None
                        for cluster_id, cluster_clients in lora_client_map.items():
                            if client_id in cluster_clients:
                                client_cluster = int(cluster_id)
                                break

                        if client_cluster is None:
                            print(f"Warning: Client {client_id} not found in any cluster. Assigning to cluster 0.")
                            client_cluster = 0

                        client = Client(
                            client_id=client_id,
                            task_name=client_task,
                            tokenizer=warmup_clients[client_id].tokenizer,
                            model_name=warmup_clients[client_id].model_name,
                            num_clients=len(warmup_clients),
                            rank=8,
                            lora_n=optimal_n_clusters,
                            adaptive=True,
                            cache_path=output_dir,
                            idx=client_cluster
                        )

                        client.set_dataset(client_datasets[client_id], num_labels)

                        clustered_clients.append(client)

                    clients = clustered_clients

                    server = Server(clients_num=len(clients), aggregation_choice=aggregation_choice, args=args)

                    with open(log_file, "a") as f:
                        f.write(f"Initialized {len(clients)} clustered clients with {optimal_n_clusters} LoRA modules\n")

            aggregated_params = server.aggregation_warmup(
                route_aggregation=True,
                params=client_params,
                lora_client_map=agg_lora_client_map
            )

            if (round_idx + 1) % 1 == 0:
                with open(log_file, "a") as f:
                    f.write(f"Performing warmup evaluation at round {round_idx + 1}\n")

                print(f"\nWarmup Round {round_idx + 1} Evaluation Scores:")
                round_scores = {}

                for client in warmup_clients:
                    client_id = client.client_id
                    client.load_model()
                    client.load_params(aggregated_params[client_id])

                    metrics = client.evaluate_model()
                    all_client_scores[client_id].append(metrics)
                    round_scores[client_id] = metrics

                    client.unload_model()

                summary_file = os.path.join(personal_dir, f"round_summary_{round_idx+1}.json")
                with open(summary_file, 'w') as f:
                    json.dump(round_scores, f, indent=2)

        else:
            print(f"Running clustered training phase (round {round_idx+1-round_warmup}/{global_rounds-round_warmup})")

            if clients is None:
                with open(log_file, "a") as f:
                    f.write("ERROR: Clustered clients not initialized. This should not happen.\n")
                raise RuntimeError("Clustered clients not initialized")

            if round_idx == round_warmup:
                with open(log_file, "a") as f:
                    f.write("Transitioning from warmup to clustered training\n")
                    f.write(f"LoRA client mapping: {lora_client_map}\n")

                for client in clients:
                    client.load_model()

                    if client.client_id in saved_params:
                        warmed_params = {}
                        client_group = client.idx

                        for name, param in saved_params[client.client_id].items():
                            if 'lora_A0' in name and client_group is not None:
                                new_name = name.replace('lora_A0', f'lora_A{client_group}')
                                warmed_params[new_name] = param
                            elif 'lora_B0' in name and client_group is not None:
                                new_name = name.replace('lora_B0', f'lora_B{client_group}')
                                warmed_params[new_name] = param
                            elif 'lora_route' in name:
                                continue
                            else:
                                warmed_params[name] = param

                        client.local_model.load_state_dict(warmed_params, strict=False)

                    client.unload_model()

            client_params = []
            for client in tqdm(clients, desc="Client Training (Clustered)"):
                with open(log_file, "a") as f:
                    f.write(f"Training Clustered Client {client.client_id} ({client.task_name})...\n")

                client.load_model()
                if round_idx > round_warmup and round_warmup > 0:
                    client.load_params(aggregated_params[client.client_id])

                Local_Training_Init(client, clients=clients, lr=lr, local_epochs=local_epochs,
                                    batch_size=128, lora_client_map=lora_client_map, local_method=local_method, round_idx=round_idx)

                params = client.get_lora_params()
                client_params.append(params['params'])

                client.unload_model()

            with open(log_file, "a") as f:
                f.write("Starting Server Aggregation (Clustered)...\n")
            aggregated_params = server.aggregation(
                route_aggregation=True,
                params=client_params,
                lora_client_map=lora_client_map,
                personal_dir=personal_dir
            )

            if (round_idx + 1) % 1 == 0:
                with open(log_file, "a") as f:
                    f.write(f"Performing clustered evaluation at round {round_idx + 1}\n")

                print(f"\nClustered Round {round_idx + 1} Evaluation Scores:")
                round_scores = {}

                for client in clients:
                    client_id = client.client_id
                    client.load_model()
                    client.load_params(aggregated_params[client_id])

                    metrics = client.evaluate_model()
                    all_client_scores[client_id].append(metrics)
                    round_scores[client_id] = metrics

                    client.unload_model()

                summary_file = os.path.join(personal_dir, f"round_summary_{round_idx+1}.json")
                with open(summary_file, 'w') as f:
                    json.dump(round_scores, f, indent=2)

        with open(log_file, "a") as f:
            current_time = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            f.write(f"[{current_time}] Completed Global Round {round_idx + 1}/{global_rounds}\n")
            f.write("-" * 50 + "\n")

    with open(os.path.join(personal_dir, "training_history.json"), 'w') as f:
        json.dump({
            "client_scores": all_client_scores,
            "optimal_n_clusters": optimal_n_clusters,
            "lora_client_map": {str(k): v for k, v in lora_client_map.items()} if lora_client_map else None
        }, f, indent=2)

    return all_client_scores

def check_for_epochs(local_epochs, global_rounds, local_method):
    return global_rounds, local_epochs

def generate_output_dir(args, base_dir="./output", client_num=16, aggregation_choice="router_avg", local_method="fedlease", round_warmup=5, lr=3e-3):
    output_dir = base_dir + f"{client_num}"
    output_dir = os.path.join(output_dir, f"{aggregation_choice}")
    output_dir = os.path.join(output_dir, f"{local_method}_{round_warmup}_lr{lr}_epochs{args.global_rounds}_beta{args.beta}")
    if aggregation_choice in ['diff_rank', 'only_rank']:
        output_dir = os.path.join(output_dir, f"diff_lambda{args.diff_lambda}_subspace_rank{args.subspace_rank}")
    if aggregation_choice in ['router_rank']:
        output_dir = os.path.join(output_dir, f"diff_lambda{args.diff_lambda}_subspace_rank{args.subspace_rank}_topk{args.topk}")
    return output_dir

def main():
    args = parse_args()
    task_name_list = []
    task_pool = [task.strip().lower() for task in args.task_pool.split(",") if task.strip()]
    if not task_pool:
        raise ValueError("task_pool must contain at least one task")
    if args.task_nums % len(task_pool) != 0:
        raise ValueError(f"task_nums={args.task_nums} must be divisible by number of tasks={len(task_pool)}")

    num_per_task = args.task_nums // len(task_pool)
    for task in task_pool:
        task_name_list.extend([task] * num_per_task)
    model_name = "roberta-large"
    output_dir = f"./output/{'-'.join(task_pool)}"

    client_num = len(task_name_list)
    global_rounds = args.global_rounds
    alpha = 100000
    train_samples_per_client = 1000
    test_samples_per_client = 200
    max_clusters = 2

    aggregation_choice = args.aggregation
    local_method = args.local_method
    round_warmup = args.round_warmup
    lr = args.lr

    global_rounds, local_epochs = check_for_epochs(args.local_epochs, global_rounds, args.local_method)

    print(f"Using aggregation={aggregation_choice}, local_method={local_method}, round_warmup={round_warmup}")

    print(f"Running federated learning with multi-task datasets: {task_name_list}")
    print(f"Number of clients: {client_num}")

    print(f"Running federated learning with multi-task datasets: {task_name_list}")
    print(f"Number of clients: {client_num}")

    output_dir = generate_output_dir(args, base_dir=output_dir, client_num=client_num, aggregation_choice=aggregation_choice, local_method=local_method, round_warmup=round_warmup, lr=lr)
    os.makedirs(output_dir, exist_ok=True)

    from transformers import AutoTokenizer
    tokenizer = AutoTokenizer.from_pretrained(model_name, cache_dir=get_model_cache_dir())

    client_datasets, task_info = partition_multi_task_dataset(
        task_name_list=task_name_list,
        tokenizer=tokenizer,
        alpha=alpha,
        beta=args.beta,
        train_samples_per_client=train_samples_per_client,
        test_samples_per_client=test_samples_per_client,
        seed=42
    )

    dummy_task = task_name_list[0]
    dummy_num_labels = task_info[0]["num_labels"]

    dummy = WarmupClient(
        client_id=client_num,
        task_name=dummy_task,
        tokenizer=tokenizer,
        model_name=model_name,
        num_clients=client_num,
        rank=8,
        cache_path=output_dir
    )
    dummy.set_dataset(client_datasets[0], dummy_num_labels)

    warmup_clients = []
    for client_id in range(client_num):
        client_task = task_info[client_id]["task_name"]
        num_labels = task_info[client_id]["num_labels"]

        client = WarmupClient(
            client_id=client_id,
            task_name=client_task,
            tokenizer=tokenizer,
            model_name=model_name,
            num_clients=client_num,
            rank=8,
            cache_path=output_dir
        )
        client.set_dataset(client_datasets[client_id], num_labels)
        warmup_clients.append(client)

    warmup_server = Server(clients_num=len(warmup_clients), aggregation_choice=aggregation_choice, args=args)

    train_result = train_federated(
        dummy=dummy,
        clients=warmup_clients,
        server=warmup_server,
        global_rounds=global_rounds,
        local_epochs=local_epochs,
        output_dir=output_dir,
        lr=lr,
        round_warmup=round_warmup,
        max_clusters=max_clusters,
        task_info=task_info,
        client_datasets=client_datasets,
        local_method=local_method,
        aggregation_choice=aggregation_choice,
        args=args
    )

    print("\nTraining completed!")
    print("Final Evaluation Scores for each client:", train_result)


if __name__ == "__main__":
    main()
