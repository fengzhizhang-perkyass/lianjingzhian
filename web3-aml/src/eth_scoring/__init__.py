"""Offline Ethereum scoring. Imports use the already-frozen local model."""

from pathlib import Path
from tempfile import TemporaryDirectory

from .events import index_events, label_arrays
from .features import build_features
from .rules import index_rules
from .service import ScoreService
from .observations import observations
from .fusion import combine
from .training import ROOT, MODEL, fit, score_addresses

__all__ = ["prepare", "ScoreService"]
BUILTIN = ROOT / "batches" / "builtin"


def prepare(folder, progress=None, *, train=False):
    """Publish a batch's scoring indexes atomically. Never retrain on imported data."""
    folder = Path(folder).resolve(strict=True)
    if not folder.is_relative_to(ROOT.parents[1]):
        raise ValueError("只允许在项目目录中建立评分索引")
    if train and folder != BUILTIN.resolve():
        raise ValueError("仅允许在内置批次执行离线训练")
    progress = progress or (lambda message: None)
    dest = folder / "scoring"
    if dest.exists():
        if train:
            raise ValueError("批次已有冻结评分，不能覆盖已发布的模型与索引")
        return ScoreService(folder).rules
    labels = folder / "labels.sqlite"
    if not labels.is_file():
        labels = BUILTIN / "labels.sqlite"
    with TemporaryDirectory(dir=folder, prefix=".score-") as stage:
        out = Path(stage) / "scoring"
        ids = index_events(folder, out, progress)
        label_arrays(folder, out, ids, progress, source=labels)
        del ids
        observations(folder, out, progress)
        build_features(out, progress)
        if train:
            fit(out, progress)
        model_id = score_addresses(out, progress)
        combine(out, MODEL, progress)
        index_rules(out, model_id, progress)
        out.rename(dest)
    return ScoreService(folder).rules
