"""Index-backed chronological stream for the original attribution engine.

Until funds first reach an address, its other transactions cannot consume
tracked inventory. On activation, replay the address's observed balance up to
that exact log and enqueue *all* later touching transactions. Full transactions
are delivered in order, including same-transaction router exits.
"""

import heapq
from .storage import transfer, TOKENS


class Timeline:
    def __init__(self, db, params, seeds, progress):
        self.db = db
        self.token = TOKENS[params["asset"]]
        self.start, self.end = params["start"], params["end"]
        self.limit = min(params["supernode_tx_threshold"], 2**63 - 1)
        self.progress = progress
        self.watched, self.queued, self.queue = set(), set(), []
        self.frequency, self.gaps = {}, {}
        for event in seeds:
            self.schedule(event["block"], event["event_order"], event["tx_hash"])

    def schedule(self, block, idx, tx):
        if tx not in self.queued:
            self.queued.add(tx)
            heapq.heappush(self.queue, (block, idx, tx))

    def __contains__(self, key):
        if key not in self.frequency:
            # DISTINCT counts transaction hashes rather than logs or calls.
            self.frequency[key] = bool(
                self.db.execute(
                    "SELECT DISTINCT tx FROM events INDEXED BY events_freq WHERE token=? AND src=? "
                    "AND raw!='0' AND ts>=? AND ts<? LIMIT 1 OFFSET ?",
                    (*key, self.start, self.end, self.limit),
                ).fetchone()
            )
        return self.frequency[key]

    def prior_gap(self, tr):
        if tr.recipient not in self.gaps:
            self.gaps[tr.recipient] = self.db.execute(
                "SELECT e.block,e.idx FROM events e JOIN details d ON e.tx=d.tx AND e.idx=d.idx "
                "WHERE e.src=? AND e.token=? AND e.ts>=? AND e.ts<? "
                "AND e.raw='0' AND d.action='data_gap' ORDER BY e.block,e.idx LIMIT 1",
                (tr.recipient, tr.token, self.start, self.end),
            ).fetchone()
        gap = self.gaps[tr.recipient]
        return gap and gap < (tr.block, tr.log)

    def watch(self, tr, balances):
        key = tr.token, tr.recipient
        if key in self.watched:
            return
        self.watched.add(key)
        observed = 0
        address = tr.recipient

        def touching(column, index):
            return self.db.execute(
                f"SELECT block,idx,tx,src,dst,raw FROM events INDEXED BY {index} "
                f"WHERE {column}=? AND token=? AND ts>=? AND ts<? ORDER BY block,idx",
                (address, tr.token, self.start, self.end),
            )

        history = heapq.merge(touching("src", "events_out"), touching("dst", "events_in"))
        for i, (block, idx, tx, src, dst, raw) in enumerate(history):
            if i and i % 5000 == 0:
                self.progress(f"正在复核当前地址第 {i:,} 条历史记录")
            if (block, idx) < (tr.block, tr.log):
                if src != dst:
                    observed = observed + int(raw) if dst == address else max(0, observed - int(raw))
            elif tx != tr.tx:
                self.schedule(block, idx, tx)
        balances[key] = observed

    def transactions(self):
        count = 0
        while self.queue:
            _, _, tx = heapq.heappop(self.queue)
            rows = self.db.execute("SELECT * FROM events WHERE tx=? ORDER BY idx", (tx,))
            batch = [
                transfer(self.db, row)
                for row in rows
                if self.start <= row[2] < self.end and row[4] == self.token
            ]
            count += 1
            if count % 500 == 0:
                self.progress(f"已处理 {count:,} 笔相关交易，涉及 {len(self.watched):,} 个后续地址")
            yield tx, batch
