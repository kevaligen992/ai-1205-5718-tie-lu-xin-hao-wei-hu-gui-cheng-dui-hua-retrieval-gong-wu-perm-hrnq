# 系统设计文档 · 铁路信号维护规程对话检索与工务权限失效（`railway_signal_rag`）

## 1. 系统定位与架构概览

- 领域：AI/ML - 搜索与推荐
- 交付形态：纯后端 CLI + 标准库 HTTP JSON API
- 核心机制：面向电务值班员多轮联锁故障追问，先通过站段/线别/密级确定性 ACL 前置裁剪与铁总技规半开区间 `[effective_from, effective_to)` 版本过滤消除越权与废止条文，再运行 BM25 + 特征哈希稠密语义 RRF/Z-Score 混合召回、IPS 曝光纠偏、数值稳定 LogSumExp 温度校准与 OOD 拒识，并完成逐句字符/UTF-8 偏移溯源核验及 SQLite WAL 乐观锁变更联动缓存失效。
- 使用者与场景：铁路电务段值班员与联锁专工在处置 ZPW-2000A、S700K、ZYJ7、CTCS-2/3、DS6-K5B 故障时检索现行有效技术规程依据单，并保证工务权限收紧或旧技规废止后零陈旧引用泄露。
- **业务对象与输出**：对象：电务值班员多轮联锁故障追问与铁总技规修订链及站段 ACL；结果：权限前置裁剪且零引用作废技规的可溯源排障依据单
- **运行与存储基线**：零第三方运行时依赖；持久化采用本地 SQLite WAL 事务与原子 JSON 快照写入，支持只读目录挂载下自动回退临时运行目录。

## 2. 子系统职责与模块边界

各功能子系统采用物理子包隔离，仅通过公开契约（`contracts.py` / `service.py` / `__init__.py`）交互，模块依赖保持严格有向无环图（DAG）。

| 子系统 | 核心职责 | 调用入口 | 关键源码 | 对应测试 |
| --- | --- | --- | --- | --- |
| 多轮联锁故障解析 | 解析全半角/Emoji 混排输入并消解多轮设备指代 | `POST /api/v1/signal/query` | `src/railway_signal_rag/interlock_turn_parser/contracts.py` `src/railway_signal_rag/interlock_turn_parser/turn_lexer.py` `src/railway_signal_rag/interlock_turn_parser/service.py` | `tests/test_interlock_turn_parser.py` |
| 站段 ACL 前置裁剪 | 检索前按铁路局/电务段/线别/密级确定性仲裁裁剪候选条文 | `POST /api/v1/signal/acl/prune` | `src/railway_signal_rag/depot_acl_pruner/contracts.py` `src/railway_signal_rag/depot_acl_pruner/acl_pruner.py` `src/railway_signal_rag/depot_acl_pruner/service.py` | `tests/test_depot_acl_pruner.py` |
| 技规修订链时效过滤 | 按半开区间 `[effective_from, effective_to)` 剔除作废/替代条文并审计窗口重叠 | `POST /api/v1/signal/query` | `src/railway_signal_rag/techrule_ttl_filter/contracts.py` `src/railway_signal_rag/techrule_ttl_filter/revision_filter.py` `src/railway_signal_rag/techrule_ttl_filter/service.py` | `tests/test_techrule_ttl_filter.py` |
| 混合召回与校准拒识 | 执行 BM25+稠密语义 RRF/Z-Score 融合、IPS 纠偏、温度缩放校准与 OOD 拒识 | `POST /api/v1/signal/query` | `src/railway_signal_rag/signal_hybrid_ranker/contracts.py` `src/railway_signal_rag/signal_hybrid_ranker/hybrid_ranker.py` `src/railway_signal_rag/signal_hybrid_ranker/service.py` | `tests/test_signal_hybrid_ranker.py` |
| 排障依据逐句溯源校验 | 核验引文句子与权威条文原串字符/UTF-8 偏移及 SHA-256 摘要 | `POST /api/v1/signal/query` | `src/railway_signal_rag/relay_span_verifier/contracts.py` `src/railway_signal_rag/relay_span_verifier/span_grounder.py` `src/railway_signal_rag/relay_span_verifier/service.py` | `tests/test_relay_span_verifier.py` |
| 规程版本与权限联动发布 | 通过 SQLite WAL 乐观锁废止旧规或收紧 ACL 并广播下游缓存失效 | `POST /api/v1/signal/rules/mutate` | `src/railway_signal_rag/rail_rule_versioner/contracts.py` `src/railway_signal_rag/rail_rule_versioner/rule_wal.py` `src/railway_signal_rag/rail_rule_versioner/service.py` | `tests/test_rail_rule_versioner.py` |
| 排障凭证与失效审计台账 | 落盘排障依据单与失效事件并对账当前纪元零引用作废条文 | `GET /api/v1/signal/journal` | `src/railway_signal_rag/signal_rag_journal/contracts.py` `src/railway_signal_rag/signal_rag_journal/rag_journal.py` `src/railway_signal_rag/signal_rag_journal/service.py` | `tests/test_signal_rag_journal.py` |

## 3. 边界条件与可靠性设计

下表汇总系统在数值计算、时间窗口、并发版本、数据隔离及状态同步等关键边界上的工程保护策略：

| 边界场景 | 异常风险与背景 | 工程实现方案 | 代码位置 | 验证测试 |
| --- | --- | --- | --- | --- |
| 规则优先级冲突仲裁 | 站段 ACL 同时命中 ALLOW 与 DENY 规则；直觉处理易导致：依赖列表书写顺序覆盖，换序即翻转放行/拒绝结果 | 按 `(priority, specificity, rule_id)` 与同优先级 `DENY > ALLOW` 确定性仲裁并记录冲突 | `src/railway_signal_rag/depot_acl_pruner/acl_pruner.py:97` | `tests/test_depot_acl_pruner.py::TestDepotAclPruner::test_deny_overrides_allow_order_invariance` |
| 版本生效时间窗重叠控制 | 技规修订切换时刻与同族多版本生效窗口重叠；直觉处理易导致：用闭区间导致切换时刻双版同时生效，或漏检重叠版本 | 严格采用 `[effective_from, effective_to)` UTC 半开区间并隔离低版本号重叠条文 | `src/railway_signal_rag/techrule_ttl_filter/revision_filter.py:123` | `tests/test_techrule_ttl_filter.py::TestTechRuleTtlFilter::test_half_open_boundary_no_double_active_at_switchover` |
| 并发更新乐观锁冲突拦截 | 并发管理员以陈旧版本号提交规程恢复或 ACL 变更；直觉处理易导致：后提交无条件覆盖已提交的废止/收紧操作 | SQLite WAL `BEGIN IMMEDIATE` + `WHERE rule_id=? AND row_version=?` 乐观锁拒收陈旧写 | `src/railway_signal_rag/rail_rule_versioner/rule_wal.py:214` | `tests/test_rail_rule_versioner.py::TestRailRuleVersioner::test_optimistic_lock_rejects_stale_version_submission` |
| 极端得分数值溢出稳定性 | 混合召回极端 Logits（±800）进入 Softmax / LogSumExp；直觉处理易导致：直接 `math.exp(800)` 抛出 `OverflowError` 或产生 `NaN` | 减去 `max(logits)` 的数值稳定 `stable_logsumexp` 与 `stable_softmax`，与 Decimal 高精度基线误差 `< 1e-6` | `src/railway_signal_rag/signal_hybrid_ranker/hybrid_ranker.py:144` | `tests/test_signal_hybrid_ranker.py::TestSignalHybridRanker::test_extreme_logits_logsumexp_and_softmax_match_decimal_oracle` |
| 置信度校准与分布外拒识 | 未校准置信度盲目放行分布外非信号查询；直觉处理易导致：直接输出 Softmax 概率，对食堂菜谱/金融期权等 OOD 提问高置信误判 | 温度缩放校准（降低 ECE）结合双字母词法覆盖率、稠密余弦与自由能阈值触发 `OOD_REJECTED` | `src/railway_signal_rag/signal_hybrid_ranker/hybrid_ranker.py:262` | `tests/test_signal_hybrid_ranker.py::TestSignalHybridRanker::test_ood_non_signal_query_triggers_explicit_abstention` |
| 多字节混排与偏移映射保真 | 全角符号、连字、组合重音与 Emoji 混排导致 NFKC 后切片偏移错位；直觉处理易导致：在 NFKC 规范化串上取偏移直接切片原串，造成实体或引文 Span 错位 | 逐字符建立 `norm_to_raw_char` 与 `char_to_utf8_byte` 双向精确映射并在校验阶段核对字节偏移与 SHA-256 | `src/railway_signal_rag/interlock_turn_parser/turn_lexer.py:68` | `tests/test_interlock_turn_parser.py::TestInterlockTurnParser::test_nfkc_emoji_exact_char_and_utf8_offset_preservation` |
| 多路异构分数融合与位置纠偏 | BM25 与稠密余弦异构分数直接相加及首屏曝光偏置；直觉处理易导致：BM25 分数放大 100 倍垄断排序，且末尾高质规程长期被首屏曝光点击淹没 | RRF 秩融合 / Z-Score 标准化保证正定标度不变性，并按相关性门控 IPS 逆倾向加权纠偏 | `src/railway_signal_rag/signal_hybrid_ranker/hybrid_ranker.py:210` | `tests/test_signal_hybrid_ranker.py::TestSignalHybridRanker::test_rrf_and_zscore_fusion_scale_invariance` |
| 版本与参数变更缓存自动失效 | 废止旧规或收紧 ACL 后下游特征与检索缓存陈旧复用；直觉处理易导致：缓存键未绑定 `policy_epoch_hash` / `revision_epoch_hash`，继续命中已废止或越权条文 | 基于规范化策略哈希与版本纪元哈希构建缓存键，并在变更提交时联动失效三处下游缓存 | `src/railway_signal_rag/signal_hybrid_ranker/service.py:60` | `tests/test_signal_hybrid_ranker.py::TestSignalHybridRanker::test_policy_epoch_or_config_change_invalidates_ranker_cache` |

## 4. 核心不变式与一致性约束

- 权限与时效前置不变量：未经站段/密级 ACL 放行或非 `ACTIVE` 状态、不在 `[effective_from, effective_to)` 窗口内的条文严禁进入检索评分与引文核验。
- 跨模块缓存一致性：`rail_rule_versioner` 提交任一废止或 ACL 收紧后，`combined_epoch_hash`、`policy_epoch_hash`、`revision_epoch_hash` 同步刷新并触发 `depot_acl_pruner`、`techrule_ttl_filter`、`signal_hybrid_ranker` 缓存失效，`signal_rag_journal` 对账确保当前纪元零引用作废条文。
- 标度与数值不变性：对极端 Logits `±800` 与 `Decimal` 高精度参考实现误差 `< 1e-6`；BM25 原始分正比例放大 `100x` 后 RRF 与 Z-Score 融合排序结果保持逐位一致；ACL 规则列表任意洗牌后裁剪结果不变。
- 降密生效与零泄漏不变量：凭证授权在解析后的授权屏障处按 `credential_downgrade` 当前密级解析；降密在查询中途提交时，其后的 ACL 裁剪、评分、核验与签发裁决全部使用新密级。降密后的依据单、检索候选与签发裁决只含当前 `allowed ∩ valid` 条文原文，被抽走条文仅以 `rule_id/作用域/密级/ACL 原因码` 元数据出现，且 `issuance_signing.LeakageCheck` 对全部证据串扫描被抽走条文逐句片段必须 `passed=true`。
- 降密幂等与同问回读不变量：同一 `downgrade_id` 的任意次超时重试只产生一次密级变更、一个 `credential_events` 事件与一次 `credential_version` 递增；同一 `query_id` 的每次查询按序追加签发记录（`seq` 单调），降密前 `FULLY_SIGNED` 与降密后 `PARTIALLY_SIGNED`/`NO_SIGNABLE_BASIS` 均可按序号回读，后一版裁决不得携带前一版中已越权条文的引文或结论原文。

## 5. 运行边界与非目标范围

- 当前版本基于 Python 3.11 标准库实现可复现的 BM25 + 64 维特征哈希稠密检索与句级 Span 校验，未接入外部重型神经网络推理服务或真实局段统一身份认证 LDAP/OAuth2 网关。
