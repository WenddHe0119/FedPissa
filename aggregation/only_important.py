import torch
from typing import List, Dict, Any, Optional

@torch.no_grad()
def OnlyImportant_B_Avg(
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


        return {}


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
                diff_proj = amplified_diff[k] * 1/num_clients
                diff_B0_sum[k] += diff_proj
            else:
                diff_B0_sum[k] += amplified_diff[k] * 1/num_clients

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
