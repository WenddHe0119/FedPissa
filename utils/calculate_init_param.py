import torch
import numpy as np
from typing import List, Dict, Any, Optional

def _build_client_vectors(params_list: List[Dict[str, torch.Tensor]], key_substr: str, device: torch.device):
    """
    为 key_substr (如 'lora_A' 或 'lora_B') 构建每个 client 的扁平向量（torch.Tensor, device）。
    对缺失的参数或不同 shape 做 0 padding 保证长度一致。
    返回: (client_indices, vectors_list, used_names)
    """
    all_names = sorted({name for p in params_list for name in p.keys() if key_substr in name})
    if not all_names:
        return [], [], []

    per_name_maxlen = {}
    for name in all_names:
        maxlen = 0
        for p in params_list:
            t = p.get(name)
            if t is None:
                continue
            flatlen = int(t.numel())
            if flatlen > maxlen:
                maxlen = flatlen
        per_name_maxlen[name] = maxlen

    vectors = []
    client_indices = list(range(len(params_list)))
    total_len = sum(per_name_maxlen.values()) if per_name_maxlen else 0
    for p in params_list:
        parts = []
        for name in all_names:
            maxlen = per_name_maxlen[name]
            t = p.get(name)
            if t is None:
                if maxlen == 0:
                    continue
                parts.append(torch.zeros(maxlen, device=device))
            else:
                flat = t.to(device).detach().view(-1).float()
                if flat.numel() < maxlen:
                    pad = torch.zeros(maxlen - flat.numel(), device=device, dtype=flat.dtype)
                    parts.append(torch.cat([flat, pad], dim=0))
                else:
                    parts.append(flat)
        if parts:
            vectors.append(torch.cat(parts, dim=0))
        else:
            vectors.append(torch.zeros(total_len, device=device))
    return client_indices, vectors, all_names


def _cosine_similarity_matrix(vectors: List[torch.Tensor]) -> np.ndarray:
    if not vectors:
        return np.array([[]])
    mat = torch.stack([v / (v.norm() + 1e-12) for v in vectors], dim=0)
    sim = (mat @ mat.t()).cpu().numpy()
    return sim


def _mean_offdiag(sim: np.ndarray) -> float:
    if sim is None or sim.size == 0:
        return -1.0
    n = sim.shape[0]
    if n <= 1:
        return -1.0
    tri_idx = np.triu_indices(n, k=1)
    vals = sim[tri_idx]
    if vals.size == 0:
        return -1.0
    return float(np.mean(vals))


def _build_flat_vectors(params_list: List[Dict[str, torch.Tensor]], key_substr: str, device: torch.device = torch.device("cpu")):
    """
    为 key_substr ('lora_A' 或 'lora_B') 构建每个 client 的扁平向量（torch.Tensor, device）。
    - params_list: 每项为 name->tensor 或 {"params": {..}} 的字典
    返回 (vectors, used_names)
    """
    all_names = sorted({name for entry in params_list
                        for name in (entry.get("params", entry) if isinstance(entry, dict) else {})
                        if key_substr in name})
    if not all_names:
        return [], []

    per_name_maxlen = {}
    for name in all_names:
        maxlen = 0
        for entry in params_list:
            pmap = entry.get("params", entry) if isinstance(entry, dict) else entry
            t = pmap.get(name)
            if t is None:
                continue
            maxlen = max(maxlen, int(t.numel()))
        per_name_maxlen[name] = maxlen

    vectors = []
    for entry in params_list:
        pmap = entry.get("params", entry) if isinstance(entry, dict) else entry
        parts = []
        for name in all_names:
            maxlen = per_name_maxlen[name]
            t = pmap.get(name)
            if t is None:
                if maxlen > 0:
                    parts.append(torch.zeros(maxlen, device=device, dtype=torch.float32))
                else:
                    continue
            else:
                arr = t.detach().to(device).view(-1).float()
                if arr.numel() < maxlen:
                    pad = torch.zeros(maxlen - arr.numel(), device=device, dtype=arr.dtype)
                    parts.append(torch.cat([arr, pad], dim=0))
                else:
                    parts.append(arr)
        if parts:
            vectors.append(torch.cat(parts, dim=0))
        else:
            total_len = sum(per_name_maxlen.values())
            vectors.append(torch.zeros(total_len, device=device, dtype=torch.float32))
    return vectors, all_names


def calculate_init_param_similarity(init_params_list: List[Dict[str, torch.Tensor]]) -> Dict[str, Any]:
    """
    传入 init_params_list: List[Dict[str, torch.Tensor]]（或每项包含 "params" 子字典）,
    计算每个客户端对于 lora_A 和 lora_B 的客户端间平均相似度（不包含自身）。
    返回字典:
      {
        "simA_mean": List[float] or [],
        "simB_mean": List[float] or [],
        "simA_matrix": nested list or None,
        "simB_matrix": nested list or None
      }
    """
    device = torch.device("cuda")

    _, vecs_A, _ = _build_client_vectors(init_params_list, "lora_A", device)
    _, vecs_B, _ = _build_client_vectors(init_params_list, "lora_B", device)

    simA = _cosine_similarity_matrix(vecs_A)
    simB = _cosine_similarity_matrix(vecs_B)

    simA_mean = _mean_offdiag(simA)
    simB_mean = _mean_offdiag(simB)

    return {
        "simA_mean": simA_mean,
        "simB_mean": simB_mean
    }
