# 00 · 基线复现报告（P0-1）

> 状态：**代码级基线已完成**；Docker 端到端复现按用户指示暂缓（2026-12-17），待代码改造完成后统一执行。
> 本报告区分「已实际运行验证」与「仅代码审读确认」，不把未跑的东西写成已跑。

## 1. 基线锁定

| 项 | 值 |
| --- | --- |
| 上游仓库 | https://github.com/WangWeiqiang-UCAS/E-commerce-Smart-Agent |
| 固定基线 | main @ `647f9f651b60a0ef777013e102294b535a7ede66`（2026-12-14，Merge PR #5 feat/support-desk-workspace） |
| 本地克隆 | `E:\github-repos\E-commerce-Smart-Agent`（独立目录，不在简历目录内） |
| 工作分支 | `feat/third-project`（自基线切出；只提交到本地/自己的 fork，不推上游） |
| 克隆校验 | `git log -1` = 647f9f6；`git status` 干净 |

## 2. 环境

- Windows + PowerShell 5.1；Python 3.12.13（`py -3.12`）。
- 项目隔离虚拟环境 `.venv/`（不污染全局；`.gitignore` 已覆盖）。无 Poetry，按 `pyproject.toml` 约束用 pip 安装。
- 关键依赖实装版本：fastapi 0.128.8 / langchain 1.7.0 / langchain-openai 1.8.10 / langgraph 1.3.3 / langgraph-checkpoint-redis 0.3.9 / sqlmodel 0.0.31 / pgvector 0.4.2 / pytest 9.2.0 / pytest-asyncio 1.5.0 / httpx 0.28.1 / redis 7.4.1 / kombu 5.7.0 / alembic 1.20.1 / cryptography 46.0.7 / uvicorn 0.40.0。完整清单：`.venv/installed.txt`（不入库）。
- pip 镜像：清华源返回 403，改用阿里云源安装成功（已记录，runbook 会写明）。
- Docker Desktop 已安装（CLI 29.10.1）；本轮未启动 compose 栈。

## 3. 已实际运行的验证

### 3.1 全量单元测试（无需 Docker，内存图 + mock）

命令（仓库根目录）：

```powershell
$env:RATE_LIMIT_ENABLED='false'
.\.venv\Scripts\python.exe -m pytest -q test
```

结果：**109 passed, 0 failed, 4 warnings, 7.64s**（原始输出 `.temp/baseline-pytest.txt`，不入库）。
warnings 均为测试用短 HMAC key 的 InsecureKeyLengthWarning 与 pytest-asyncio 配置提示，非功能问题。

覆盖（按测试文件）：路由与 interrupt/resume（test_agent_workflow）、SSE 持久化（test_chat_stream_persistence）、人工接管/超时/交还（test_human_handoff）、政策引用（test_policy_citations）、安全边界/越权（test_security_boundaries）、事件消费幂等（test_commerce_consumer_delivery）、ETL 安全（test_policy_etl_safety）、契约对齐（test_contract_alignment）等 21 个文件。

### 3.2 离线评测（评分器跑上游录制结果）

```powershell
.\.venv\Scripts\python.exe -m evals.regression.run --dataset evals\datasets\agent_eval_sample.jsonl --results evals\regression\baseline_results.jsonl
```

结果：8/8 PASS；citation_correctness=100%、tool_parameter_accuracy=100%、refusal_rate=100%、overall=100%；p95_first_token=520ms、p95_read_only=1450ms。

**口径声明**：`evals/regression/run.py` 只对「录制的结果 JSONL」评分，仓库**没有**驱动真实 LLM 的 live runner；上述数字是上游录制样本的评分，**不是**本环境实跑 LLM 的实测。95%/98%/98%/P95 门槛（evals/README.md）是目标值。P0-6 将自建 live runner + 80-120 条用例后才有本环境实测数字。

## 4. 仅代码审读确认的现状（未实跑）

已通读：README、target-architecture、storefront_customer_support_integration、after-sales-guardrails、evals/README、workflow.py、nodes.py、handoff.py、chat.py、admin.py、commerce_consumer.py、commerce_client.py、safety.py、state.py、main.py、etl_policy.py、AgentCommerceController.java、AgentRefundActionServiceImpl.java、BFF refund preview/confirm/chat 路由、migrations 链。

### 4.1 现状可用的能力（代码+单测证实）

- LangGraph 确定性工作流：intent_router → GUIDE/ORDER/POLICY/REFUND/fallback 五个子图；退款写意图在 `interrupt` 处暂停，显式 confirmed 才产生 handoff。
- 商城读工具全部走 allow-listed Java API（CommerceClient 只允许 GET 白名单路径），订单/商品/物流/售后均有投影脱敏。
- 写操作边界在 Java：preview 生成 10 分钟短时效 token + preview_hash；confirm 校验 hash/trace/幂等键/订单状态快照/金额重算，SERIALIZABLE 事务；重复确认幂等返回原结果；金额 = 订单行 real_amount × 数量（优惠分摊后实付）。
- 人工接管：agent → pending_human → human → agent 状态机，DB 行锁 + 超时清理循环 + Redis 坐席在线状态；内部备注 Fernet 加密、顾客历史过滤 internal。
- 事件链路：Java outbox → RabbitMQ `mall.agent.events` → Agent inbox 按 eventId 去重，坏事件进 DLQ，持久化失败 requeue。
- 政策 RAG：pgvector 1024 维 HNSW，余弦距离 top5、阈值 0.5；引用由检索侧确定性生成（source/version/chunk_id/document_id），模型漏写时自动补 Sources；无证据时固定拒答文案，不调模型。
- ETL：按 source 文件名整替旧版本，全部片段嵌入成功才原子提交，失败保留旧版。

### 4.2 缺口清单（= 本次二次开发的工作面）

| # | 缺口 | 对应阶段 |
| --- | --- | --- |
| G1 | `retrieve()` 只过滤 `is_active`，**无版本/生效日期裁决**：同政策新旧版本共存时会一起被检索；无冲突条款按生效日期选择的逻辑；ETL 按文件名整替，无法表达「旧版失效但留档」 | P0-2 |
| G2 | 政策元数据只有 page/chunk_index/document_id/version，**无 policy_id/effective_from/effective_to/status/section**；`data/` 目录不存在，无任何垂直政策文档 | P0-2 |
| G3 | 售后草稿仅校验数量/原因/单订单行，**无确定性资格规则层**（7天窗、保修期、运费定责、材料要求），资格判断完全依赖 Java 预览与 LLM | P0-3 |
| G4 | `return-to-agent` 只写系统消息，**不发事件**；无质检 Agent、无质检表、无工作台质检面板；Agent 侧无 outbox（只有 Java 侧有） | P0-4 |
| G5 | guide 节点只做商品搜索/详情，**无线索记录**；无购买意向澄清、无匿名意向存储、无联系方式同意/加密链路 | P0-5 |
| G6 | 评测只有 8 条上游样本 + 录制结果评分器，**无 live runner、无自建用例集、无 holdout、无分类别指标** | P0-6 |
| G7 | 无本项目文档层（docs/third-project/ 不存在） | P0-7/8 |

### 4.3 已知限制/风险（改造时须遵守）

- LLM/embedding 均为 OpenAI 兼容外部 API，`.env` 未配置真实 Key；本轮全部验证不依赖真实模型调用。实跑前需配置聊天模型 + 1024 维 embedding（二选一：兼容 API 或本地适配器），届时单独确认。
- `nodes.py` 的 `extract_quantity` 对「十/百/小数」件数返回 0（拒绝），规则层沿用该保守口径。
- 订单状态码（mall 口径）：0 待付款、1 待发货、2 已发货、3 已收货、4 已完成、5 已关闭；Java 可退行限定 status ∈ {1,2,3} 且 real_amount>0。
- 迁移链 head = `c2b8e7d4a691`；新表迁移挂在其后。
- 红线遵守情况：未改 `apps/commerce-java` 任何业务逻辑；未提交密钥/真实 PII；未复制教程截图；未虚构指标。

## 5. Docker 端到端复现（暂缓项，恢复时执行）

按 README：`docker compose up -d --build` → 确认 mall_web/commerce_java/agent_bff/agent_desk healthy、`/health` healthy、migrate Exited(0) → test/123456 顾客 + tutorial_agent 坐席 → 跑通商品咨询/查订单/转人工/交还/退款预览五场景 → 结果补录进本报告第 3 节。
当前阻塞：用户指示先改代码；LLM Key 与 embedding 服务未配置（实跑对话前必须解决）。

## 6. 退出条件核对

- [x] 干净克隆锁定基线 commit，工作区干净
- [x] 现有测试全量实跑并记录原始结果（109 passed）
- [x] 现有评测脚本实跑并记录（8/8，录制结果口径已声明）
- [x] 功能现状/缺口清单基于实际代码而非 README 猜测
- [ ] 干净环境 Docker 复现（用户指示暂缓，恢复条件见第 5 节）

> AI生成
