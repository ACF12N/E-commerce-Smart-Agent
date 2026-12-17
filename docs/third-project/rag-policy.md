# RAG 政策库设计（P0-2）

> 店铺设定：**星潮数码**（虚构 3C 数码店铺）。所有政策均为本项目虚构，不引用任何真实公司政策。
> 状态：代码与单测已完成并实跑（130 passed）；真实 embedding 导入待 Docker/向量服务配置后执行（见文末"待实跑项"）。

## 1. 文档结构

`data/policies/` 共 12 份 Markdown，10 个政策主题 + 2 份历史版本留档：

| 文件 | policy_id | 版本 | 状态 | 主题 |
| --- | --- | --- | --- | --- |
| xc-return-no-reason-v2.md | XC-RNR | v2 | active（2026-11-01 起） | 7 天无理由（含赠品/配件缺失节） |
| xc-return-no-reason-v1.md | XC-RNR | v1 | expired（至 2026-10-31） | 旧口径留档 |
| xc-return-quality.md | XC-QUAL | v1 | active | 质量问题 7 退 15 换、凭证要求 |
| xc-return-shipping-fee.md | XC-FEE | v1 | active | 退货运费定责、报销上限 |
| xc-warranty.md | XC-WAR | v1 | active | 主机 1 年/配件 6 个月保修 |
| xc-price-protection.md | XC-PP | v1 | active | 7 天价保、除外情形 |
| xc-invoice.md | XC-INV | v1 | active | 电子发票、红冲换开 |
| xc-delayed-shipment.md | XC-DELAY | v1 | active | 48h 发货、5% 补偿上限 50 元 |
| xc-opened-used-v2.md | XC-OPENED | v2 | active（2026-11-01 起） | 拆封/激活除外（现行） |
| xc-opened-used-v1.md | XC-OPENED | v1 | expired（至 2026-10-31） | 旧口径"拆封仍可退"留档 |
| xc-promo-deposit.md | XC-DEP | v1 | active | 定金膨胀、双倍退还情形 |
| xc-crossborder-special.md | XC-CB | v1 | active | 跨境/定制/虚拟商品除外 |

业务关联：文档间以 policy_id 互相引用（如 XC-RNR → XC-OPENED/XC-FEE/XC-CB；XC-QUAL → XC-WAR/XC-FEE；XC-DEP → XC-RNR/XC-PP），形成可追溯的规则网络。

### 元数据（frontmatter）

每份文档头部为扁平 `key: value` 块，必填 `policy_id / version / effective_from / status`，可选 `effective_to`（含当日有效）、`shop`。解析器 `app/services/policy_registry.py::parse_policy_frontmatter` 只支持扁平子集（不引入 YAML 依赖），缺必填键/非法日期/非法状态直接抛 `PolicyMetadataError`——**ETL 在任何数据库删除动作之前失败**，坏文档不会破坏已发布知识库。

### 主动设计的冲突/过期场景

1. **同政策新旧版本**：XC-RNR v1（发货起算、赠品可保留）vs v2（签收次日起算、赠品须退回）。v1 已过期，检索不得引用。
2. **条款直接冲突**：XC-OPENED v1"拆封配件齐全仍可退" vs v2"拆封手机/平板/笔记本不支持无理由"。两版同时入库，系统按生效日期选 v2，并在回答中确定性声明"旧版已失效"。
3. **无依据问题**：知识库外问题（如"店铺明年上市计划"）走固定拒答文案，不调模型硬编。

## 2. 切分与导入

`scripts/etl_policy.py`（扩展自上游，保留原子替换安全行为）：

- 新增 `--dir`（默认 `data`，本项目用 `data/policies`）；仍只扫第一层 .md/.txt/.pdf。
- 有 frontmatter 的 Markdown：按标题（1-3 级）切 section，每个 section 内用原 RecursiveCharacterTextSplitter（500/50）切片；每片段携带 `section` 与政策元数据。**frontmatter 的 version 优先于 CLI `--version`**（后者只作用于无元数据的遗留文档）。
- 无 frontmatter / PDF / TXT：走原整文档路径，行为不变（向后兼容上游 shipping_policy.md 类导入）。
- 每片段 meta_data：`page / chunk_index / document_id / version / section / policy_id / effective_from / effective_to / status`。
- 幂等与安全（上游行为保留，test_policy_etl_safety 继续通过）：按 source 文件名整替旧片段；全部片段嵌入成功才原子提交；任一批失败则不 commit，旧版本继续可见；空替换拒绝。
- 维度保持 **1024**（`EMBEDDING_DIM=1024`，初始迁移的 pgvector 列与 HNSW 索引不改）。embedding 服务二选一（配置 OpenAI 兼容 1024 维接口，或本地 BGE-M3 适配器），**尚未配置，未混用维度**；选型在配置时记录到 runbook。

导入命令（Docker 环境恢复后执行）：

```powershell
docker compose run --rm --no-deps -v "${PWD}/data/policies:/app/data/policies:ro" app python -m scripts.etl_policy --dir data/policies
```

## 3. 检索与版本裁决（确定性，不靠 LLM）

`app/graph/nodes.py::retrieve` 链路：

1. 问题先 `redact_pii`，再向量化；候选量从 5 提升到 **12**（让裁决层能同时看到新旧版本），相似度阈值 0.5 不变。
2. `arbitrate_versions(candidates, now)`（policy_registry，纯函数）：
   - 无 `policy_id` 的遗留片段原样通过（向后兼容）；
   - 生效窗口外（未生效/已过期/status≠active）的片段**永不引用**；
   - 同 policy_id 只保留 `effective_from` 最新者（平局按 version 字符串，结果与检索顺序无关）；
   - 被取代/过期的兄弟版本生成说明："政策 X 存在冲突或历史版本（v1），已按生效日期采用现行版本 v2；旧版已失效，不再作为依据。"
   - 检索到的版本化片段全部失效且无其他证据 → `refused=True`。
3. 拒答分两档（均为确定性文案，不调模型）：
   - 全失效：`NO_ACTIVE_POLICY_VERSION_ANSWER`（提示转人工核实最新规则）；
   - 无任何证据：沿用上游 `NO_VERIFIED_EVIDENCE_ANSWER`。
4. 引用格式扩展：`[citation source=…; policy_id=…; version=…; section=…; effective_from=…; chunk_id=…; document_id=…]`；遗留文档保持旧格式。引用仍由检索侧确定性生成，`generate` 只保留/补全，不信任模型自报来源。
5. `generate` 末尾**确定性追加** `policy_version_notes`：即使模型漏写，回答也必然声明现行版本与旧版失效。

## 4. 测试（test/test_policy_versioning.py，21 项，全部实跑通过）

- frontmatter：合法解析/空 effective_to/无块走遗留路径/缺键/非法状态/非法日期抛错；
- section 切分：标题归属、前导"全文"、空节丢弃；
- 生效窗口：未生效/已过期/含端点/legacy 无元数据；
- 裁决：旧版不被选且说明含"旧版已失效"；冲突按生效日期（与检索顺序无关）；全失效拒答；legacy 与不同政策按分数序通过；
- 引用格式：versioned 扩展字段 / legacy 旧格式逐字断言；
- retrieve 集成（mock embedding + mock session）：引用新版丢弃旧版、**引用片段与检索结果逐字一致**、全失效确定性拒答、无证据拒答路径不变、阈值过滤；
- generate：版本说明确定性追加、Sources 补全；
- ETL 单元：section+元数据透传、遗留路径、坏 frontmatter 在 DB 操作前抛错。

全量回归：**130 passed, 0 failed**（基线 109 + 新增 21），命令见 runbook。

## 5. 已知限制

- 版本裁决在**检索后**做：若某政策旧版相似度远高于新版且候选 12 条内没有新版，新版可能漏检。缓解：候选量 12 + 政策文档总量小（12 份）；后续可在 SQL 层按 policy_id 预过滤（P1 候选，未做不写）。
- `effective_to` 为闭区间日期粒度，不支持同日多次切换；冲突平局按 version 字符串排序是约定而非语义化版本比较。
- 裁决用服务器当前时间；评测中用固定 `now` 注入保证可复现。
- 真实向量导入与"问政策看引用"的端到端验证依赖 embedding 服务与 Docker，属待实跑项；当前所有结论来自单测与文档解析实跑，未虚构检索实测数字。

## 6. 待实跑项（环境就绪后）

1. 配置 1024 维 embedding（选型记录进 runbook）→ 执行第 2 节导入命令，核对 12 份文件全部 `[Done]`；
2. 客服窗口实问："手机拆封了还能七天无理由退吗？"→ 回答引用 XC-OPENED v2 且声明 v1 失效；
3. 实问知识库外问题 → 拒答/转人工；
4. 结果补录 eval-report 与本文档。

> AI生成
