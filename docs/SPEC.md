# 数据契约与接口规范

## 1. 核心数据模型

### 1.1 `IntakeOrder`（送检排期推荐请求）

| 字段 | 类型 | 说明 |
|---|---|---|
| `order_id` | `str` | 送检单唯一标识 |
| `clerk_id` | `str` | 接单员编号 |
| `instrument_tag` | `str` | 仪器资产编码 |
| `raw_scope_text` | `str` | 原始计量能力描述（含可能存在的脏字符） |
| `requested_at` | `str` | ISO-8601 请求时间戳（支持 `Z`、时区偏移或无时区 UTC） |
| `urgency_tier` | `str` | 紧急度档位：`NORMAL` / `EXPEDITED` / `EMERGENCY` |
| `telemetry_features` | `list[float]` | 仪器历史 drift/复杂度遥测特征向量 |

### 1.2 `ExperimentSlot`（实验飞行窗与互斥配置）

| 字段 | 类型 | 说明 |
|---|---|---|
| `exp_code` | `str` | 实验唯一编码 |
| `layer_id` | `str` | 所属正交层 |
| `mutex_domain` | `str` | 互斥域标识 |
| `priority_rank` | `int` | 优先级排名（数值越小优先级越高） |
| `traffic_weight` | `float` | 流量分配权重 `(0, 1]` |
| `start_utc` | `str` | 生效开始时间（含端点 `[start_utc`） |
| `end_utc` | `str` | 生效结束时间（不含端点 `end_utc)`） |
| `bucket_range` | `tuple[int, int]` | 万分比桶区间 `[low_bps, high_bps)` |

### 1.3 `BreakerAssessment`（复检熔断与 OOD 判定输入/输出）

- 输入：
  - `exp_code`: `str`
  - `observed_retest_rate`: `float`（当前滑动窗口复检退单率）
  - `logits`: `list[float]`（排序候选风险 logits，可覆盖 `[-500, +500]` 范围）
  - `feature_z_values`: `list[float]`（标准化遥测特征向量）
  - `temperature`: `float`（默认 `1.0`，`> 0`）
- 输出：
  - `tripped`: `bool`（是否触发熔断回切）
  - `active_arm`: `str`（正常为实验组，熔断/拒判时强制回切 `control_baseline`）
  - `free_energy`: `float`（Helmholtz 自由能 `-T * LogSumExp(logits / T)`）
  - `z_norm`: `float`（遥测 L2 Z-范数）
  - `trigger_reasons`: `list[str]`

## 2. 数值与协议不变量

1. **半开区间约束**：UTC 整数秒 `t` 满足 `start_epoch <= t < end_epoch` 才处于窗口内；同互斥域两实验 `i != j` 满足 `max(s_i, s_j) < min(e_i, e_j)` 即判定窗口重叠。
2. **数值误差上界**：`shifted_logsumexp(logits, T)` 相对 50 位高精度 `Decimal` 参考值绝对/相对误差 `< 1e-6`。
3. **安全状态码**：离线评测模块遇到空队列返回 `status_code = "EMPTY_COHORT"`，遇到全员复检失败分桶返回 `status_code = "ALL_NEGATIVE_BUCKET"`，不抛出除零异常。
4. **哈希链约束**：台账第 `k` 条记录满足 `entry_digest = sha256(canonical_payload + "|" + prev_digest)`，且 `records[k].prev_digest == records[k-1].entry_digest`。
5. **原子导出约束**：JSON 导出先在目标目录写入临时文件并执行 `flush()` + `os.fsync()`，再经 `os.replace()` 原子替换目标文件，完成后目录内不残留临时文件。
6. **分批一致性约束**：同一批送检记录无论拆分为任意分片、以任意顺序（含乱序、交错、不等长分片）送入，`UpliftAccumulator` 聚合出的收益、Welch Z、Brier/ECE、`status_code` 与 `decision` 必须与一次性整批评估逐字段一致（`evaluate` / `evaluate_streaming` / `evaluate_chunks` 三者等价）。
7. **有界内存约束**：批量评估的单趟累加器只保留整数计数、Kahan 补偿浮点和与 ECE 分桶计数，峰值内存为 `O(ece_bins)`，与样本量无关；百万条样本常驻增量峰值内存远低于 128 MiB。
8. **整批熔断约束**：`RetestBatchAggregator` 以整数 `failed` / `total` 计数聚合复检退单率，分片合并结果与整批 `failed / total` 完全一致；`0 <= failed <= total` 否则拒绝。
9. **代际栅栏约束**：实验状态每次变更使注册表 `meta_version`（代际）自增。晚到批结论只有在 `generation == 当前代际` 时才被接纳并生效，否则记录为拒绝（`accepted=false`），不得改变新排期。在途派单票据（`DispatchTicket`）在代际变化后失效，须按当前注册表重新裁定生效臂（实验非 `ACTIVE` 或已注销时回切 `control_baseline`）。
10. **放行裁定约束**：多个实验室可共用同一对照 `control_ref`，单条复检凭证可支撑多条放行。凭证撤回后，仍引用至少一条有效凭证的放行保持有效（`effective_arm` 不变）；依据完全丧失的放行不再被接单采信（`valid=false`，`effective_arm` 回切基线），但不得全停。裁定结果与输入顺序无关（`adjudication_digest` 稳定），并可写入台账供 `reconcile_release_basis` 核对。

## 3. HTTP JSON API 端点

- `GET /healthz`：服务健康检查与数据库状态摘要。
- `GET /routes`：列出所有已注册 HTTP 路由。
- `POST /api/v1/router/assign`：清洗送检单、解析 ISO-17025 域并执行互斥分桶。
- `POST /api/v1/mutex/arbitrate`：顺序无关互斥域优先级仲裁。
- `POST /api/v1/srm/probe`：SRM 卡方检验与 Welford 遥测统计。
- `POST /api/v1/breaker/assess`：复检熔断与 Helmholtz OOD 判定。
- `POST /api/v1/uplift/evaluate`：试验组 vs 对照组净提升与护栏评测。
- `GET /api/v1/registry/state`：查询当前实验注册表与 `config_hash`。
- `POST /api/v1/registry/transition`：WAL 乐观锁推进实验状态并失效下游缓存。
- `GET /api/v1/ledger/entries`：分页查询与校验 SHA-256 哈希链台账。
- `POST /api/v1/ledger/export`：原子导出哈希链台账 JSON。
- `POST /api/v1/guard/probe`：运行离线敏感度、SRM 校准与 OOD 探针。
- `POST /api/v1/uplift/batch`：分批/乱序/流式批量净收益评估（与整批一致，内存有界）。请求体 `treatment_chunks` / `control_chunks` 支持「分片列表」或「扁平列表」两种形态。
- `POST /api/v1/breaker/batch`：基于整数 `failed` / `total` 的整批复检退单率熔断裁定。
- `POST /api/v1/registry/conclusion`：对晚到批结论执行代际栅栏校验（`accepted` 仅当代际一致）。
- `POST /api/v1/ticket/revalidate`：按当前代际重新裁定在途派单票据的生效臂。
- `POST /api/v1/release/adjudicate`：依据撤回凭证裁定放行有效性，并返回台账核对结果 `ledger_reconciliation`。
- `POST /api/v1/pipeline/dispatch`：执行端到端接单分流、熔断校验与台账落盘。
