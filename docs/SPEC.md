# ortho_layer_breaker 契约与架构规范

## 1. 模块依赖拓扑（严格有向无环图）

```text
layer_config_registry (M1) ◄────── ortho_hash_bucketer (M2) ──► audience_targeting (M3)
         ▲                                    │
         │                                    ▼
circuit_rollback_switch (M6) ──────► exp_verdict_ledger (M7)
         │                                    ▲
         ▼                                    │
srm_chisq_monitor (M5) ────────────► exposure_window_join (M4)
         ▲
         │
cross_version_attribution (M8) ──► M1 版本时间线 + M5 卡方核验 + M6 原子回切回执
```

- 所有业务模块物理独立于 `src/ortho_layer_breaker/<module>/`，跨模块调用仅通过 `contracts.py` 与 `service.py` 公开门面，不穿透兄弟模块私有算法文件。
- `cross_version_attribution`（M8，别名包 `cross_version_monitor`）是“分桶监测与熔断入口”的跨版裁定层：读取 M1 全量版本时间线，复用 M5 纯标准库卡方评估，熔断执行复用 M6 的 `AtomicCircuitRollbackCoordinator` 跨表原子事务与 M7 哈希链审计。
- 持久化状态统一落盘于 SQLite WAL 模式（`PRAGMA journal_mode=WAL`），支持并发读与串行写事务（`BEGIN IMMEDIATE`）。

## 2. 核心数据契约

### 2.1 `LayerConfigVersion`（M1）

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `layer_id` | `str` | 正交实验层唯一标识（如 `recall_layer`） |
| `layer_salt` | `str` | 实验层独立哈希盐值，确保跨层正交 |
| `version` | `int` | 严格递增版本号（受乐观锁 `expected_version` 保护） |
| `effective_from` / `effective_to` | `int` | 半开生效时间窗 `[effective_from, effective_to)` |
| `fallback_arm_id` | `str` | 熔断回切目标对照组标识 |
| `arms` | `tuple[BucketArmSpec, ...]` | 实验组列表（含 `log_weight`、`target_ratio`、`params`） |
| `config_hash` | `str` | 规范化配置 SHA-256 摘要，变更即触发分桶缓存失效 |
| `circuit_tripped` | `bool` | 是否已处于 SRM 熔断回切状态 |

### 2.2 `MultiLayerDecision`（M2）

每次在线流量请求返回跨正交层的完整 `MultiLayerDecision`，逐层记录 `config_version`、`config_hash`、`assigned_arm`、`bucket_slot`、`eligible`、`circuit_state`、`reason_code` 与 `cache_hit`，并按需批量持久化至 `routing_verdicts` 表。

### 2.3 `JoinOutcome`（M4）与 `SrmEvaluationReport`（M5）

- `ExposureWindowJoinService.join_events` 按最后触达因果规则匹配 `[expose_ts, expose_ts + attr_window_sec)` 内的点击/转化事件，同时统计 4 类拒绝原因：`rejected_future_cutoff_exposures`、`rejected_future_cutoff_events`、`rejected_pre_exposure_leakage`、`rejected_boundary_expired`。
- `SrmChisqMonitorService.evaluate_layer` 输出 `status`（`HEALTHY` / `SRM_DETECTED` / `CRITICAL_ZERO_EXPOSURE` / `UNEXPECTED_ARM_LEAK` / `INSUFFICIENT_SAMPLE` / `ZERO_TRAFFIC` / `EMPTY_CONFIG`）、`chi2_stat`、`p_value`、`zero_exposure_arms` 及逐组偏差明细。

### 2.4 `CircuitTripOutcome`（M6）与 `LedgerSnapshot`（M7）

- 当 SRM 异常达到熔断阈值时，`CircuitRollbackSwitchService` 依次执行：
  1. 调用 `LayerConfigRegistryService.apply_circuit_fallback` 原子生成 `circuit_tripped=True` 的新版本与新 `config_hash`；
  2. 更新 `circuit_states` 表状态为 `TRIPPED_FALLBACK` 并写入冷却截止时间戳 `cooldown_until`；
  3. 调用 `ExpVerdictLedgerService.record_circuit_transition` 追加哈希链记录（`prev_digest -> entry_digest`）。
- 后续流量经过 `OrthoHashBucketerService` 时，检测到 `config_hash` 变化即刻清空旧缓存并回切至 `fallback_arm_id`，同时把 `circuit_state="TRIPPED_FALLBACK"` 写入分流决策账本。

### 2.5 `CrossVersionAdjudication`（M8）与 `CircuitRollbackReceipt`（M6 原子回执）

监测窗为半开区间 `[window_start, window_end)`。窗中途发生实验层权重更新或回切时，M8 对同一窗口并行产出三种归因口径的证据，再由系统裁定主口径与决策：

| 口径常量 | 含义 | 特性 |
| --- | --- | --- |
| `VERSION_SEGMENTED` | 曝光按生效 `config_version` 切分，各版本段用各自 `expected_ratios` 独立做卡方 | 杜绝换版误报；新版薄段样本不足时发现真缺陷偏慢 |
| `SEGMENT_ADJUSTED_POOLED`（裁定主口径） | 分段归因后池化计数，期望按各版本实际样本份额折算 `E_a = Σ_v n_v·p_{v,a}` | 吸收配比调整偏移、保留滑窗 pooled 灵敏度 |
| `SLIDING_NAIVE_CURRENT_RATIO`（诊断口径） | 全窗混合计数对当前受检版单一期望占比做卡方 | 灵敏但在切流边界/换版后必然误报，仅作反证证据 |

裁定规则（输出 `decision` ∈ `NO_ANOMALY` / `HOLD_CONFIRMATION_REQUIRED` / `TRIP` / `INSUFFICIENT_SAMPLE` 与逐条 `basis` 依据码及 `adjudication_digest`）：

1. 未来排期版本（`effective_from >= window_end` 或不与窗口相交且起点在窗末之后）列入 `future_versions_excluded`，不参与归因；受检版本 `inspected_version` 由窗口时刻（默认 `window_end`，半开边界回退到最后相交段）裁定，绝不取 `MAX(version)` 的未来版。
2. 干净窗口（切流点距窗边缘 ≥ `boundary_guard_sec`、各段样本 ≥ `segment_min_sample_size` 且份额 ≥ `min_segment_share`、归因完整）：以 `SEGMENT_ADJUSTED_POOLED` 为准，显著即 `TRIP`。
3. 边界风险窗（切流点落入保护带 / 薄段 / 未归因或版本标签与时间窗不符）：回退保守的 `VERSION_SEGMENTED` 口径——当前受检版段独立显著（含 `CRITICAL_ZERO_EXPOSURE` / `UNEXPECTED_ARM_LEAK` 即时类）才 `TRIP`，否则 `HOLD_CONFIRMATION_REQUIRED`，只交付证据不回切。
4. 纯配比偏移场景下折算口径健康而朴素当前口径显著时，裁定 `NO_ANOMALY` 并在依据中保留朴素口径的误报统计。

当裁定为 `TRIP` 且 `auto_trip=true` 时，`CrossVersionAttributionService` 调用 `AtomicCircuitRollbackCoordinator.commit_rollback`，在**单个 `BEGIN IMMEDIATE` 事务**内完成：`layer_versions` 旧版置 `ROLLED_BACK` + 插入 100% fallback 新版（新 `config_hash`、`rollback_source_version` 指针）→ `circuit_states` upsert `TRIPPED_FALLBACK` 与 `cooldown_until` → `circuit_audit_log` 追加哈希链条目 → `circuit_rollback_receipts` 写入回执。任一环节失败整事务回滚，旧版配置原样保留。回执以 `idempotency_key = window-rollback:<layer_id>:<window_id>` 唯一约束；同窗重试命中既有回执并返回 `status=IDEMPOTENT_REPLAY, replayed=true`，不新增版本/审计/回执行。回执 `CircuitRollbackReceipt` 携带 `receipt_id`、`trip_id`、版本对、`new_config_hash`、`audit_entry_digest`、统计量与 `adjudication_digest`，构成“带依据的熔断回执”。

## 3. HTTP API 路由契约

| 方法 | 路径 | 职责 | 状态码 |
| --- | --- | --- | --- |
| `GET` | `/healthz` | 检查服务、SQLite WAL 状态与审计链完整性 | `200` |
| `GET` | `/routes` | 返回接口目录清单 | `200` |
| `POST` | `/api/layers/publish` | 发布新实验层配置（校验版本锁、时间窗重叠与定向纯净度） | `201` / `400` / `409` |
| `POST` | `/api/route` | 执行多正交层分流并写入分流决策账本 | `200` / `400` |
| `POST` | `/api/srm/evaluate` | 执行 SRM 卡方检验（支持直接计数或原始曝光点击关联）并可选自动熔断 | `200` / `400` / `404` |
| `POST` | `/api/monitor/cross-version` | 跨版归因裁定监测窗（版本分段/折算池化/朴素混合三口径 + 边界守卫），裁定 TRIP 时跨表原子回切并返回熔断回执；别名 `/api/cross-version/evaluate` | `200` / `400` |
| `GET` | `/api/rollback-receipts` | 查询原子熔断回执（可按 `layer_id` / `window_id` 过滤）并附带审计链校验 | `200` |
| `GET` | `/api/verdicts` | 查询分流决策单、熔断切换审计链及各层健康汇总 | `200` |

## 4. SQLite WAL 表结构

- `layer_versions`：版本化实验层配置与回切来源指针（`UNIQUE(layer_id, version)`）。
- `circuit_states`：各实验层熔断状态机持久化表（`CLOSED` / `TRIPPED_FALLBACK` / `HALF_OPEN_PROBE`）。
- `routing_verdicts`：幂等追加的在线分流决策单表（`UNIQUE(decision_id)`）。
- `circuit_audit_log`：带 SHA-256 前驱摘要的防篡改熔断/恢复审计日志表。
- `circuit_rollback_receipts`：跨版监测窗原子熔断回执表，`UNIQUE(idempotency_key)` 支撑同窗重试幂等，回执行内冗余版本对、`config_hash`、审计链摘要与裁定摘要。
