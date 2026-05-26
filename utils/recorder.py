import os
import json
from typing import Any, Dict, Optional
import numpy as np

try:
    import matplotlib.pyplot as plt
    import seaborn as sns
    _HAS_PLOTTING = True
except Exception:
    _HAS_PLOTTING = False


def _json_safe(obj):
    if isinstance(obj, (np.floating, float)):
        return float(obj)
    if isinstance(obj, (np.integer, int)):
        return int(obj)
    if isinstance(obj, np.ndarray):
        return obj.tolist()
    raise TypeError


class ExperimentRecorder:
    """
    简单实验记录器。
    - 保存每轮 analysis_data 与 client_metrics 为 JSON 文件
    - 若 analysis_data 包含 "similarity_matrix"，则绘制热力图并保存（若可用）
    """

    def __init__(self, output_root: str, aggregation_choice: Optional[str] = None, save_plots: bool = True):
        self.output_root = os.path.abspath(output_root)
        os.makedirs(self.output_root, exist_ok=True)
        self.aggregation_choice = aggregation_choice or "agg"
        self.save_plots = save_plots and _HAS_PLOTTING
        self.history = []

    def _save_json(self, fname: str, obj: Any):
        path = os.path.join(self.output_root, fname)
        with open(path, "w") as f:
            json.dump(obj, f, indent=2, default=_json_safe)

    def _plot_similarity(self, sim_matrix, round_idx: int) -> Optional[str]:
        if not self.save_plots:
            return None
        try:
            sim = np.array(sim_matrix)
            plt.figure(figsize=(6, 5))
            sns.heatmap(sim, cmap="viridis", square=True)
            title = f"similarity_round_{round_idx}_{self.aggregation_choice}"
            plt.title(title)
            fname = f"similarity_round_{round_idx}_{self.aggregation_choice}.png"
            fpath = os.path.join(self.output_root, fname)
            plt.savefig(fpath, bbox_inches="tight", dpi=150)
            plt.close()
            return fpath
        except Exception:
            return None

    def recoder(self, analysis_data: Dict[str, Any], client_metrics: Optional[Dict[int, Dict]] = None):
        """
        新的记录接口 `recoder`：
        - 接收一个 analysis_data 字典，其中若含有键 "similarity_matrix"，
          则其 value 应为一个 dict，格式 { round_idx: similarity_matrix, ... }。
        - 会为每个 round_idx 生成单独的记录条目并保存 round_{round_idx}_analysis.json，
          并对每个相似度矩阵绘制热力图（若可用）。
        - client_metrics 可以为每个 round 提供对应评估结果（可选），
          若传入为 dict 且包含按 round 的子字典，会尝试匹配 round。
        """
        sim_map = {}
        if isinstance(analysis_data, dict):
            sim_map = analysis_data.get("similarity_matrix") or {}
            if sim_map is None:
                sim_map = {}
            elif not isinstance(sim_map, dict):
                sim_map = { -1: sim_map }
        else:
            sim_map = {}

        per_round_metrics = client_metrics if isinstance(client_metrics, dict) else {}

        for round_key, sim_matrix in sim_map.items():
            try:
                round_idx = int(round_key)
            except Exception:
                round_idx = round_key

            entry = {
                "round": int(round_idx) if isinstance(round_idx, (int, np.integer)) else round_idx,
                "analysis_data": {},
                "client_metrics": per_round_metrics.get(round_idx, {}) if isinstance(per_round_metrics, dict) else {}
            }

            for k, v in (analysis_data.items() if isinstance(analysis_data, dict) else []):
                if k == "similarity_matrix":
                    entry["analysis_data"]["similarity_matrix"] = sim_matrix
                else:
                    entry["analysis_data"][k] = v

            try:
                self._save_json(f"round_{round_idx}_analysis.json", entry)
            except Exception:
                pass

            img_path = None
            try:
                img_path = self._plot_similarity(sim_matrix, round_idx)
            except Exception:
                img_path = None
            if img_path:
                entry["analysis_data"]["similarity_image"] = os.path.basename(img_path)

            self.history.append(entry)
        if not sim_map:
            entry = {
                "round": -1,
                "analysis_data": analysis_data or {},
                "client_metrics": client_metrics or {}
            }
            try:
                self._save_json("round_unlabeled_analysis.json", entry)
            except Exception:
                pass
            self.history.append(entry)

    def finalize(self):
        """保存整个历史记录并把 similarity_matrix（如果有）存入 Excel（以 aggregation_choice 命名）。"""
        self._save_json("recorded_history.json", self.history)

        sim_entries = []
        for entry in self.history:
            rd = entry.get("round")
            analysis = entry.get("analysis_data", {})
            if isinstance(analysis, dict) and "similarity_matrix" in analysis:
                sim = analysis["similarity_matrix"]
                sim_entries.append((rd, sim))

        if not sim_entries:
            return

        try:
            import pandas as pd
            excel_name = f"{self.aggregation_choice}_similarity.xlsx"
            excel_path = os.path.join(self.output_root, excel_name)
            with pd.ExcelWriter(excel_path, engine="openpyxl") as writer:
                for round_idx, sim in sim_entries:
                    try:
                        df = pd.DataFrame(sim)
                        sheet_name = f"round_{int(round_idx)}"
                        sheet_name = sheet_name[:31]
                        df.to_excel(writer, sheet_name=sheet_name, index=False)
                    except Exception:
                        continue
        except Exception:
            for round_idx, sim in sim_entries:
                try:
                    csv_name = f"{self.aggregation_choice}_similarity_round_{int(round_idx)}.csv"
                    csv_path = os.path.join(self.output_root, csv_name)
                    np.savetxt(csv_path, np.array(sim), delimiter=",")
                except Exception:
                    try:
                        np.save(os.path.join(self.output_root, f"{self.aggregation_choice}_similarity_round_{int(round_idx)}.npy"), np.array(sim))
                    except Exception:
                        pass
