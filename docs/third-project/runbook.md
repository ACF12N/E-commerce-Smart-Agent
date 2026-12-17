# Runbook（Windows / PowerShell / Docker）

> 环境：Windows + PowerShell 5.1、Python 3.12（`py -3.12`）、Docker Desktop（Linux containers）、Git。仓库目录 `E:\github-repos\E-commerce-Smart-Agent`，分支 `feat/third-project`，基线 `647f9f6`。

## 1. 一次性环境准备

```powershell
Set-Location E:\github-repos\E-commerce-Smart-Agent
py -3.12 -m venv .venv
# 清华源若 403，用阿里云源（本机实测清华 403、阿里可用）
.\.venv\Scripts\python.exe -m pip install -i https://mirrors.aliyun.com/pypi/simple/ `
  "fastapi>=0.128,<0.129" "uvicorn[standard]>=0.40,<0.41" "python-multipart>=0.0.21" `
  "sqlmodel>=0.0.31,<0.0.32" "asyncpg>=0.31,<0.32" "psycopg2-binary>=2.9.11,<2.10" `
  "pgvector>=0.4.2,<0.5" "pydantic-settings>=2.12,<3" "httpx>=0.28.1,<0.29" "redis>=7.1,<8" `
  "langchain>=1.2.3,<2" "langchain-openai>=1.1.7,<2" "langgraph>=1.0.5,<2" "pytest>=9.0.2,<10" `
  "alembic>=1.18,<2" "langchain-community>=0.4.1,<0.5" "pypdf>=6.6,<7" "tenacity>=9.1.2,<10" `
  "pyjwt>=2.10.1,<3" "langgraph-checkpoint-redis>=0.3.2,<0.4" "kombu>=5.6.2,<6" `
  "passlib[bcrypt]>=1.7.4,<2" "bcrypt==3.2.2" "email-validator>=2.3,<3" `
  "opentelemetry-api>=1.30,<2" "opentelemetry-sdk>=1.30,<2" `
  "opentelemetry-exporter-otlp-proto-http>=1.30,<2" "opentelemetry-instrumentation-fastapi>=0.51b0" `
  "cryptography>=46.0.5,<47" "pytest-asyncio>=1.3,<2" "ruff>=0.14.11,<0.15"
```

`.env`（**不入库**，`.gitignore` 已覆盖）：参照 `.env.example`，必填 POSTGRES_PASSWORD、RABBITMQ_DEFAULT_USER/PASS、MALL_MYSQL_*、MINIO_ACCESS_KEY/SECRET_KEY、COMMERCE_JWT_SECRET、BFF_SHARED_SECRET、FIELD_ENCRYPTION_KEY（32 字节 URL-safe Fernet key）、SECRET_KEY；LLM 实跑前再填 OPENAI_BASE_URL/OPENAI_API_KEY/LLM_MODEL 与 EMBEDDING_BASE_URL/EMBEDDING_API_KEY/EMBEDDING_MODEL（**1024 维**，与初始迁移一致，勿改维度）。密钥用随机生成，勿提交、勿写进文档。

## 2. 一条命令跑核心测试（无需 Docker/模型）

```powershell
$env:RATE_LIMIT_ENABLED='false'; .\.venv\Scripts\python.exe -m pytest -q test
```

预期：**200 passed**。测试用内存图 + mock，conftest 注入非敏感测试配置。

## 3. 一条命令跑评测

```powershell
# 重建数据集（幂等，固定种子）
.\.venv\Scripts\python.exe -m evals.third_project.build_dataset
# 离线评测（确定性层，84 条；退出码 0=全过）
.\.venv\Scripts\python.exe -m evals.third_project.run_eval --mode offline
# live 评测（需先配置真实 LLM Key；未配置时输出 NOT RUN、退出码 2）
.\.venv\Scripts\python.exe -m evals.third_project.run_eval --mode live --results evals\third_project\results_live.jsonl
# 上游录制结果评分（口径：录制样本，非实跑）
.\.venv\Scripts\python.exe -m evals.regression.run --dataset evals\datasets\agent_eval_sample.jsonl --results evals\regression\baseline_results.jsonl
```

## 4. Docker 端到端（待执行项）

```powershell
docker compose up -d --build
docker compose ps   # mall_web / commerce_java / agent_bff / agent_desk healthy；migrate Exited(0)；qa_worker Up
curl.exe http://localhost:8000/health   # healthy（PowerShell 用 curl.exe，避免 Invoke-WebRequest 别名）
# 政策导入（12 份，全部 [Done]）
docker compose run --rm --no-deps -v "${PWD}/data/policies:/app/data/policies:ro" app python -m scripts.etl_policy --dir data/policies
```

测试角色（README 教程账号，虚构）：顾客 test/123456（商城 :5173）；坐席 tutorial_agent（工作台 :3001）。按 demo-script.md 六幕走查。

## 5. 常见问题

| 症状 | 原因/处置 |
| --- | --- |
| pip 403（清华源） | 换阿里云源 `-i https://mirrors.aliyun.com/pypi/simple/` |
| `docker info` 报 pipe 不存在 | Docker Desktop 引擎未启动；启动后等待 1-2 分钟 |
| PowerShell 把 git/python 的 stderr 当错误（NativeCommandError） | 看实际输出与退出码语义；git clone 的进度信息走 stderr 属正常 |
| 政策导入报 embedding 404/维度错误 | EMBEDDING_* 未配置或维度≠1024；二选一：兼容 API 或本地 BGE-M3 适配器，选型记录进本文件 |
| 对话返回"暂时无法核实" | 无证据拒答是设计行为；检查政策是否已导入、问题是否在知识库范围 |
| 预览返回 503 eligibility_unavailable | 规则层闸门 fail-closed：检查 app 服务健康；**不要**绕过闸门 |
| 质检面板无记录 | 需先"交还智能客服"触发事件；检查 qa_worker 日志与 RABBITMQ_URL |
| 单测偶发失败（handoff） | 已修复（确定性时钟）；若复现先确认在 feat/third-project 分支 |
| 中文路径图像/文件读写失败 | 本项目无此依赖；如扩展脚本用字节方式读写（用户环境已知问题） |
| 端口冲突（5432/6379/3306/8000/3000/3001/5173） | 停掉本机占用服务或改 compose 映射；勿改容器内部端口 |

## 6. 卫生约束

- 不提交 `.env`、密钥、真实 PII；测试数据全部虚构。
- `.temp/` 为过程中间产物（已 gitignore），不入库。
- 远程只推自己的 fork/分支；上游署名/许可（third_party/NOTICE、UPSTREAMS.md、各 LICENSE）保持不动。
- 日志不得出现明文手机号/地址/密钥；新增日志沿用 trace_id + 元数据口径。

> AI生成
