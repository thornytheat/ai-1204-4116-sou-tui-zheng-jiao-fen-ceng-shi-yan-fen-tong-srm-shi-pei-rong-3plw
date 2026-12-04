> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# ortho_layer_breaker

搜推正交分层 A/B 实验哈希分桶、SRM 流量失配检测与自动熔断回切服务（Python 3.11 纯标准库后端）。

## 业务目标

面向搜索与推荐在线多阶段链路（多路召回、精排打分、多样性重排），接收在线流量请求与正交实验层分桶配置版本，产出无流量污染的实验分流决策单与 SRM 熔断切换记录：

- **正交层版本治理**：SQLite WAL 持久化实验层配置版本，强校验生效时间窗半开区间 `[effective_from, effective_to)` 不重叠与乐观锁版本递增，阻止并发陈旧发布覆盖。
- **加盐正交哈希分桶**：各实验层独立加盐 SHA-256 哈希映射，采用 log-sum-exp 数值稳定权重归一化，并以 `config_hash` 为键实时失效分桶缓存。
- **无泄漏定向过滤**：在分桶前完成平台、地域、场景、客户端语义版本与确定性 holdout 判定，拒绝引用曝光后结果字段。
- **因果归因窗口关联**：严格执行半开归因窗 `[expose_ts, expose_ts + attr_window_sec)` 与截止水位 `cutoff_ts` 校验，阻断先点击后曝光及未来转化穿越。
- **SRM 卡方检测与自动回切**：纯标准库不完全伽马函数精确计算多自由度卡方检验 p 值，零曝光与空实验组安全处理；检测到显著流量比例失配时自动触发熔断开关，将活跃实验层原子回切至对照兜底组，并写入哈希链审计账本。
- **跨窗配比偏移裁定（M8）**：监测窗中途更新权重或回切时，系统并行核验「按配置版本分段」「跨版分段折算池化（主口径，期望按 `E_a=Σ n_v·p_v,a` 折算）」「滑窗朴素当前占比（反证口径）」三种归因，输出带依据码与裁定摘要的监测结果；切流边界保护带内回退保守分段口径并要求当前版段独立确认（HOLD），未来排期版按窗口时刻隔离不抢占受检；裁定熔断时由 `AtomicCircuitRollbackCoordinator` 在单事务内跨 `layer_versions`/`circuit_states`/`circuit_audit_log`/`circuit_rollback_receipts` 原子落库，回执以 `window-rollback:<layer>:<window>` 为幂等键，同窗重试原样回放。

## 目录结构

- `src/ortho_layer_breaker/core/`：SQLite WAL 事务连接池、原子 JSON 清单写入与领域异常定义
- `src/ortho_layer_breaker/layer_config_registry/`：正交实验层配置版本库与生效时间窗/乐观锁守卫
- `src/ortho_layer_breaker/ortho_hash_bucketer/`：加盐正交哈希分桶器、log-sum-exp 权重计算与 `config_hash` 缓存失效
- `src/ortho_layer_breaker/audience_targeting/`：分桶前受众定向规则与确定性 holdout 评估
- `src/ortho_layer_breaker/exposure_window_join/`：半开归因窗口关联与未来事件泄漏阻断
- `src/ortho_layer_breaker/srm_chisq_monitor/`：卡方拟合优度 SRM 检测与零曝光安全兜底
- `src/ortho_layer_breaker/circuit_rollback_switch/`：SRM 熔断状态机与实验层自动回切执行器
- `src/ortho_layer_breaker/exp_verdict_ledger/`：分流决策单与哈希链熔断审计账本
- `src/ortho_layer_breaker/cross_version_attribution/`（别名包 `cross_version_monitor`）：跨窗配比偏移的跨版归因口径裁定、边界守卫与监测结果；`circuit_rollback_switch/atomic_rollback.py` 提供跨表原子、同窗幂等的熔断回执协调器
- `src/ortho_layer_breaker/cli.py`：命令行工具（`demo` / `degraded` / `cross-version-demo` / `cross-version-monitor` / `publish-layer` / `route` / `check-srm` / `verdicts`）
- `src/ortho_layer_breaker/api.py`：基于 `ThreadingHTTPServer` 的纯标准库 JSON HTTP API
- `configs/ortho_layers.json`：默认三层正交实验引导配置（召回层 / 精排层 / 重排层）
- `sample_data/`：正常流量、SRM 失配回切与降级异常夹具
- `docs/SPEC.md`、`docs/DEPTH.md`：契约规范与技术深度登记表

## 快速运行

仅依赖 Python 3.11 标准库，无需安装任何第三方依赖。

### 1. 运行端到端演示与降级校验

```bash
PYTHONPATH=src python3 -m ortho_layer_breaker.cli demo
PYTHONPATH=src python3 -m ortho_layer_breaker.cli degraded
PYTHONPATH=src python3 -m ortho_layer_breaker.cli cross-version-demo
```

`cross-version-demo` 使用 `sample_data/cross_version_shift_window.json`，依次交付：纯配比换版不熔断（折算口径 `chi2=0`，朴素当前口径 `p≈4e-209` 的反证）、新版真实缺陷 TRIP 与原子回执 `v2→v3`、同窗重试 `IDEMPOTENT_REPLAY` 且各表行数不变、未来排期 v2 被排除（受检 v1）、切流边界 `HOLD_CONFIRMATION_REQUIRED` 与当前段独立确认后 `TRIP` 五个带依据场景。单窗请求也可用：

```bash
PYTHONPATH=src python3 -m ortho_layer_breaker.cli cross-version-monitor --payload window.json
```

HTTP 入口：`POST /api/monitor/cross-version`（别名 `/api/cross-version/evaluate`）与 `GET /api/rollback-receipts`。

### 2. 启动 HTTP 服务

```bash
PYTHONPATH=src python3 -m ortho_layer_breaker.api --host 0.0.0.0 --port 8000
```

或通过 Docker Compose 启动（默认宿主机端口 `18216`）：

```bash
docker compose up --build -d
curl http://127.0.0.1:18216/healthz
curl http://127.0.0.1:18216/routes
```

### 3. 运行全量单元测试与端到端测试

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```
