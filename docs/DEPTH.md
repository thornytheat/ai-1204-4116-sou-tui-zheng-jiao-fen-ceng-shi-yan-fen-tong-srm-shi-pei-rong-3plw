# ortho_layer_breaker 技术深度与模块登记表

- 项目名称：`ortho_layer_breaker`（搜推正交分层 A/B 实验哈希分桶、SRM 流量失配检测与自动熔断回切服务）
- 领域：AI/ML - 搜索与推荐
- 形态：CLI/API（Python 3.11 纯标准库后端）
- 持久化机制：SQLite WAL（`PRAGMA journal_mode=WAL`）+ 原子 JSON 清单导出

## 功能模块

| 编号 | 模块子包 | 核心职责 | 核心源码 | 专属测试 |
| --- | --- | --- | --- | --- |
| M1 | `layer_config_registry` | 正交实验层配置版本库、半开生效时间窗重叠拦截与乐观锁版本递增 | `src/ortho_layer_breaker/layer_config_registry/contracts.py`、`src/ortho_layer_breaker/layer_config_registry/version_schedule_guard.py`、`src/ortho_layer_breaker/layer_config_registry/service.py` | `tests/test_layer_config_registry.py` |
| M2 | `ortho_hash_bucketer` | 加盐 SHA-256 正交多层哈希分桶、log-sum-exp 权重分配与 `config_hash` 缓存失效 | `src/ortho_layer_breaker/ortho_hash_bucketer/contracts.py`、`src/ortho_layer_breaker/ortho_hash_bucketer/salted_hash_allocator.py`、`src/ortho_layer_breaker/ortho_hash_bucketer/service.py` | `tests/test_ortho_hash_bucketer.py` |
| M3 | `audience_targeting` | 分桶前受众定向谓词评估、语义版本比较、确定性 holdout 与后验字段拦截 | `src/ortho_layer_breaker/audience_targeting/contracts.py`、`src/ortho_layer_breaker/audience_targeting/predicate_evaluator.py`、`src/ortho_layer_breaker/audience_targeting/service.py` | `tests/test_audience_targeting.py` |
| M4 | `exposure_window_join` | 曝光到点击/转化的严格半开归因窗口关联、最后触达去重与未来事件阻断 | `src/ortho_layer_breaker/exposure_window_join/contracts.py`、`src/ortho_layer_breaker/exposure_window_join/window_attribution_joiner.py`、`src/ortho_layer_breaker/exposure_window_join/service.py` | `tests/test_exposure_window_join.py` |
| M5 | `srm_chisq_monitor` | 纯标准库不完全伽马卡方拟合优度 SRM 检验、零曝光与空实验组安全兜底 | `src/ortho_layer_breaker/srm_chisq_monitor/contracts.py`、`src/ortho_layer_breaker/srm_chisq_monitor/chisq_goodness_evaluator.py`、`src/ortho_layer_breaker/srm_chisq_monitor/service.py` | `tests/test_srm_chisq_monitor.py` |
| M6 | `circuit_rollback_switch` | SQLite WAL 持久化 SRM 自动熔断状态机、冷却期守卫与实验层回切执行 | `src/ortho_layer_breaker/circuit_rollback_switch/contracts.py`、`src/ortho_layer_breaker/circuit_rollback_switch/breaker_state_machine.py`、`src/ortho_layer_breaker/circuit_rollback_switch/service.py` | `tests/test_circuit_rollback_switch.py` |
| M7 | `exp_verdict_ledger` | 分流决策单幂等落盘、SHA-256 哈希链熔断审计与跨层健康汇总 | `src/ortho_layer_breaker/exp_verdict_ledger/contracts.py`、`src/ortho_layer_breaker/exp_verdict_ledger/verdict_audit_store.py`、`src/ortho_layer_breaker/exp_verdict_ledger/service.py` | `tests/test_exp_verdict_ledger.py` |
| M8 | `cross_version_attribution`（别名包 `cross_version_monitor`） | 跨窗配比调整的跨版归因口径裁定：版本分段核验、分段折算池化、朴素当前占比三口径对照，切流边界守卫 HOLD/确认，未来排期版隔离，并经 M6 原子协调器交付熔断回执 | `src/ortho_layer_breaker/cross_version_attribution/contracts.py`、`src/ortho_layer_breaker/cross_version_attribution/attribution_adjudicator.py`、`src/ortho_layer_breaker/cross_version_attribution/service.py`、`src/ortho_layer_breaker/circuit_rollback_switch/atomic_rollback.py` | `tests/test_cross_version_attribution.py` |

## 深度登记表

| 编号 | 陷阱类别 | 防护机制 | 处理位置 | 验证测试 |
| --- | --- | --- | --- | --- |
| TRAP-23 | 归因时间窗边界双计 | 严格执行半开区间 `[expose_ts, expose_ts + attr_window_sec)`，精确起点计入、精确终点排斥，消除相邻窗口边界重复归因 | `src/ortho_layer_breaker/exposure_window_join/window_attribution_joiner.py:19` | `tests/test_exposure_window_join.py::TestExposureWindowJoin::test_trap_23_half_open_window_exact_boundaries` |
| TRAP-25 | 实验层生效排期重叠冲突 | 在 SQLite WAL 写事务内校验同层活跃/已排期版本的半开区间重叠，允许首尾紧邻切换并拒绝任意交集发布 | `src/ortho_layer_breaker/layer_config_registry/version_schedule_guard.py:119` | `tests/test_layer_config_registry.py::TestLayerConfigRegistry::test_trap_25_schedule_overlap_rejected_and_abutting_allowed` |
| TRAP-26 | 并发发布陈旧版本覆盖 | 通过 `expected_version` 乐观锁 CAS 校验，拒绝基于旧版本号的陈旧配置发布并抛出 `StaleVersionConflictError` | `src/ortho_layer_breaker/layer_config_registry/version_schedule_guard.py:145` | `tests/test_layer_config_registry.py::TestLayerConfigRegistry::test_trap_26_optimistic_lock_rejects_stale_publish` |
| TRAP-31 | 对数权重指数溢出与下溢 | 分桶权重归一化采用最大值平移的 log-sum-exp 稳定实现，使 `+1200/-1200` 极端对数权重始终输出有限概率分布 | `src/ortho_layer_breaker/ortho_hash_bucketer/salted_hash_allocator.py:32` | `tests/test_ortho_hash_bucketer.py::TestOrthoHashBucketer::test_trap_31_log_sum_exp_extreme_logits_stable` |
| TRAP-42 | 先点击后曝光与未来转化穿越 | 通过二分定位最后因果曝光强制 `event_ts >= expose_ts`，并按水位 `cutoff_ts` 剔除未来曝光与未来转化事件 | `src/ortho_layer_breaker/exposure_window_join/window_attribution_joiner.py:28` | `tests/test_exposure_window_join.py::TestExposureWindowJoin::test_trap_42_rejects_pre_exposure_and_future_cutoff_leakage` |
| TRAP-43 | 零曝光组与全零流量指标除零崩溃 | 卡方 SRM 检测对空配置、全零流量返回有限安全状态，对预期正权重但零曝光实验组无 NaN/除零并标记 `CRITICAL_ZERO_EXPOSURE` | `src/ortho_layer_breaker/srm_chisq_monitor/chisq_goodness_evaluator.py:80` | `tests/test_srm_chisq_monitor.py::TestSrmChisqMonitor::test_trap_43_zero_exposure_arm_flagged_without_nan` `tests/test_srm_chisq_monitor.py::TestSrmChisqMonitor::test_trap_43_zero_traffic_and_empty_config_safe_defaults` |
| TRAP-54 | 配置更新或熔断回切后分桶缓存陈旧 | 分桶缓存以 `(layer_id, unit_id, config_hash)` 建键并在 `sync_layer_hash` 检测到摘要变更时整层驱逐旧缓存，确保回切实时生效 | `src/ortho_layer_breaker/ortho_hash_bucketer/salted_hash_allocator.py:88` | `tests/test_ortho_hash_bucketer.py::TestOrthoHashBucketer::test_trap_54_config_hash_cache_invalidation_on_version_update` `tests/test_ortho_hash_bucketer.py::TestOrthoHashBucketer::test_trap_54_cache_invalidation_on_circuit_rollback` |
| TRAP-57 | 配比调整跨窗导致混合样本分布偏移：按版本切分单独核验会推迟发现真缺陷，朴素滑窗混合按当前期望占比又会在换版边界误报熔断 | 系统裁定主口径为「跨版分段折算池化」：曝光按生效版本半开窗归因，期望按各版实际样本份额折算 `E_a=Σ n_v·p_v,a`；同时保留版本分段报告与朴素当前占比报告作为对照依据，纯换版偏移下折算口径 `chi2≈0` 而朴素口径显著并被明确驳回 | `src/ortho_layer_breaker/cross_version_attribution/attribution_adjudicator.py:150` | `tests/test_cross_version_attribution.py::CrossVersionAdjudicationTests::test_pure_ratio_shift_is_ruled_healthy_by_adjusted_caliber` `tests/test_cross_version_attribution.py::CrossVersionAdjudicationTests::test_version_segmented_caliber_sees_each_version_healthy` |
| TRAP-58 | 切流边界归因不确定时混合口径误回切 | 边界守卫：切流点距窗边缘小于 `boundary_guard_sec`、版本段薄于 `segment_min_sample_size`/`min_segment_share`、存在未归因或版本标签-时间窗不符时，改以保守 `VERSION_SEGMENTED` 口径裁定，当前受检版段独立显著（或零曝光/漏流即时类）才 TRIP，否则 `HOLD_CONFIRMATION_REQUIRED` 只出证据不回切 | `src/ortho_layer_breaker/cross_version_attribution/attribution_adjudicator.py:330` | `tests/test_cross_version_attribution.py::CrossVersionAdjudicationTests::test_boundary_hold_when_pooled_signal_lacks_segment_confirmation` `tests/test_cross_version_attribution.py::CrossVersionAdjudicationTests::test_boundary_trip_when_current_segment_independently_confirms` |
| TRAP-59 | 未来排期版本抢占当前层受检（`MAX(version)` 取到尚未生效的新版） | 受检版本由窗口时刻在「与窗口相交的版本段」中按半开 `[effective_from, effective_to)` 裁定，窗末恰为切流点时回退最后相交段；`effective_from >= window_end` 的未来版列入 `future_versions_excluded` 且不参与归因/期望折算 | `src/ortho_layer_breaker/cross_version_attribution/attribution_adjudicator.py:196` | `tests/test_cross_version_attribution.py::CrossVersionAdjudicationTests::test_future_scheduled_version_does_not_preempt_current_inspection` `tests/test_cross_version_attribution.py::CrossVersionAdjudicationTests::test_half_open_window_excludes_exact_endpoint_and_counts_outside` |
| TRAP-60 | 熔断回切跨表非原子（版本已切而状态/审计失败）与同窗重试产生重复版本/审计 | `AtomicCircuitRollbackCoordinator` 在单个 `BEGIN IMMEDIATE` 事务内完成 `layer_versions` 换版、`circuit_states` 置位、`circuit_audit_log` 哈希链追加与 `circuit_rollback_receipts` 落库；任何异常整事务回滚保留旧版；回执 `UNIQUE(idempotency_key)`（`window-rollback:<layer>:<window>`）保证同窗重试返回原回执 `IDEMPOTENT_REPLAY` | `src/ortho_layer_breaker/circuit_rollback_switch/atomic_rollback.py:118` | `tests/test_cross_version_attribution.py::CrossVersionAdjudicationTests::test_real_new_version_defect_trips_with_atomic_receipt_and_replay_idempotent` `tests/test_cross_version_attribution.py::CrossVersionAdjudicationTests::test_rollback_failure_rolls_back_all_tables_and_retains_old_config` |

## 跨模块状态传播验证

1. `srm_chisq_monitor`（M5）检测到实验层流量比例失配或零曝光异常；
2. `circuit_rollback_switch`（M6）在 SQLite WAL 持久化 `TRIPPED_FALLBACK` 状态，并调用 `layer_config_registry`（M1）原子发布新的兜底对照组版本与全新 `config_hash`；
3. `ortho_hash_bucketer`（M2）在后续在线请求中感知新 `config_hash`，立即失效旧缓存并将流量切换至兜底对照组；
4. `exp_verdict_ledger`（M7）同时留存哈希链熔断切换记录与熔断态分流决策单，端到端由 `tests/test_e2e_breaker.py` 覆盖验证。

### 跨窗配比偏移入口（M8）传播链

1. `cross_version_attribution`（M8）接收含 `window_id` 与带 `config_version`/时间戳曝光的监测窗请求，读取 M1 全量版本时间线；
2. 裁定器产出三口径证据与 `CrossVersionAdjudication`（主口径 `SEGMENT_ADJUSTED_POOLED`、边界回退 `VERSION_SEGMENTED`、朴素口径仅作反证），决策为 `TRIP` 时携带 `adjudication_digest`；
3. M6 `AtomicCircuitRollbackCoordinator` 在单事务内跨 `layer_versions` / `circuit_states` / `circuit_audit_log` / `circuit_rollback_receipts` 原子落库并返回 `CircuitRollbackReceipt`；同窗重试以幂等键回放同一回执；
4. M7 哈希链在同一事务内续链，`verify_audit_chain` 保持 `True`；M2 随后续流量感知新 `config_hash` 完成回切；
5. 全链路（含 HTTP `/api/monitor/cross-version`、`/api/cross-version/evaluate`、`GET /api/rollback-receipts` 与 CLI `cross-version-demo` / `cross-version-monitor`）由 `tests/test_cross_version_attribution.py` 覆盖，夹具见 `sample_data/cross_version_shift_window.json`。
