# 架构与核心设计 · railway_signal_rag · 铁路信号维护规程对话检索与工务权限失效引擎

- **运行栈**：Python 3.11 标准库（CLI + HTTP JSON API + SQLite WAL）
- **核心机制**：面向电务值班员多轮联锁故障追问，先通过站段/线别/密级确定性 ACL 前置裁剪与铁总技规半开区间 `[effective_from, effective_to)` 版本过滤消除越权与废止条文，再运行 BM25 + 特征哈希稠密语义 RRF/Z-Score 混合召回、IPS 曝光纠偏、数值稳定 LogSumExp 温度校准与 OOD 拒识，并完成逐句字符/UTF-8 偏移溯源核验及 SQLite WAL 乐观锁变更联动缓存失效。
- **业务场景**：铁路电务段值班员与联锁专工在处置 ZPW-2000A、S700K、ZYJ7、CTCS-2/3、DS6-K5B 故障时检索现行有效技术规程依据单，并保证工务权限收紧或旧技规废止后零陈旧引用泄露。

## 子系统与模块边界

| 子系统 | 核心职责 | 核心源码 | 单元测试 |
| --- | --- | --- | --- |
| `多轮联锁故障解析` | 解析全半角/Emoji 混排输入并消解多轮设备指代 | `src/railway_signal_rag/interlock_turn_parser/contracts.py` `src/railway_signal_rag/interlock_turn_parser/turn_lexer.py` `src/railway_signal_rag/interlock_turn_parser/service.py` | `tests/test_interlock_turn_parser.py` |
| `站段 ACL 前置裁剪` | 检索前按铁路局/电务段/线别/密级确定性仲裁裁剪候选条文 | `src/railway_signal_rag/depot_acl_pruner/contracts.py` `src/railway_signal_rag/depot_acl_pruner/acl_pruner.py` `src/railway_signal_rag/depot_acl_pruner/service.py` | `tests/test_depot_acl_pruner.py` |
| 按半开区间 `[effective_from, effective_to)` 剔除作废/替代条文并审计窗口重叠 | `POST /api/v1/signal/query` | `src/railway_signal_rag/techrule_ttl_filter/contracts.py` `src/railway_signal_rag/techrule_ttl_filter/revision_filter.py` `src/railway_signal_rag/techrule_ttl_filter/service.py` | `tests/test_techrule_ttl_filter.py` |
| `混合召回与校准拒识` | 执行 BM25+稠密语义 RRF/Z-Score 融合、IPS 纠偏、温度缩放校准与 OOD 拒识 | `src/railway_signal_rag/signal_hybrid_ranker/contracts.py` `src/railway_signal_rag/signal_hybrid_ranker/hybrid_ranker.py` `src/railway_signal_rag/signal_hybrid_ranker/service.py` | `tests/test_signal_hybrid_ranker.py` |
| `排障依据逐句溯源校验` | 核验引文句子与权威条文原串字符/UTF-8 偏移及 SHA-256 摘要 | `src/railway_signal_rag/relay_span_verifier/contracts.py` `src/railway_signal_rag/relay_span_verifier/span_grounder.py` `src/railway_signal_rag/relay_span_verifier/service.py` | `tests/test_relay_span_verifier.py` |
| `规程版本与权限联动发布` | 通过 SQLite WAL 乐观锁废止旧规或收紧 ACL 并广播下游缓存失效 | `src/railway_signal_rag/rail_rule_versioner/contracts.py` `src/railway_signal_rag/rail_rule_versioner/rule_wal.py` `src/railway_signal_rag/rail_rule_versioner/service.py` | `tests/test_rail_rule_versioner.py` |
| `排障凭证与失效审计台账` | 落盘排障依据单与失效事件并对账当前纪元零引用作废条文 | `src/railway_signal_rag/signal_rag_journal/contracts.py` `src/railway_signal_rag/signal_rag_journal/rag_journal.py` `src/railway_signal_rag/signal_rag_journal/service.py` | `tests/test_signal_rag_journal.py` |

## 关键工程约束与不变量

| 约束编号 | 边界场景与工程实现 | 实现位置 | 回归测试 |
| --- | --- | --- | --- |
| INV-01 | 站段 ACL 同时命中 ALLOW 与 DENY 规则：按 `(priority, specificity, rule_id)` 与同优先级 `DENY > ALLOW` 确定性仲裁并记录冲突 | `src/railway_signal_rag/depot_acl_pruner/acl_pruner.py:97` | `tests/test_depot_acl_pruner.py::TestDepotAclPruner::test_deny_overrides_allow_order_invariance` |
| INV-02 | 技规修订切换时刻与同族多版本生效窗口重叠：严格采用 `[effective_from, effective_to)` UTC 半开区间并隔离低版本号重叠条文 | `src/railway_signal_rag/techrule_ttl_filter/revision_filter.py:123` | `tests/test_techrule_ttl_filter.py::TestTechRuleTtlFilter::test_half_open_boundary_no_double_active_at_switchover` |
| INV-03 | 并发管理员以陈旧版本号提交规程恢复或 ACL 变更：SQLite WAL `BEGIN IMMEDIATE` + `WHERE rule_id=? AND row_version=?` 乐观锁拒收陈旧写 | `src/railway_signal_rag/rail_rule_versioner/rule_wal.py:214` | `tests/test_rail_rule_versioner.py::TestRailRuleVersioner::test_optimistic_lock_rejects_stale_version_submission` |
| INV-04 | 混合召回极端 Logits（±800）进入 Softmax / LogSumExp：减去 `max(logits)` 的数值稳定 `stable_logsumexp` 与 `stable_softmax`，与 Decimal 高精度基线误差 `< 1e-6` | `src/railway_signal_rag/signal_hybrid_ranker/hybrid_ranker.py:144` | `tests/test_signal_hybrid_ranker.py::TestSignalHybridRanker::test_extreme_logits_logsumexp_and_softmax_match_decimal_oracle` |
| INV-05 | 未校准置信度盲目放行分布外非信号查询：温度缩放校准（降低 ECE）结合双字母词法覆盖率、稠密余弦与自由能阈值触发 `OOD_REJECTED` | `src/railway_signal_rag/signal_hybrid_ranker/hybrid_ranker.py:262` | `tests/test_signal_hybrid_ranker.py::TestSignalHybridRanker::test_ood_non_signal_query_triggers_explicit_abstention` |
| INV-06 | 全角符号、连字、组合重音与 Emoji 混排导致 NFKC 后切片偏移错位：逐字符建立 `norm_to_raw_char` 与 `char_to_utf8_byte` 双向精确映射并在校验阶段核对字节偏移与 SHA-256 | `src/railway_signal_rag/interlock_turn_parser/turn_lexer.py:68` | `tests/test_interlock_turn_parser.py::TestInterlockTurnParser::test_nfkc_emoji_exact_char_and_utf8_offset_preservation` |
| INV-07 | BM25 与稠密余弦异构分数直接相加及首屏曝光偏置：RRF 秩融合 / Z-Score 标准化保证正定标度不变性，并按相关性门控 IPS 逆倾向加权纠偏 | `src/railway_signal_rag/signal_hybrid_ranker/hybrid_ranker.py:210` | `tests/test_signal_hybrid_ranker.py::TestSignalHybridRanker::test_rrf_and_zscore_fusion_scale_invariance` |
| INV-08 | 废止旧规或收紧 ACL 后下游特征与检索缓存陈旧复用：基于规范化策略哈希与版本纪元哈希构建缓存键，并在变更提交时联动失效三处下游缓存 | `src/railway_signal_rag/signal_hybrid_ranker/service.py:60` | `tests/test_signal_hybrid_ranker.py::TestSignalHybridRanker::test_policy_epoch_or_config_change_invalidates_ranker_cache` |
| INV-09 | 个人凭证降密的超时重试重复投递：同一 `downgrade_id` 首次提交在 WAL `BEGIN IMMEDIATE` 内落账并改密级/版本/事件，重试命中幂等请求行只回放原裁决，同一笔降密严格生效一次 | `src/railway_signal_rag/credential_downgrade/credential_store.py:150` | `tests/test_credential_downgrade.py::TestCredentialDowngradeIdempotency::test_same_downgrade_id_retry_replays_and_applies_once` |
| INV-10 | 降密后同一问的签发内容越权透出或原结论失去依据无裁决：授权屏障处按最新密级解析凭证，签发裁决按作用域分 facet 并与同 `query_id` 上一版对账，通用段继续签发、本段结论标记 `UNSIGNABLE_BASIS_WITHDRAWN`，泄漏守卫扫描全部证据串 | `src/railway_signal_rag/issuance_signing/adjudicator.py:150` | `tests/test_credential_downgrade.py::TestSameQueryIssuanceBeforeAfter::test_before_after_readback_judges_signable_content_and_never_leaks` |
