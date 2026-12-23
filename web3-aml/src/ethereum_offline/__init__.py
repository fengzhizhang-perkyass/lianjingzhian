"""Local-only Ethereum trace and data preparation.

The arithmetic, structured label policy, ETH call-tree validation and CSV
adapters are based on 新版离线追踪功能/trace_pipeline. This package only reads
its own batch at runtime. See scripts/prepare_eth_offline.py for provenance.
"""

from .storage import cases, labels, meta
from .service import preview, trace
from .importer import prepare_import
from .investigation import (
    investigate,
    normalize_investigation,
    preview_investigation,
    redraw,
    verify_investigation,
)
