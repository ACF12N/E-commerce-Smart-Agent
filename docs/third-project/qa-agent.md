# 异步质检 Agent 设计（P0-4）

> 定位：**独立 Agent**，不是客服图里的一个节点。独立进程（`python -m app.qa.worker`）、独立状态（QaState）、独立提示词（中文质检员）、独立 LangGraph 入口（collect_context → llm_review）。与接待 Agent 构成"接待 + 质检"双 Agent 协作。
> 权限边界：质检 Agent **不自动退款、不自动处罚、不给顾客发消息**；输出全部是建议，人工可标记"已复核/误判"。

## 1. 事件链路（复用现有 outbox + RabbitMQ，不另起消息系统）

```text
坐席点击"交还智能客服"
  → admin.return_thread_to_agent（原有事务）
      状态 human → agent + 系统消息
      [新增] queue_handoff_returned()：同一事务写 agent_outbox_event   ← 事务回滚则事件消失
  → [新增] publish_pending_events()（app lifespan 后台循环，2s）
      skip_locked 行锁取未发布行 → kombu 发布到 agent.support.events（topic, durable）
      成功标记 published_at；失败 attempts+1 下轮重试
      发布成功但 commit 失败 → 重发（至少一次投递）
  → [新增] qa_worker（独立 compose 服务）
      队列 agent.qa.tasks（routing support.#），DLQ agent.qa.tasks.dlq
      信封严格校验（extra=forbid，eventType/schemaVersion 白名单）
      inbox_events 按 eventId 去重（复用现有 inbox 表与唯一键）
      跑质检图 → inbox + qa_review 同事务提交后才 ack
      坏事件 → reject(requeue=False) 进 DLQ；持久化失败 → reject(requeue=True) 安全重放
```

与商城事件链路共用同一 RabbitMQ broker、同一 outbox/inbox 模式；exchange/queue 独立（`agent.support.events` / `agent.qa.tasks`），避免污染商城事件消费者（其 eventType 白名单会拒收质检事件）。

**触发口径**：只在"人工接待结束交还"时发事件。排队超时/顾客取消（无人接管）不触发——没有坐席服务可质检；转派不触发——接待未结束。

## 2. 质检输入与输出

输入（全部只读）：
- 会话记录：MessageCard 按 thread 取最近 200 条中的后 60 条；**排除 internal 加密备注**（坐席隐私不进入质检）；每条先 `redact_pii` 再进模型；
- 适用政策版本：从会话中 agent 消息的 `[citation … policy_id=…; version=…]` 标记确定性提取（不靠模型回忆）；
- 订单/售后上下文：以会话中已出现的工具结果与引用为限（质检不额外调商城接口，避免扩大数据面）；
- 确定性检查（先于模型）：投诉/升级词（投诉/12315/12345/工信部/消协/律师函/起诉/曝光/媒体）、激烈措辞、坐席零回复、坐席回复含明文 PII、最后一条顾客消息无回复。每项 finding 携带 message_ids，可回溯。

输出（qa_review 表，结构化）：工单摘要、问题分类（售后退款/物流发货/商品咨询/政策咨询/投诉升级/其他）、SOP 合规发现（确定性 + 模型）、客户情绪（平稳/不满/愤怒/未知）、风险等级（低/中/高）、建议后续动作、需人工核对项、适用政策版本、消息范围（first/last/count）、error_code。

可信性约束：模型输出再脱敏一次才落库；不确定结论必须进 needs_human_review；确定性风险信号自动追加"需人工确认"；模型失败 → status=failed + "质检模型调用失败，本单需人工复核"，**不抛异常、不影响主客诉流程**（异步隔离 + 失败降级双保险）。

## 3. 存储与迁移

- `agent_outbox_event`：event_id 唯一、published_at、publish_attempts；
- `qa_review`：event_id 唯一（幂等键）、人工标记 reviewed_by/review_mark(reviewed|misjudged)/reviewed_at、error_code 只存异常类名；
- 迁移 `7e2a91c4d8b3`（挂 c2b8e7d4a691 之后，alembic heads 验证单一 head）。

## 4. 工作台只读质检面板

- Agent API：`GET /api/v1/qa-reviews?thread_id=`、`GET /api/v1/qa-reviews/{id}`、`POST /api/v1/qa-reviews/{id}/mark`（mark 仅限 reviewed/misjudged，Literal 校验）。全部 `get_admin_user_id`（服务端 JWT is_admin 声明）守卫；顾客端点不暴露任何质检数据。
- Desk BFF：`/api/qa-reviews`、`/api/qa-reviews/[reviewId]`、`/api/qa-reviews/[reviewId]/mark`（admin Cookie + BFF secret 转发，mark 校验同源）。
- UI：会话详情侧栏 QaPanel——状态/分类/风险/情绪/摘要/需人工核对/建议动作/适用政策 + "已复核/误判"按钮 + 明示"质检建议不触发退款、处罚或给顾客发消息"。

## 5. PII 与日志卫生

- 进模型前逐条 redact_pii；模型输出落库前二次 redact；
- 日志只出现 event_id、异常类名、decision 等元数据；发布失败不打印 payload；
- 测试用假手机号验证：会话脱敏、模型输出脱敏、异常消息含手机号时日志不含手机号（caplog 断言）。

## 6. 测试（test/test_qa_agent.py，24 项，实跑全过）

信封校验/ack 语义（成功 ack、坏事件 DLQ、瞬时失败 requeue）；重复事件不重跑质检；inbox+review 原子提交；并发唯一键冲突安全返回；确定性检查（投诉/辱骂/零回复/PII/未回复）各带消息 ID；政策引用只认 agent 消息；collect 脱敏；模型成功输出再脱敏；模型失败降级且日志无 PII；空会话标记人工；端到端假模型跑通（含风险信号追加）；outbox 纯事务内 add、发布批次只标记成功者；mark 端点写入人工标记、非法 mark 拒绝、404；源码契约（交还先写 outbox 后 commit、三端点 admin 守卫、compose qa_worker、Desk 面板存在）。

全量回归：**182 passed, 0 failed**（109 基线 + 21 P0-2 + 28 P0-3 + 24 P0-4）。

## 7. 已知限制

- 真实 RabbitMQ 投递/消费、Desk 面板渲染属 Docker 端到端待验证项（用户暂缓部署）；当前结论来自单测与源码契约。
- 质检不调商城接口补全订单上下文，仅用会话内已有证据；需要更丰富上下文时走 P1 只读扩展。
- 发布循环在 app 进程内（RABBITMQ_URL 为空时不启动）；独立调度进程属 P1 可选项。
- 情绪/风险分级是模型建议，未做人工标注校准；面板保留"误判"标记用于后续统计误判率（当前无数据，不写数字）。

> AI生成
