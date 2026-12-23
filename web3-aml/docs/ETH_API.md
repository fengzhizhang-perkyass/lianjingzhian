# 以太坊工作台接口

服务只监听本机，以下路径均以 `/api` 开头。默认批次 `builtin` 包含案件关联样本，首次启动自动生成本地索引。时间用 Unix 秒，范围左闭右开。金额使用按币种计量的十进制字符串，原始最小单位保存在事件记录。错误响应的 `detail` 为用户可读提示。

## 批次和调查队列

| 请求 | 用法 |
| --- | --- |
| GET /meta | 返回批次清单、已覆盖资产、观察范围及就绪状态。可传 batch_id |
| GET /cases/binance | 返回案件地址和按资产分组的起点。应使用 event_id 区分事件，同名 seed_id 可在不同资产中重复 |
| GET /queue?kind=address | 按综合分排序。overall_rank 是全批次排名，activity 按资产返回正额收支笔数、金额和零额记录数。未导入的资产没有对应键 |
| GET /risk?address=… | 返回 score、level、rank、model_score、adjusted_score、confidence、confidence_detail、behavior_score、statistics、anomalies、risk_label、groups 等。置信度范围 0 至 1。TreeSHAP 解释模型原始输出 |
| GET /queue?kind=transfer&asset=USDT | 单币种交易队列，返回事件位置、原始金额、单笔规则分及证据 |
| GET /queue/export | 按相同过滤和排序导出 CSV，覆盖所有页 |
| GET /transfers | 支持 asset、address、tx_hash、event_id、direction、positive_only、金额、规则分、时间、offset 和 limit |

队列支持 q、min_score、max_score、offset 及 limit。交易接口指定 `USDT`、`USDC` 或 `ETH`。查询地址或导出地址队列无需提供币种。

## 双向调查

`POST /traces/preview` 预览起点，`POST /traces` 启动任务。以下请求按内置案件范围合并三种资产。

```json
{
  "batch_id": "builtin",
  "mode": "case",
  "address": "0x5227f603c1ee34ce3c06efe6477003bdfccb2f8c",
  "scope": "all",
  "upstream_hops": 1,
  "downstream_hops": null,
  "risk_threshold": 0
}
```

- scope 为 all 时使用本批次全部已导入币种。指定 single 时同时传 asset。可附 assets 数组校验范围。mode 为 address 时按地址筛选独立入账与出账。单笔任务用 event 和 event_id，明确指定币种。案件模式下也可通过 asset 与 event_id 选择一笔案件起点。
- 上下游跳数各自可传正整数或 null。阈值 0 关闭风险锚点高亮。观察范围满足 observation_start ≤ start < seed_end ≤ end。max_outgoing_per_node、supernode_tx_threshold、strict_services 控制展开及业务边界。
- 按币种在 asset_params 内设置 min_amount、max_amount、min_inclusive、max_inclusive、min_tracked_amount 和 display_min。普通 ETH 默认传播及展示门槛均为 0.001，内置案件 ETH 均为 1，稳定币均为 100。展示门槛只重绘图层。
- 预览返回 total、items、upstream_total、upstream_items 和 by_asset。总图统计只汇总笔数，资产金额分别核算，手续费按外层哈希去重后以 ETH 单列。
- `GET /traces/{trace_id}` 返回 current、params、assets、parts、nodes、edges、events、ledger、endpoints、upstream、summary 和 groups。current 为 false 时仅可按历史记录读取。upstream 包含 roots、allocations、ledger、stops，按目标核对 known_amount 与 unknown_amount。summary.by_asset 为分币种统计。仅单币种生成群组。事件方向为 upstream、downstream 或 both。同一事件的两个归因金额不可相加。
- `GET /traces/{trace_id}/events` 可按 asset、src、dst、event_id 分页查询。`GET /traces/{trace_id}/export` 导出完整 JSON 快照。

## 可信研判和导入

`POST /reports/from-address` 传 batch_id、address、mode（template 或 auto）。有有效追踪时传 trace_id，若附加范围信息必须匹配原追踪。没有追踪时默认核对所有已导入资产。报告生成会从原始数据重放并核验各资产账本，校验不通过即中止。自动模式只安排已核验段落的顺序及重点，失败时保留原因并使用模板。

`GET /reports/{report_id}` 读取报告，`/evidence/{evidence_id}` 读取单条引用，`/export?format=md|txt|evidence` 导出，`/bundle` 下载报告、证据、追踪快照、分资产账本和校验清单。历史包按原格式读取。

`POST /uploads?kind=tokens` 直接上传文件内容，返回 upload_id。`POST /imports` 接收 name 和 sources 对象，支持 tokens、transactions、receipts、traces、labels。值为上传标识或允许读取的本地源文件路径。导入不重训模型。

追踪、报告及导入请求返回 job_id。轮询 `GET /jobs/{job_id}` 读取 status、message 和 result。状态包括 queued、running、completed、failed、cancelled。通过 `POST /jobs/{job_id}/cancel` 取消。部分资产失败时不会生成完整总图，重试同条件请求可复用已完成的资产账本。
