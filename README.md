> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# railway_signal_rag · 铁路信号维护规程对话检索与工务权限失效引擎

基于 **Python 3.11 纯标准库**构建的铁路电务信号运维 RAG 检索引擎与权限-版本联动失效系统，覆盖 `ZPW-2000A`、`S700K`、`ZYJ7`、`CTCS-2/3`、`DS6-K5B` 等联锁/列控信号设备排障场景，提供纯后端 CLI 与 `ThreadingHTTPServer` JSON API，零第三方依赖，原生支持 `linux/arm64`（M 系列 Mac）与 `linux/amd64` 离线容器运行。

## 核心能力与架构

项目在 `src/railway_signal_rag/` 下划分为 7 个物理隔离的领域子包，由 `pipeline.py` 串联：

1. `interlock_turn_parser`：电务多轮故障对话指代消解与 NFKC/Emoji/全角字符精确字符及 UTF-8 字节偏移映射。
2. `depot_acl_pruner`：检索前铁路局/电务段/线别/密级确定性 ACL 裁剪（同优先序 `DENY > ALLOW`，规则顺序无关）。
3. `techrule_ttl_filter`：铁总技规修订链 `[effective_from, effective_to)` 半开区间过滤与重叠修订冲突隔离。
4. `signal_hybrid_ranker`：BM25 + 64 维特征哈希稠密语义 RRF/Z-Score 融合、相关性门控 IPS 曝光纠偏、稳定 LogSumExp 温度校准与 OOD 拒识。
5. `relay_span_verifier`：排障依据逐句溯源核验（原串字符偏移、UTF-8 字节偏移、SHA-256 摘要及 ACTIVE 状态核查）。
6. `rail_rule_versioner`：基于 SQLite WAL 的规程修订与 ACL 规则乐观锁版本管理（`row_version` CAS 拒绝陈旧提交）及跨模块缓存失效联动。
7. `signal_rag_journal`：排障凭证与缓存失效审计台账持久化、当前纪元零引用作废条文一致性对账与原子 JSON 清单导出。

详尽算法规格与陷阱映射见 [docs/SPEC.md](docs/SPEC.md)。

## 快速启动与验证

### 1. 运行完整单元测试（50 条测试）

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

### 2. 运行 CLI 演示与退化场景演练

```bash
PYTHONPATH=src python3 -m railway_signal_rag.cli demo
PYTHONPATH=src python3 -m railway_signal_rag.cli degraded
PYTHONPATH=src python3 -m railway_signal_rag.cli audit
```

### 3. 启动标准库 HTTP JSON 服务

```bash
PYTHONPATH=src python3 -m railway_signal_rag.server --host 0.0.0.0 --port 8000
```

或使用 Docker Compose 一键启动（默认宿主机端口 `18618` 映射容器 `8000`）：

```bash
docker compose up --build
```

### 4. 核心 API 路由

| 方法 | 路径 | 用途 |
|---|---|---|
| `GET` | `/healthz` | 服务健康检查与当前 WAL 策略/修订纪元快照 |
| `GET` | `/routes` | JSON 路由清单 |
| `GET` | `/api/v1/signal/journal` | 查询排障凭证、失效联动记录及一致性对账结果 |
| `POST` | `/api/v1/signal/query` | 提交多轮信号故障追问并输出可溯源排障依据单 |
| `POST` | `/api/v1/signal/acl/prune` | 预览指定站段凭证的检索前 ACL 裁剪结果 |
| `POST` | `/api/v1/signal/rules/mutate` | 乐观锁废止旧技规或收紧站段 ACL 并触发下游缓存失效 |
| `POST` | `/api/v1/signal/degraded-check` | 运行 OOD 拒识、陈旧版本拒绝及废止失效传播验证 |

## 目录结构

```text
├── configs/signal_rag_defaults.json
├── docs/
│   └── SPEC.md
├── sample_data/
│   ├── depot_acl_policies.json
│   ├── interlock_fault_turns.json
│   └── signal_techrules_corpus.json
├── src/railway_signal_rag/
│   ├── core/signal_db.py
│   ├── interlock_turn_parser/
│   ├── depot_acl_pruner/
│   ├── techrule_ttl_filter/
│   ├── signal_hybrid_ranker/
│   ├── relay_span_verifier/
│   ├── rail_rule_versioner/
│   ├── signal_rag_journal/
│   ├── pipeline.py
│   ├── cli.py
│   └── server.py
└── tests/
```
