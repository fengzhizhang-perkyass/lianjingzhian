"""Generate Ethereum scoring indexes once, or verify an already scored batch."""

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.eth_scoring import BUILTIN, ScoreService, prepare
from src.eth_scoring.events import CASE


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--folder", type=Path, default=BUILTIN)
    parser.add_argument("--train", action="store_true", help="首次建库时用内置弱标注训练模型")
    parser.add_argument("--verify", action="store_true", help="仅检查评分和证据索引")
    args = parser.parse_args()
    if args.train and args.verify:
        parser.error("--train 与 --verify 互斥")
    if not args.verify:
        prepare(args.folder, print, train=args.train)
    service = ScoreService(args.folder)
    print("建模特征数", len(service.manifest["schema"]), "模型", service.model_id, "规则", service.rule_id)
    for a in service.assets:
        page = service.queue("address", None, 0, 5)
        tx = service.queue("transfer", a, 0, 5)
        for row in page["items"]:
            summary = service.analyze(row["address"])
            if (
                summary["score"] != max(summary["adjusted_score"], summary["behavior_score"])
                or summary["score"] != row["score"]
            ):
                raise ValueError("综合风险计算或排序与证据不一致")
        for row in tx["items"]:
            detail = service.event(a, row["event_id"])
            if any(detail[k] != v for k, v in row.items() if k != "rules"):
                raise ValueError("事件检索与原始队列不一致")
        print(a, "可评分地址", page["total"], "正额事件", tx["total"])
    if args.folder.resolve() == BUILTIN.resolve():
        case = service.analyze(CASE)
        print(
            json.dumps(
                {
                    k: case[k]
                    for k in (
                        "address",
                        "rank",
                        "score",
                        "model_score",
                        "adjusted_score",
                        "behavior_score",
                        "confidence",
                        "activity",
                        "additivity_residual",
                    )
                },
                ensure_ascii=False,
            )
        )


if __name__ == "__main__":
    main()
