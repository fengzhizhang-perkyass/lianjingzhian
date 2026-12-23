"""One-off weak-label CPU training. The inference/import path never calls fit()."""

from pathlib import Path
import os
from hashlib import sha256
import json
import numpy as np
from .features import schema, mask_features, F, ASSETS
from .events import EXCLUDED, save_json

SEED = 20261222
ROOT = Path(__file__).resolve().parents[2] / "artifacts/ethereum_offline"
MODEL = ROOT / ("scoring_candidate/model" if os.getenv("ETH_CANDIDATE") == "1" else "model")


def digest(p):
    with p.open("rb") as f:
        return sha256(f.read()).hexdigest()


def fit(folder, progress=print, model_folder=MODEL):
    import lightgbm as lgb
    from sklearn.metrics import average_precision_score, precision_recall_curve, confusion_matrix
    from sklearn.model_selection import train_test_split

    progress("按独立地址划分弱标注训练、验证与测试样本")
    folder = Path(folder)
    model_folder.mkdir(exist_ok=True, parents=True)
    x = np.load(folder / "features.npy", mmap_mode="r")
    addresses = np.load(folder / "addresses.npy", mmap_mode="r")
    labels = np.load(folder / "labels.npy")
    risk, phishing, service, contract, other, known = labels.astype(bool).T
    excluded = np.isin(addresses, np.array(sorted(EXCLUDED), dtype="S42"))
    if not np.all(x[:, [0, len(F), 2 * len(F)]] == 1):
        raise ValueError("首训需三资产齐全")
    counts = np.column_stack([x[:, i * len(F) + F["in_n"]] + x[:, i * len(F) + F["out_n"]] for i in range(3)])
    active = counts.sum(axis=1) > 0
    cover = (counts > 0) @ np.array([1, 2, 4])
    level = np.digitize(counts.sum(axis=1), [2, 4, 10, 30, 100])
    strata = contract.astype(int) * 100 + cover * 10 + level
    pos = active & phishing & ~service & ~other & ~excluded
    bg = active & ~risk & ~service & ~excluded
    rng = np.random.default_rng(SEED)
    ids = list(np.flatnonzero(pos))
    counts_by_stratum = {}
    for st in np.unique(strata[active]):
        candidates = np.flatnonzero(bg & (strata == st))
        npos = np.count_nonzero(pos & (strata == st))
        take = min(len(candidates), max(60, 12 * npos))
        ids.extend(rng.choice(candidates, size=take, replace=False))
        counts_by_stratum[int(st)] = {
            "positives": int(npos),
            "background": int(take),
            "available_background": len(candidates),
        }
    ids = np.asarray(ids)
    fit_ids, held = train_test_split(ids, test_size=0.30, stratify=pos[ids], random_state=SEED)
    valid, test = train_test_split(held, test_size=0.50, stratify=pos[held], random_state=SEED + 1)
    # Keep the historical validation and test cohorts fixed. Enlarge training
    # only with unused, stratified weak background examples.
    old_n = len(fit_ids)
    unused_bg = bg.copy()
    unused_bg[ids] = False
    maxi = np.stack([x[:, i * len(F) + F["in_max"]] for i in range(3)], axis=1)
    large = (maxi >= np.array([1e6, 1e6, 1000])).any(axis=1)
    choices = [
        np.flatnonzero(unused_bg & large),
        np.flatnonzero(unused_bg & ~large & (counts.sum(axis=1) == 1)),
        np.flatnonzero(active & ~risk & service & ~excluded & large),
    ]
    extras = [
        rng.choice(c, size=min(len(c), limit), replace=False) for c, limit in zip(choices, [1200, 1500, 300])
    ]
    fit_ids = np.concatenate([fit_ids, *extras])
    assert not set(test) & set(fit_ids) and not set(test) & set(valid)
    np.savez_compressed(
        model_folder / "partitions.npz",
        train=addresses[fit_ids],
        validation=addresses[valid],
        test=addresses[test],
        positive=addresses[pos],
    )
    y = pos.astype(int)
    xx = []
    yy = []
    for m in range(1, 8):
        part = fit_ids[cover[fit_ids] & m > 0]
        if m != 7:
            part = rng.choice(part, size=len(part) // 3, replace=False)
        xx.append(mask_features(x[part], m))
        yy.append(y[part])
    xx = np.vstack(xx)
    yy = np.concatenate(yy)
    progress(f"CPU 拟合 LightGBM，训练地址 {len(fit_ids):,} 个，含覆盖组合共 {len(xx):,} 条")
    feat_names = [a["key"] for a in schema()]
    train = lgb.Dataset(xx, label=yy, feature_name=feat_names, free_raw_data=False)
    val = lgb.Dataset(x[valid], label=y[valid], reference=train, free_raw_data=False)
    params = {
        "objective": "binary",
        "metric": "average_precision",
        "learning_rate": 0.055,
        "num_threads": 3,
        "seed": SEED,
        "lambda_l2": 4,
        "min_data_in_leaf": 30,
        "feature_fraction": 0.85,
        "verbosity": -1,
        "deterministic": True,
        "force_col_wise": True,
        "device_type": "cpu",
    }
    best = -1.0
    choices = []
    for leaves in (15, 31):
        booster = lgb.train(
            dict(params, num_leaves=leaves),
            train,
            num_boost_round=320,
            valid_sets=[val],
            callbacks=[lgb.early_stopping(32, verbose=False)],
        )
        p = booster.predict(x[valid], num_threads=3)
        ap = float(average_precision_score(y[valid], p))
        choices.append(dict(leaves=leaves, validation_ap=ap, trees=booster.best_iteration))
        if ap > best:
            best = ap
            model = booster
            prec, rec, thresholds = precision_recall_curve(y[valid], p)
            threshold = float(thresholds[np.argmax((2 * prec * rec / np.maximum(prec + rec, 1e-15))[:-1])])
    model.save_model(str(model_folder / "address.txt"))

    def evaluate(selected, m):
        z = mask_features(x[selected], m)
        p = model.predict(z, num_threads=3)
        truth = y[selected]
        tn, fp, fn, tp = map(int, confusion_matrix(truth, p >= threshold, labels=[0, 1]).ravel())
        return dict(
            addresses=len(p),
            positives=int(truth.sum()),
            true_positive=tp,
            false_positive=fp,
            true_negative=tn,
            false_negative=fn,
            precision=tp / max(1, tp + fp),
            recall=tp / max(1, tp + fn),
            f1=2 * tp / max(1, 2 * tp + fp + fn),
            ap=float(average_precision_score(truth, p)) if truth.any() else None,
            missing_rate=float(np.isnan(z).mean()),
            mean_score=float(p.mean() * 100),
        )

    combos = {}
    for m in range(1, 8):
        sub = test[(cover[test] & m) > 0]
        name = "+".join(k for j, k in enumerate(ASSETS) if m & (1 << j))
        if len(sub):
            combos[name] = evaluate(sub, m)
    unused = np.setdiff1d(np.flatnonzero(bg), np.r_[ids, fit_ids])
    alt = np.r_[test[pos[test]], rng.choice(unused, min(len(unused), int((~pos[test]).sum())), replace=False)]
    svc = np.setdiff1d(np.flatnonzero(active & service & ~excluded & ~risk), fit_ids)
    baseline = float(np.median(model.predict(x[fit_ids], num_threads=3)) * 100)
    report = {
        "task": "以太坊短窗口地址风险排序，弱标注钓鱼角色与活动背景样本对照",
        "model_id": digest(model_folder / "address.txt"),
        "schema": schema(),
        "confidence_baseline": baseline,
        "reference_scope": "无监督统计分位按本批次同币种、角色及活跃度建立，整个离线观察窗共享无标签交易图。标签只参与样本分层与业务角色分组。",
        "extra_background": dict(
            old_train=old_n, large=len(extras[0]), single=len(extras[1]), service=len(extras[2])
        ),
        "seed": SEED,
        "config": params,
        "candidates": choices,
        "selected_trees": model.best_iteration,
        "threshold": threshold,
        "threshold_source": "max validation F1",
        "selection": "validation AP",
        "strata": counts_by_stratum,
        "label_policy": "仅明确钓鱼角色且有正金额活动，排除服务、其他风险冲突、案件核心地址及零地址；背景并非已证实正常。标签仅用于训练目标与分层。",
        "source_policy": "离线观察窗口的弱标注对照，标签可晚于交易时间，非实时预测或实际洗钱概率。训练与验证、测试中心地址互斥，共用无标签交易图。",
        "label_counts": {
            "event_addresses": len(x),
            "risk": int(risk.sum()),
            "phishing": int(phishing.sum()),
            "eligible_positive": int(pos.sum()),
            "excluded_case_or_zero": int(excluded.sum()),
            "service": int(service.sum()),
            "poison_or_sanction": int(other.sum()),
        },
        "train": {"addresses": len(fit_ids), "positives": int(y[fit_ids].sum()), "augmented": len(xx)},
        "validation": evaluate(valid, 7),
        "test": combos["USDT+USDC+ETH"],
        "asset_coverage_tests": combos,
        "alternate_background_test": evaluate(alt, 7),
        "heldout_service_review": {
            "addresses": len(svc),
            "flagged": int((model.predict(x[svc], num_threads=3) >= threshold).sum()) if len(svc) else 0,
        },
        "excluded_addresses": sorted(EXCLUDED),
        "partitions_sha256": digest(model_folder / "partitions.npz"),
    }
    save_json(model_folder / "evaluation.json", report)
    progress("独立测试 " + json.dumps(report["test"]))
    return report


def load_model(folder=MODEL):
    import lightgbm as lgb

    manifest = json.loads((folder / "evaluation.json").read_text())
    if digest(folder / "address.txt") != manifest["model_id"] or manifest["schema"] != schema():
        raise ValueError("地址模型或特征契约校验失败")
    return lgb.Booster(model_file=str(folder / "address.txt")), manifest


def score_addresses(folder, progress=print, model_folder=MODEL):
    progress("计算地址综合风险及稳定队列排名")
    model, manifest = load_model(model_folder)
    x = np.load(folder / "features.npy", mmap_mode="r")
    a = np.load(folder / "addresses.npy", mmap_mode="r")
    scores = np.empty(len(a), np.float64)
    for lo in range(0, len(a), 65536):
        scores[lo : lo + 65536] = model.predict(x[lo : lo + 65536], num_threads=3) * 100
    scores[a == b"0x0000000000000000000000000000000000000000"] = np.nan
    np.save(folder / "model_scores.npy", scores)
    return manifest["model_id"]


def rank_addresses(folder, scores):
    a = np.load(folder / "addresses.npy", mmap_mode="r")
    x = np.load(folder / "features.npy", mmap_mode="r")
    ok = np.flatnonzero(np.isfinite(scores))
    np.save(folder / "scores.npy", scores)
    ranked = ok[np.lexsort((a[ok], -scores[ok]))].astype(np.int32)
    np.save(folder / "ranked.npy", ranked)
    for i, key in enumerate(ASSETS):
        f = x[:, i * len(F) :]
        mask = (f[:, F["in_n"]] + f[:, F["out_n"]] + f[:, F["zero"]]) > 0
        np.save(folder / f"{key}_active.npy", ranked[mask[ranked]])
    ranks = np.zeros(len(a), dtype=np.int32)
    ranks[ranked] = np.arange(1, len(ranked) + 1)
    np.save(folder / "ranks.npy", ranks)
