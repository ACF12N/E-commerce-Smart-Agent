# 电商智能客服与售后 Agent（3C 数码）· 二次开发总览

> 一句话定位：**基于开源商城（macrozheng/mall 教学底座）二次开发**的电商智能客服与售后 Agent——政策 RAG 带版本裁决与可追溯引用、售后写操作确定性护栏、人工接管 + 独立异步质检 Agent 双 Agent 协作、导购线索最小闭环，以及 108 条自建评测集与可重复回归。
>
> 事实边界：商城后端来自开源项目，本项目做的是 **Agent 层、业务集成层、质检与评测层**的增量。虚构店铺"星潮数码"，全部政策/订单/联系方式为虚构测试数据。上游署名与许可见 `third_party/NOTICE`、`third_party/UPSTREAMS.md` 与各 app 的 LICENSE；本项目改动逐 commit 记录于 [changes.md](changes.md)。

## 1. 架构与链路

```text
顾客浏览器（商城 H5 :5173）
  └─ 同源 /support iframe（React Widget）
       └─ agent_bff（Next.js :3000，HttpOnly 会员 Cookie，token 交换）
            ├─ commerce-java（Spring Boot :8085，mall 底座）
            │    会员/商品/订单/物流只读投影 + 售后 preview/confirm 状态机（唯一写边界）
            └─ app（FastAPI :8000，Python AI 层）
                 LangGraph：intent_router → GUIDE/ORDER/POLICY/REFUND/fallback
                 ├─ GUIDE：商品搜索/详情 + 线索捕获（P0-5）
                 ├─ POLICY：pgvector 检索 → 版本裁决 → 引用/拒答（P0-2）
                 ├─ REFUND：草稿 interrupt → 显式确认 → handoff（写仍走 Java）
                 └─ 售后资格规则层（P0-3，BFF 预览前 fail-closed 闸门）
人工工作台 agent_desk（:3001）：接管/回复/转派/交还 + 质检面板 + 线索面板
异步链路（同一 RabbitMQ）：
  商城事件：Java outbox → mall.agent.events → inbox 去重消费（上游）
  质检事件：交还智能客服 → Agent outbox（同事务）→ agent.support.events
            → qa_worker 独立进程（独立 LangGraph/提示词）→ qa_review 落库（P0-4）
存储：PostgreSQL+pgvector（政策/消息/接管/inbox/outbox/质检/线索）、Redis（checkpoint/限流/坐席在线）、MySQL（商城）、MinIO（凭证）
```

## 2. 关键数据流

- **政策问答**：问题脱敏 → 1024 维向量检索（候选 12、阈值 0.5）→ 生效窗口/版本裁决（旧版永不引用、冲突按生效日期、全失效拒答）→ 证据+确定性引用 → LLM 生成 → 末尾确定性追加版本说明与 Sources。
- **售后退款**：面板预览 → BFF 先调 Agent 资格规则层（5 规则，只读，金额=订单行实付×数量 Decimal）→ allow_preview 才进 Java preview（10 分钟 token+hash）→ 顾客显式确认 → Java confirm（SERIALIZABLE+幂等键+状态快照+金额重算）→ 创建售后申请（不直接退款）。
- **人工接管 → 质检**：顾客请求人工 → pending_human（120s 超时）→ 坐席接管 → 交还 → 同事务写 outbox → 发布 → 质检 worker 幂等消费 → 脱敏会话+确定性 SOP 检查+结构化 LLM 复核 → qa_review → 坐席只读面板标记"已复核/误判"。
- **导购线索**：购买意向 → 匿名线索（用途/预算/类目/脱敏摘要）→ 用途预算双缺失才澄清 → 手机号+显式同意语才 Fernet 加密保存+脱敏展示；无任何营销外呼能力。

## 3. 我改了什么（与上游的区别）

| 增量 | 内容 | 文档 |
| --- | --- | --- |
| P0-2 | 12 份星潮数码虚构政策（含 2 组新旧冲突对）、frontmatter 元数据、section 切分、检索后确定性版本裁决、全失效/无依据拒答、引用扩展 policy_id/section/effective_from | [rag-policy.md](rag-policy.md) |
| P0-3 | 5 规则售后资格引擎（纯函数只读）、Agent 资格端点、BFF 预览前 fail-closed 闸门、CommerceClient 只读 refund-lines | [after-sales-guardrails.md](after-sales-guardrails.md) |
| P0-4 | Agent 侧 outbox+发布循环、独立质检 Agent（独立进程/图/状态/提示词）、inbox 幂等消费、qa_review 表、坐席只读质检面板+人工标记 | [qa-agent.md](qa-agent.md) |
| P0-5 | sales_lead 表、匿名意向+澄清问句、显式同意门控的加密联系方式、坐席线索面板 | [lead-capture.md](lead-capture.md) |
| P0-6 | 108 条自建评测（24 holdout）、offline/live 双模式 runner、评测发现并修复 3 个真实缺陷、上游偶发测试根因定位与测试侧修复 | [eval-report.md](eval-report.md) |
| 缺陷修复 | 商品详情 null 投影崩溃、版本平局预发布压过正式版、顾客端 public_sources 丢失版本化引用 | changes.md |

上游已有且**未重写**：LangGraph 工作流骨架、Java preview/confirm 状态机、人工接管状态机、商城事件 outbox/inbox、SSE 流式对话、BFF 同源安全边界。

## 4. 怎么跑

见 [runbook.md](runbook.md)（Windows/PowerShell/Docker 命令与常见问题）。当前已验证：全量单测 **200 passed**、离线评测 **84/84**；Docker 端到端与 live 评测待环境（LLM Key/embedding）就绪后执行，未跑不写。

## 5. 文档索引

- [00-baseline.md](00-baseline.md) 基线复现与缺口清单
- [design-decisions.md](design-decisions.md) 设计决策与理由
- [demo-script.md](demo-script.md) 3-5 分钟演示脚本
- [resume-notes.md](resume-notes.md) 简历素材（课程格式）
- [interview-notes.md](interview-notes.md) 面试问答（12 题）
- [eval-report.md](eval-report.md) 评测报告
- [changes.md](changes.md) commit 与功能对应
- [final-report.md](final-report.md) 最终中文报告

> AI生成
