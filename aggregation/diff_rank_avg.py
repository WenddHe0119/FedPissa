import torch
from typing import List, Dict, Any, Optional

@torch.no_grad()
def DiffRank_B_Avg(
    self,
    route_aggregation: bool,
    params: List[Dict[str, torch.Tensor]],
) -> List[Dict[str, torch.Tensor]]:
    """
    Diff-Rank Averaging（仅对 LoRA-B0 聚合并做差异增强 + 弱相关子空间投影）
    - 与 Global_B_Avg 相同的输入输出风格（params in / params out）
    - 仅覆盖 'lora_B0'（或兼容 '_b_' 命名）键
    """
    subspace_rank = self.subspace_rank if hasattr(self, 'subspace_rank') else 1
    diff_lambda = self.diff_lambda if hasattr(self, 'diff_lambda') else 1.
    alpha = self.alpha if hasattr(self, 'alpha') else 1.0
    eps = self.eps if hasattr(self, 'eps') else 1e-6


    if params is None or len(params) == 0:
        return []

    gpu_params: List[Dict[str, torch.Tensor]] = [
        {k: v.to(self.device) for k, v in client_params.items()}
        for client_params in params
    ]
    num_clients = len(gpu_params)
    aggregated_results = [{} for _ in range(num_clients)]
    param_names = list(gpu_params[0].keys())

    def is_lora_A0(k: str) -> bool:
        return 'lora_A0' in k

    def is_lora_B0(k: str) -> bool:
        return 'lora_B0' in k

    B0_keys = [k for k in param_names if is_lora_B0(k)]
    if len(B0_keys) == 0:
        return gpu_params

    avg_B0: Dict[str, torch.Tensor] = {
        k: torch.zeros_like(gpu_params[0][k], dtype=torch.float32) for k in B0_keys
    }

    w = 1 / num_clients
    for i in range(num_clients):
        for k in B0_keys:
            avg_B0[k] += gpu_params[i][k].detach().float() * w

    prev_B0 = getattr(self, "_prev_B0_cache", None)
    if (prev_B0 is None) or (not isinstance(prev_B0, dict)):
        prev_B0 = {k: v.clone() for k, v in avg_B0.items()}

    A0_per_client: List[Dict[str, torch.Tensor]] = []
    for i in range(num_clients):
        A0_i = {k: v.detach().float().clone() for k, v in gpu_params[i].items() if is_lora_A0(k)}
        A0_per_client.append(A0_i)

    def build_weak_space_for_except(except_index: int) -> Dict[str, torch.Tensor]:
        """
        对除 except_index 外的客户端 A0 做加权平均的 A A^T，SVD 后取“弱相关”子空间投影
        返回的键与 B0 对齐：'lora_A0' -> 'lora_B0'
        """
        aaT_sum: Dict[str, torch.Tensor] = {}
        for j in range(num_clients):
            if j == except_index:
                continue
            A0_j = A0_per_client[j]
            if not A0_j:
                continue
            wj = 1 / (num_clients - 1)
            for k, A in A0_j.items():
                M = A @ A.T
                if k not in aaT_sum:
                    aaT_sum[k] = torch.zeros_like(M, dtype=torch.float32, device=M.device)
                aaT_sum[k] += wj * M.float()

        proj: Dict[str, torch.Tensor] = {}
        for kA, M in aaT_sum.items():
            U, S, Vh = torch.linalg.svd(M.float(), full_matrices=False)
            if subspace_rank < U.shape[1]:
                P = U[:, subspace_rank:] @ U[:, subspace_rank:].T
            else:
                P = torch.zeros_like(M, dtype=torch.float32)
            if 'lora_A0' in kA.lower():
                kB = kA.replace('lora_A0', 'lora_B0')
            else:
                kB = kA
            proj[kB] = P
        return proj

    diff_B0_sum: Dict[str, torch.Tensor] = {k: torch.zeros_like(v, dtype=torch.float32) for k, v in avg_B0.items()}

    for i in range(num_clients):
        B0_i = {k: gpu_params[i][k].detach().float().clone() for k in B0_keys}

        amplified_diff: Dict[str, torch.Tensor] = {}
        for k in B0_keys:
            delta = (avg_B0[k] - B0_i[k])
            grad_like = (B0_i[k] - prev_B0[k])
            sensitivity = torch.abs(grad_like) ** 2 + eps
            amplified = torch.sign(delta) * (torch.abs(delta) + eps) ** alpha
            amplified_diff[k] = amplified * sensitivity

        proj_dict = build_weak_space_for_except(i)

        for k in B0_keys:
            if k in proj_dict:
                diff_proj = amplified_diff[k] @ proj_dict[k]
                diff_B0_sum[k] += diff_proj
            else:
                diff_B0_sum[k] += amplified_diff[k]

    final_B0: Dict[str, torch.Tensor] = {k: (avg_B0[k] + diff_lambda * diff_B0_sum[k]).to(dtype=params[0][k].dtype)
                                         for k in B0_keys}

    for i in range(num_clients):
        for k, v in gpu_params[i].items():
            if is_lora_B0(k):
                aggregated_results[i][k] = final_B0[k]
            else:
                aggregated_results[i][k] = v

    self._prev_B0_cache = {k: t.detach().clone() for k, t in final_B0.items()}

    return aggregated_results
