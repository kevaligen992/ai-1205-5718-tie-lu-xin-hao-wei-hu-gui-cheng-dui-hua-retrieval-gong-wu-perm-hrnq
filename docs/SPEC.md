# 技术规格与数据契约（`docs/SPEC.md`）

## 1. 模块边界与有向无环依赖（DAG）

`railway_signal_rag` 采用 7 个物理隔离的功能子包，各子包仅通过 `contracts.py` 与 `service.py`（由 `__init__.py` 导出）对外暴露显式数据契约与公开方法；兄弟模块之间不互穿私有实现文件，由顶层编排层 `pipeline.py` 串联完整链路：

- `interlock_turn_parser`（无上游业务依赖）：输入 `TurnUtterance` 序列，输出 `ResolvedFaultQuery`（含 `TextSpan` 原始字符区间 `[char_start, char_end)` 与 UTF-8 字节区间 `[byte_start, byte_end)`）。
- `depot_acl_pruner`（无上游业务依赖）：输入 `DepotCredential` 与 `RuleClauseAccess` 列表，输出 `PruneReport`（含 `policy_epoch_hash` 与 `AclConflictRecord`）。
- `techrule_ttl_filter`（无上游业务依赖）：输入 `RuleRevisionRecord` 列表与 UTC 评估时刻 `as_of_utc`，输出 `TtlFilterResult`（含 `revision_epoch_hash` 与 `RevisionOverlapConflict`）。
- `signal_hybrid_ranker`（无上游业务依赖）：输入已裁剪且有效期的 `SignalCorpusDoc` 列表与 `RankingConfig`，输出 `HybridRankResponse`（含 `CalibrationAudit` 与 `ood_abstained`）。
- `relay_span_verifier`（无上游业务依赖）：输入 `GroundableClause` 与查询词元组，输出 `TroubleshootingBasisSheet`（含逐句 `VerifiedCitation` 与 `SpanMismatchDiagnostic`）。
- `rail_rule_versioner`（仅依赖 `core/signal_db.py`）：在 SQLite WAL 中维护 `tech_rules` 与 `acl_policies` 的 `row_version` 乐观锁与纪元快照 `PolicyEpochSnapshot`。
- `signal_rag_journal`（仅依赖 `core/signal_db.py`）：持久化 `BasisSheetAuditRecord` 与 `InvalidationAuditRecord`，提供一致性对账与原子 JSON 清单导出。
- `credential_downgrade`（依赖 `core/signal_db.py` 与 `depot_acl_pruner` 契约）：维护可变个人凭证密级与单调 `credential_version`，在 SQLite WAL 中以 `downgrade_id` 为主键做幂等降密；同一笔降密的超时重试回放原 `DowngradeOutcome`，凭证版本与 `credential_events` 严格只生效一次，并联动 ACL/排序缓存失效与台账。
- `issuance_signing`（依赖 `relay_span_verifier` 契约与 `core/signal_db.py`）：按稳定 `query_id` 持久化 `IssuanceVerdict` 签发序列；将引文按 `(ScopeClass, clause_family_id)` 分 facet，与同一问上一版签发的结论依据对账，输出 `SIGNED` / `UNSIGNABLE_BASIS_WITHDRAWN` / `NO_SIGNABLE_BASIS` 裁决、不含条文正文的 `WithheldClauseRef` 清单以及逐证据串的 `LeakageCheck`。

## 2. 核心数学公式与数值容限

1. **NFKC 精确字符与 UTF-8 字节偏移映射**：
   对原串每个 Unicode 码位 $c_i$ 记录前缀 UTF-8 字节累计偏移 $B[i] = \sum_{j < i} |\text{utf8}(c_j)|$。规范化切片 $[n_s, n_e)$ 通过映射表还原至 $[i_s, i_e)$ 及字节区间 $[B[i_s], B[i_e])$，满足：
   $$\text{raw}[i_s:i_e] \equiv \text{raw\_bytes}[B[i_s]:B[i_e]].\text{decode}(\text{"utf-8"})$$

2. **站段 ACL 确定性优先级裁决**：
   对同一条文匹配的所有规则按元组 $(-\text{priority}, -\text{specificity}, \text{rule\_id})$ 排序，并在有效优先级冲突（$\text{priority}_{\text{deny}} \ge \text{priority}_{\text{allow}}$）时执行 `DENY` 覆写 `ALLOW`，同时强制条款域边界隔离（非 `ALL` 域必须与凭证局/段/线别一致且 `clause_rank <= cred_rank`）。

3. **技规半开区间与重叠仲裁**：
   条文在评估时刻 $t$ 有效当且仅当 $\text{status} = \text{ACTIVE}$、$t \ge \text{effective\_from}$ 且（$\text{effective\_to} = \text{None}$ 或 $t < \text{effective\_to}$）。同族活跃条文若满足 $\max(s_a, s_b) < \min(e_a, e_b)$ 则记为 `ERR_REVISION_OVERLAP` 并保留高修订号版本。

4. **混合检索 RRF / Z-Score 融合与 IPS 位置纠偏**：
   - RRF 模式：$\text{score}_{\text{rrf}}(d) = w_{\text{bm25}}\frac{1}{k + r_{\text{bm25}}(d)} + w_{\text{dense}}\frac{1}{k + r_{\text{dense}}(d)}$，对任意正定缩放 $\alpha \cdot \text{BM25}(d)$（$\alpha > 0$）保持排序严格不变。
   - Z-Score 模式：$z(x) = \text{clip}\!\left(\frac{x - \mu}{\max(\sigma, 10^{-12})}, -c, c\right)$。
   - IPS 纠偏：$\text{propensity}(r) = \max(p_{\min}, r^{-\eta})$，$w_{\text{ips}} = 1 / \text{propensity}(r)$，并通过相关性门控因子缩放历史点击增益，避免高曝光无关文档反超主题命中条款。

5. **数值稳定 LogSumExp、温度缩放与 ECE**：
   $$\text{LogSumExp}(x) = m + \log \sum_i \exp(x_i - m), \quad m = \max_i x_i$$
   $$p_i(T) = \frac{\exp(x_i / T - \text{LogSumExp}(x / T))}{\sum_j \exp(x_j / T - \text{LogSumExp}(x / T))}$$
   在极端输入 $x \in [-800, +800]$ 下相对 `decimal.Decimal`（精度 80 位）参考基线绝对误差小于 $10^{-6}$。
   期望校准误差（ECE）：$\text{ECE} = \sum_{b=1}^{B} \frac{|B_b|}{N} |\text{acc}(B_b) - \text{conf}(B_b)|$。

6. **OOD 拒识门限**：
   仅统计信息量词（双字切分及技术编码）词法重叠度 $\text{max\_lex}$ 与 64 维特征哈希余弦 $\text{max\_cos}$；当 $\text{max\_lex} < \text{ood\_min\_lex\_overlap}$ 且（$\text{max\_cos} < \text{ood\_min\_cosine}$ 或 $\max \text{BM25} < 0.5$）时触发 `ERR_OOD_NON_SIGNAL_QUERY`，`ood_abstained=True` 并返回空候选集。

## 3. 退化样本与错误原因码表

| 原因码 | 触发模块 | 含义 |
|---|---|---|
| `ERR_EMPTY_TURN` | `interlock_turn_parser` | 空输入或空轮次列表 |
| `ERR_CONTROL_CHAR_ONLY` | `interlock_turn_parser` | 仅包含零宽/控制/空白字符 |
| `WARN_COREF_UNRESOLVED` | `interlock_turn_parser` | 出现指示代词但无合法前文设备实体 |
| `ACL_DENY_CONFLICT_OVERRIDE` | `depot_acl_pruner` | ALLOW 与 DENY 同优先级或更高优先级冲突时 DENY 胜出 |
| `ERR_REVISION_OVERLAP` | `techrule_ttl_filter` | 同族多个 ACTIVE 修订有效窗口存在交集 |
| `ERR_MALFORMED_INTERVAL` | `techrule_ttl_filter` | `effective_to <= effective_from` 非法时间窗 |
| `ERR_OOD_NON_SIGNAL_QUERY` | `signal_hybrid_ranker` | 分布外非信号规程查询，触发安全拒识 |
| `ERR_NO_AUTHORIZED_ACTIVE_CLAUSES` | `signal_hybrid_ranker` | ACL 与 TTL 裁剪后可用候选文档数为 0 |
| `ERR_UTF8_OFFSET_MISMATCH` | `relay_span_verifier` | 引文 UTF-8 字节区间与原串字符区间不一致 |
| `ERR_SPAN_HASH_MISMATCH` | `relay_span_verifier` | 引文内容或 SHA-256 摘要被篡改 |
| `ERR_ABOLISHED_CLAUSE_CITED` | `relay_span_verifier` | 试图引用非 ACTIVE 状态条文 |
| `ERR_STALE_VERSION` | `rail_rule_versioner` | SQLite WAL 乐观锁拒绝陈旧 `expected_version` 写入 |
| `OK_DOWNGRADE_APPLIED` | `credential_downgrade` | 首次提交的个人凭证降密已生效（密级下调、版本 +1、写一条事件） |
| `OK_DOWNGRADE_IDEMPOTENT_REPLAY` | `credential_downgrade` | 同一 `downgrade_id` 超时重试命中幂等台账，回放原裁决且不再变更凭证 |
| `ERR_DOWNGRADE_TARGET_NOT_LOWER` | `credential_downgrade` | 降密目标密级不低于当前密级，拒绝变更 |
| `ERR_INVALID_CLEARANCE` / `ERR_UNKNOWN_CREDENTIAL` | `credential_downgrade` | 非法密级标签 / 未知凭证号 |
| `UNSIGNABLE_BASIS_WITHDRAWN` | `issuance_signing` | 结论原依据条文在当前凭证下被 ACL 抽走，该结论不予签发（通用段仍可单独签发时整单为 `PARTIALLY_SIGNED`） |
| `ERR_QUERY_ID_REQUIRED` / `ERR_ISSUANCE_NOT_FOUND` | `server` | 签发回读接口缺少 `query_id` / 指定序号签发单不存在 |
