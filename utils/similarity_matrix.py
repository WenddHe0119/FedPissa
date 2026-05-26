import numpy as np
import torch
from typing import List, Dict, Any, Optional


def _compute_sim_for_key(client_params_list: List[Dict[str, Any]], key_substr: str, include_keys: Optional[List[str]] = None) -> Optional[List[List[float]]]:
    """
    提取包含 key_substr 的参数向量，计算客户端间余弦相似度矩阵。
    返回 None 表示没有有效客户端数据；否则返回二维 list (n_valid x n_valid)。
    """
    vecs = []
    valid_indices = []

    for idx, c in enumerate(client_params_list):
        try:
            pmap = c.get("params", c)
            parts = []
            for name in sorted(pmap.keys()):
                if key_substr in name:
                    v = pmap[name]
                    if isinstance(v, torch.Tensor):
                        arr = v.detach().cpu().float().reshape(-1).numpy()
                    else:
                        arr = np.asarray(v).reshape(-1)
                    parts.append(arr)
            if len(parts) == 0:
                continue
            vec = np.concatenate(parts, axis=0)
            vecs.append(vec)
            valid_indices.append(idx)
        except Exception:
            continue

    n = len(vecs)
    if n == 0:
        return None

    max_len = max(v.shape[0] for v in vecs)
    arr = np.zeros((n, max_len), dtype=np.float32)
    for i, v in enumerate(vecs):
        arr[i, : v.shape[0]] = v

    norms = np.linalg.norm(arr, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    arr_norm = arr / norms
    sim = np.matmul(arr_norm, arr_norm.T)
    return sim.tolist()


def compute_similarity_map(client_params_list: List[Dict[str, Any]], round_idx: Optional[int] = None, include_keys: Optional[List[str]] = None) -> Dict[str, List[List[float]]]:
    """
    分别计算 A 矩阵和 B 矩阵的相似度，返回 dict:
      { "<round>_loraA": matrix_or_none, "<round>_loraB": matrix_or_none }
    只有存在有效数据的键会被包含在返回值中。
    """
    key_suffix_A = "loraA"
    key_suffix_B = "loraB"
    key_prefix = str(int(round_idx)) if round_idx is not None else "-1"

    result: Dict[str, List[List[float]]] = {}

    simA = _compute_sim_for_key(client_params_list, "lora_A", include_keys)
    if simA is not None:
        result[f"{key_prefix}_{key_suffix_A}"] = simA

    simB = _compute_sim_for_key(client_params_list, "lora_B", include_keys)
    if simB is not None:
        result[f"{key_prefix}_{key_suffix_B}"] = simB

    return result


def update_analysis_with_similarity(client_params_list: List[Dict[str, Any]],
                                    analysis_data: Optional[Dict[str, Any]] = None,
                                    round_idx: Optional[int] = None,
                                    include_keys: Optional[List[str]] = None) -> Dict[str, Any]:
    """
    计算本轮 A/B 相似度并合并到 analysis_data["similarity_matrix"]。
    返回更新后的 analysis_data（不改变其它字段）。
    """
    if analysis_data is None:
        analysis_data = {}

    try:
        sim_map = compute_similarity_map(client_params_list, round_idx=round_idx, include_keys=include_keys)
    except Exception:
        sim_map = {}

    if not sim_map:
        return analysis_data

    existing = analysis_data.get("similarity_matrix")
    if existing is None:
        analysis_data["similarity_matrix"] = sim_map
    elif isinstance(existing, dict):
        existing.update(sim_map)
        analysis_data["similarity_matrix"] = existing
    else:
        try:
            normalized = {"-1": existing} if not isinstance(existing, dict) else existing
            normalized.update(sim_map)
            analysis_data["similarity_matrix"] = normalized
        except Exception:
            analysis_data["similarity_matrix"] = sim_mapa["similarity_matrix"] = sim_map


    return analysis_data
