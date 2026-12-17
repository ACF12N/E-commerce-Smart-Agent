# 改动说明（commit ↔ 功能）

基线：上游 main @ `647f9f651b60a0ef777013e102294b535a7ede66`（2026-12-14）。分支 `feat/third-project`，只推自己的 fork/分支。上游 README、LICENSE、third_party/NOTICE、UPSTREAMS.md 全部保留未动。

| Commit | 阶段 | 内容 | 验证 |
| --- | --- | --- | --- |
| `4d48839` | P0-1 | 代码级基线报告：环境、109 测试实跑、离线评测 8/8（录制结果口径声明）、缺口清单 G1-G7；`.temp/` 入 gitignore | pytest 109 passed；evals.regression.run 8/8 |
| `a65e886` | P0-2 | 12 份星潮数码虚构政策（2 组新旧冲突对）；policy_registry 纯函数（frontmatter/生效窗口/版本裁决/引用格式）；retrieve 候选 12+裁决+全失效拒答；generate 确定性追加版本说明；ETL section 切分+元数据透传+--dir（原子替换保留） | 新增 21 测试；全量 130 passed；12 份文档解析实跑 |
| `b7bab3c` | P0-3 | after_sales_rules 5 规则引擎（纯函数只读）；/api/v1/after-sales/eligibility 端点（身份不可自报、外单 404）；BFF 预览前 fail-closed 闸门（503/409）；CommerceClient 只读 refund-lines；Java 业务逻辑零改动 | 新增 28 测试；全量 158 passed |
| `d7c25e0` | P0-4 | Agent outbox（交还同事务）+发布循环；独立 qa_worker（独立图/状态/提示词）；inbox 幂等消费+DLQ；qa_review 表+迁移 7e2a91c4d8b3；admin 质检只读 API+人工标记；Desk 质检面板；compose qa_worker | 新增 24 测试；全量 182 passed；alembic 单 head |
| `c60e03c` | P0-5 | sales_lead 表+迁移 9c4e77b21f05；leads 服务（匿名意向/澄清/显式同意门控/Fernet 加密/脱敏）；guide 外包捕获层（核心未动）；admin 线索只读 API；Desk 线索面板 | 新增 15 测试；全量 197 passed |
| `5d09a68` | P0-6 | 108 条评测集（24 holdout，种子 42）+build_dataset/run_eval（offline/live 双模式）；评测发现并修复 3 缺陷：null 商品投影守卫、版本平局正式版优先、public_sources 兼容版本化引用；上游 handoff 偶发测试根因（基线 worktree 2/15 复现）+测试侧确定性时钟修复（0/15） | offline 84/84；全量 200 passed；3 回归测试 |
| `d6ef151` | P0-7 | 总览 README、7 条设计决策、六幕演示脚本（待执行标注）、课程格式简历素材（实测数字）、12 题面试问答 | 文档与代码/测试口径核对 |
| （本提交） | P0-8 | runbook、changes、最终中文报告 | 见 final-report.md |

## 生产代码改动范围（红线核对）

- `apps/commerce-java`：**零改动**（只读消费其既有 API）。
- 上游 Agent 骨架：guide 核心、退款 interrupt/confirm、接管状态机、商城事件消费均保留；改动为外包层/新增模块/两处缺陷修复。
- 上游测试：仅 `test_human_handoff.py` 一处测试侧修复（确定性时钟，根因与基线复现记录在 eval-report.md），其余上游测试未动且全部通过。
- 新增迁移 2 个（7e2a91c4d8b3、9c4e77b21f05），链式挂接，alembic heads 单一。
- 密钥/真实 PII：无提交；测试数据全部虚构。

> AI生成
