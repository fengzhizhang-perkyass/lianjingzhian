"""Local and asset-indexed relationship overlays. Neither changes the funding ledger."""

from collections import defaultdict
from contextlib import closing
from decimal import Decimal
import logging
import sqlite3

import numpy as np

from src.eth_scoring.events import ZERO, event_source, ro
from src.tracing.dense_group_index import DenseGroupIndex

LOCAL = "当前资金图"
RELATED = "批次同币种关联关系"
LOCAL_CONFIG = dict(
    max_anchors=100,
    radius=2,
    max_nodes_per_anchor=350,
    min_group_nodes=3,
    min_group_edges=4,
    max_groups=35,
    min_density=0.2,
    overlap_threshold=0.8,
    anchor_threshold=0,
    score_weight={"density": 0.55, "mean_risk": 0.30, "anchor_fraction": 0.15},
)
# Expansion is deterministic, including on very high volume exchange addresses.
RELATED_CONFIG = dict(LOCAL_CONFIG, max_anchors=64, radius=2, max_nodes_per_anchor=22, max_groups=16)
LIMITS = dict(
    seed_count=48,
    candidates=160,
    rows_per_side=256,
    peers_per_side=10,
    max_relations=1200,
    max_group_edges=96,
    max_groups=6,
)


class LocalGraph:
    def __init__(self, pairs):
        self.out = defaultdict(set)
        self.adj = defaultdict(set)
        for a, b in pairs:
            self.out[a].add(b)
            self.adj[a].add(b)
            self.adj[b].add(a)
        self.address_to_idx = {a: i for i, a in enumerate(sorted(self.adj))}

    def neighbors(self, address):
        return self.adj[address]

    def iter_out_neighbors(self, address):
        return self.out.get(address, ())


def _discover(asset, pairs, scores, scope, config):
    if len(pairs) < config["min_group_edges"]:
        return []
    graph = LocalGraph(pairs)
    risks = {a: float(scores.get(a) or 0) for a in graph.address_to_idx}
    index = DenseGroupIndex.build(graph, risks, config)
    groups = []
    for g in index.groups.values():
        members = g["member_addresses"]
        # Discovery considers any member. The UI risk slider only marks nodes.
        anchors = [a for a in members if risks[a] >= 30]
        g.update(
            anchor_addresses=anchors,
            anchor_count=len(anchors),
            scope=scope,
            asset=asset,
            group_score=55 * g["topology_density"] + 0.30 * g["mean_risk"] + 15 * len(anchors) / len(members),
        )
        groups.append(g)
    return sorted(groups, key=lambda g: (-g["group_score"], g["group_id"]))


def _neighborhood(scorer, asset, seeds):
    """Return one indexed witness per positive, non-self, non-protocol directed pair.

    The per-batch sorted sender/receiver arrays are built before publication. Each
    slice is chronological. Sample bounded slices rather than scanning an exchange
    wallet's full history. The second pass only links already selected candidates.
    """
    ev = scorer._arr(asset)
    addresses = scorer.addresses
    candidates = dict.fromkeys(seeds)
    rows = {}
    for expand in (True, False):
        sources = seeds if expand else tuple(candidates)
        for address in sources:
            for direction, peer in (("out", "dst"), ("in", "src")):
                ix = scorer._indexes(asset, address, direction)
                if not len(ix):
                    continue
                if len(ix) > LIMITS["rows_per_side"]:
                    ix = ix[np.linspace(0, len(ix) - 1, LIMITS["rows_per_side"], dtype=int)]
                ix = ix[ev["value"][ix] > 0]
                seen = set()
                for i in ix[::-1]:
                    other = addresses[ev[peer][i]].decode()
                    if other in (ZERO, address) or other in seen:
                        continue
                    if other not in candidates:
                        if not expand or len(candidates) >= LIMITS["candidates"]:
                            continue
                        candidates[other] = None
                    seen.add(other)
                    pair = (address, other) if direction == "out" else (other, address)
                    rows[pair] = max(int(i), rows.get(pair, -1))
                    if len(rows) >= LIMITS["max_relations"]:
                        return rows
                    if expand and len(seen) >= LIMITS["peers_per_side"]:
                        break
    return rows


def _indexed(result, scorer, local, visible_pairs):
    asset = result["asset"]
    if asset not in scorer.assets or not visible_pairs:
        return []
    visible = {node for edge in visible_pairs for node in edge}
    subject = result.get("address")
    ordered = dict.fromkeys([subject] + [a for edge in result["edges"] for a in (edge["src"], edge["dst"])])
    seeds = [a for a in ordered if a in visible][: LIMITS["seed_count"]]
    rows = _neighborhood(scorer, asset, seeds)
    if len(rows) < RELATED_CONFIG["min_group_edges"]:
        return []
    all_nodes = {a for edge in rows for a in edge}
    risks = scorer.scores(all_nodes)
    groups = _discover(asset, rows, risks, RELATED, RELATED_CONFIG)
    groups.sort(
        key=lambda g: (
            subject not in g["member_addresses"],
            -len(visible.intersection(g["member_addresses"])),
            -g["group_score"],
            g["group_id"],
        )
    )
    additions = []
    with closing(ro(event_source(scorer.folder, asset))) as db:
        for group in groups:
            members = set(group["member_addresses"])
            pairs = [tuple(pair) for pair in group["internal_edges"]]
            if (
                not visible.intersection(members)
                or not set(pairs).difference(visible_pairs)
                or len(pairs) > LIMITS["max_group_edges"]
                or any(g["group_id"] == group["group_id"] for g in local)
            ):
                continue
            # Fetch the exact SQLite source rows only for returned groups. Never
            # infer an edge from co-membership or copy its amount into trace totals.
            proof = [scorer._record(asset, rows[edge], db) for edge in pairs]
            if any(
                (row["src"], row["dst"]) != pair or row["asset"] != asset or Decimal(row["amount"]) <= 0
                for pair, row in zip(pairs, proof)
            ):
                continue
            group.update(
                group_id="related_" + asset + "_" + group["group_id"].removeprefix("dense_"),
                edge_evidence=proof,
                matched_addresses=sorted(visible & members),
                external_addresses=sorted(members - visible),
                included_in_attribution=False,
                index_config={
                    "limits": dict(LIMITS),
                    "peeling": dict(RELATED_CONFIG),
                    "scope": "批次内同币种正金额事件，排除自转与零地址，按两侧索引有界取样",
                },
            )
            additions.append(group)
            if len(additions) == LIMITS["max_groups"]:
                break
    return additions


def trace_groups(result, scorer=None):
    """Keep original graph groups first, then attach optional batch-only overlays."""
    pairs = {
        (e["src"], e["dst"])
        for e in result["edges"]
        if e["src"] != e["dst"] and ZERO not in (e["src"], e["dst"]) and Decimal(str(e["amount"])) > 0
    }
    scores = {n["address"]: n.get("score") for n in result["nodes"]}
    local = _discover(result["asset"], pairs, scores, LOCAL, LOCAL_CONFIG)
    if scorer is not None:
        try:
            return local + _indexed(result, scorer, local, pairs)
        except (OSError, ValueError, IndexError, KeyError, sqlite3.Error):
            # An unavailable optional index never blocks the independently
            # verified funding view. Do not publish unverified relationships.
            logging.warning("同币种关联索引不可用，保留当前资金图群组", exc_info=True)
    return local
