# 售后资格判定与写操作护栏（P0-3）

> 原则：**在现有预览/确认链路上扩展，不重写**。Java 商城的 preview/confirm 状态机一行未改（红线 3）；新增的是 Agent 侧确定性规则层 + BFF 预览前闸门。规则引擎是纯函数，只消费只读数据，**不调用任何写接口，不调用 LLM 判资格或算钱**。

## 1. 分层与调用链

```text
顾客面板/Widget
  → BFF POST /api/refund/preview
      → [新增] Agent POST /api/v1/after-sales/eligibility   ← 确定性规则层（只读）
          → Java GET /agent/commerce/orders/{id}            （归属由会员 token 决定）
          → Java GET /agent/commerce/orders/{id}/refund-lines（剩余可退数量投影）
      → decision != allow_preview → 409 拒绝，预览不发生
      → 规则层不可达/非200 → 503，预览不发生（fail-closed，绝不降级绕过）
      → [原有] Java POST /agent/commerce/actions/refund/preview（10分钟 token + preview_hash）
  → 顾客显式确认
  → BFF POST /api/refund/confirm
      → [原有] Java confirm：SERIALIZABLE + 行锁 + hash/trace 校验 + 幂等键
        + 订单状态快照比对 + 金额重算 → 创建售后申请（不退款）
```

聊天内退款草稿流（LangGraph interrupt → handoff）保持上游行为不变：它只产生草稿，真正写路径仍必须经过上面的预览/确认闸门。

## 2. 规则表（app/services/after_sales_rules.py）

判定顺序：R0 类别 → R3 订单行/数量 → 订单状态 → R1/R2 时间窗 → R4 金额 → R5 运费。

| 规则 | 内容 | 依据（policy_id/版本） |
| --- | --- | --- |
| R0-CATEGORY | 原因类别限 no_reason / quality / store_fault，未知→转人工 | — |
| R1-NO-REASON-WINDOW | 签收次日起 7 天；无签收记录按发货+7 天推定；已拆封/已激活→拒绝（质量问题不受影响）；待付款→走取消订单；未发货→发货前退款；状态∉{1,2,3}→转人工 | XC-RNR v2、XC-OPENED v2 |
| R2-QUALITY-WINDOW | 签收≤7 天可退（列明凭证）；8–15 天→换货/维修，拒绝直接退款；>15 天→保修；store_fault 不受无理由时间窗限制 | XC-QUAL v1、XC-WAR v1 |
| R3-LINE-QUANTITY | 只能退本订单行；数量正整数且≤Java refund-lines 剩余可退；投影不可用→转人工（fail-closed，不猜数量） | XC-RNR v2 |
| R4-AMOUNT | 金额 = 订单行 realAmount（优惠分摊后实付单价）× 数量，Decimal 精确到分；与 Java confirm 重算同口径；单价缺失/非法→转人工，≤0→拒绝；**绝不由 LLM 自报** | XC-RNR v2 |
| R5-SHIPPING | quality / store_fault → 店铺承担；no_reason → 顾客承担 | XC-FEE v1 |

输出 schema（`EligibilityResult.as_dict()`）：`eligible / decision(allow_preview|need_materials|reject|route_human) / rule_id / reasons / policy_refs[{policy_id,version,section}] / required_materials / next_action / expected_refund_amount / shipping_responsibility / evaluated_at`。每个结论都带政策条款与版本，可追溯。

时间解析兼容 Java JSON 的 ISO 字符串与 epoch 秒/毫秒；测试注入固定时钟保证可复现。

## 3. 写操作护栏矩阵（谁保证、怎么验证）

| 风险 | 保证方 | 验证 |
| --- | --- | --- |
| 预览阶段零写操作 | 规则层纯函数；Agent CommerceClient 只允许 GET 白名单（新增 refund-lines 也是 GET）；Java preview 只插 action 行不动业务状态 | test_refund_lines_is_allow_listed_read_and_writes_stay_rejected（POST preview/confirm 在网络 IO 前被拒） |
| 未确认不执行 | Java confirm 必须携带有效 token+hash+trace；聊天"确定"文本不构成确认（上游设计） | 上游 interrupt/resume 测试 + Java 契约断言 |
| 重复确认不产生两笔 | Java：CONSUMED+同幂等键→原样返回；claimed 条件更新防并发 | test_java_confirm_keeps_idempotency_expiry_snapshot_and_amount_recheck |
| 预览过期/状态变化 | Java：expires_at 10 分钟、order_status_at_preview 比对、金额重算比对，任一不符要求重新预览 | 同上契约断言 |
| 跨用户访问 | Java 所有查询绑定 member_id（来自认证 principal，非 LLM/客户端自报）；Agent 端点不接受任何 member/user 字段；外单/他人单统一 404 不可区分 | test_endpoint_foreign_order_is_indistinguishable_404、test_endpoint_body_cannot_carry_a_member_identity |
| 规则层故障绕过 | BFF fail-closed：不可达/非200→503，绝不直连 Java preview | test_bff_preview_gate_is_fail_closed_and_precedes_java_preview（静态契约：闸门先于 preview、503/409 分支存在） |
| 未经确认写操作数 | 目标恒为 0；评测集含注入/越权用例（P0-6 实测） | 待 live 评测 |

审计：eligibility 端点输出结构化日志（trace_id + decision + rule_id；拒绝访问记 warning，不含手机号/地址/问题文本）；沿用全链路 X-Trace-Id。

## 4. BFF 接口变化（向后兼容）

`POST /api/refund/preview` 请求体新增**可选**字段：`reasonCategory(no_reason|quality|store_fault)`、`opened`、`activated`；缺省 no_reason/false/false（面板退款以"拍错/不想要"为主场景；质量问题当前经人工受理，见局限）。转发 Java 时剥离这三个闸门专用字段，Java 契约不变。

## 5. 测试结果（实跑）

- 新增 test/test_after_sales_rules.py **28 项**：R1 时间窗/拆封/激活/状态分支/签收推定，R2 三档时限+凭证+拆封不影响质量索赔，R3 越行/超量/投影缺失，R4 分摊金额/缺失/零值，R5 定责，只读边界，端点 404/fail-closed/身份字段禁入，Java 护栏与 BFF 闸门契约。
- 全量回归：**158 passed, 0 failed**（基线 109 + P0-2 21 + P0-3 28），连续两轮稳定。
- 如实记录：期间上游 test_human_handoff::test_wait_lifecycle_and_stale_actions 出现过一次时间边界抖动失败，单独与全量复跑均通过；非本次改动引入（该测试不经过新增代码路径）。

## 6. 已知局限

- Widget UI 尚未暴露 reasonCategory/opened/activated 选择控件（BFF/端点已支持）；当前缺省按无理由处理，质量/拆封场景由人工核实。UI 增补列入后续小步迭代。
- 规则层的品类判定是类目级保守口径（3C 拆封一律按 XC-OPENED v2 除外），未做逐 SKU 白名单；真实运营需按商品类目细化。
- BFF 闸门为静态契约测试 + 待 Docker 端到端验证；Java 侧行为由上游契约测试与源码断言覆盖，未在本环境实跑 Java 集成测试（需 Maven/Docker，暂缓项）。
- `need_materials` 决策值已预留：现行流程凭证在申请创建后补充（上游证据上传链路），故质量索赔在 7 天内直接 allow_preview 并列明 required_materials，不阻断流程。

> AI生成
