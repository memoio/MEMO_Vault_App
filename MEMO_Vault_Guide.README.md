# EverOS / Memo Agent Vault 项目交接与开发运维指南

> **交接盘点基准**：2026-12-09，基于仓库 `main` 分支 `347aeaf`（超前上游 `origin/main` 21 个提交，累计变更 400 个文件）；当前工作区另含 5 个 Agent Chat 图片多模态附件的未提交改动。
>
> **仓库与命名说明**：项目代码仓库为 https://github.com/memoio/MEMO_Vault_App（下文默认本地克隆目录为 `~/MEMO_Vault_App`）。前端对外名称已统一升级为 **Memo Agent Vault**（已移除旧版 “MVP” 与 “Memory Vault” 字样）；底层基于 EverOS v1.4.1，因此 Python 包名仍为 `everos`（`src/everos/`），路由与环境变量前缀仍沿用 `memo_vault` / `MEMO_VAULT_*`。

---

## 1. 项目是什么与整体架构

本项目以开源本地优先记忆引擎 **EverOS v1.4.1**（Markdown 事实源 + SQLite 状态库 + LanceDB 向量/BM25 索引）为底座，在其之上构建了完整的 **Memo Agent Vault** 全栈应用：支持多平台对话/轨迹导入与人工审核、项目级正式记忆与 Knowledge 管理、多格式导出、多租户隔离、授权与本地/远程 MCP 网关、BSC 主网（Chain ID 56）双合约与 x402 按次计费、Chrome 浏览器插件（MEMO Plugins）对接，以及内置 Personalized RAG 的本地 `Qwen3.5-0.8B` Agent Chat。

标准运行拓扑如下（**外部网关 `8766` 与远程 MCP `8767` 为标准常驻组件，日常启停与部署均需一并启动**）：

```text
浏览器 / Memo Agent Vault 前端（本地 5173 / 服务器 Nginx 3000）
  │  Cookie 会话 + CSRF + X-Vault-User（支持邮箱与 .ai Agent ID 登录）
  ▼
Vault 管理 API（8765，单 worker） ◄── Chrome 插件 MEMO Plugins（Bearer mvp_...）
  ├── 多租户隔离数据目录（legacy + users/<32-hex>/vault.sqlite3）
  ├── 平台导入 / UMIF 1.0 / 候选审核 / 记忆库 / 导出中心 / 授权 / 计费
  ├── 本地 Agent Chat（Qwen3.5-0.8B 子进程 + Personalized RAG + 3 框架文本桥接）
  ├── Node 合约签名验单桥（contracts/bridge.mjs -> BSC Chain 56 RPC）
  │
  ▼                                   ▲ 共用 MEMO_VAULT_DATA_DIR 与 .env 合约配置
EverOS 核心 API（8000） ◄────── 外部网关（8766，Bearer mv_... + x402 / BSC 合约计费）
  ├── Markdown / SQLite / LanceDB     ▲
  ├── 内嵌本地重排（bge-reranker-base）│ HTTP 转发（MEMO_VAULT_MCP_GATEWAY_URL）
  ▼                                   │
Ollama 模型服务（11434）        远程 MCP 服务（8767 /mcp，Streamable HTTP）
（qwen2.5:3b / qwen3-embedding）       └─ 或本地 stdio MCP（everos vault-mcp）
```

**四个核心运行约束（接手必看）**：
1. **单 worker 约束**：Vault 管理 API（`8765`）与远程 MCP（`8767`）必须使用 `--workers 1`。候选抽取、Knowledge 投递和 ZIP 导出使用进程内 `asyncio.Semaphore` 排队，多 worker 会导致队列冲突与 SQLite 锁竞争。
2. **共享目录与环境变量**：`8765`（管理 API）与 `8766`（外部网关）必须使用相同的 `MEMO_VAULT_DATA_DIR`、`MEMO_VAULT_EVEROS_URL` 以及支付/合约环境变量（根目录 `.env` 或服务器 `/etc/memo-vault/runtime.env`）。
3. **固定启动顺序**：必须按 `Ollama (11434) -> EverOS (8000) -> Vault API (8765) -> 外部网关 (8766) -> 远程 MCP (8767) -> 前端 UI (5173/Nginx)` 顺序启动；停止时按逆序执行。
4. **回环监听原则**：内部服务全部仅监听 `127.0.0.1`，外网访问统一经由服务器 HTTPS 反向代理（Nginx）暴露 `/`、`/api/` 与 `= /mcp`。

---

## 2. 仓库目录与核心代码导航

### 2.1 根目录结构

| 目录或文件 | 用途说明 |
|---|---|
| `src/everos/` | Python 后端源码（EverOS 核心 + MEMO Vault + MCP + UMIF + Agent 训练脚手架）。 |
| `apps/memo-vault-ui/` | Memo Agent Vault 前端（React 19.3 + TypeScript 5.9 + Vite 8.1，8 大页面，默认英文支持中英切换）。 |
| `contracts/` | BSC 主网双合约源码（`SignedFee.sol` / `MemoVaultPayment.sol` / `MemoVaultRegistration.sol`）、Hardhat 测试与后端 Node 验单桥 `bridge.mjs` / `verify-receipt.mjs`。 |
| `scripts/` | 本地一键启停脚本 `start-memo-vault-local.sh`、Qwen3.5 QLoRA 训练/评测脚本、代码规范检查脚本。 |
| `docs/` | 架构、部署运维、BSC56 合约更新、支付链路、远程 MCP、MEMO Plugins 规格与测试诊断报告。 |
| `tests/` | 自动化测试（379 个 pytest 文件：340 单元 / 29 集成 / 10 E2E，含 Hardhat 合约流与 Playwright + MCP SDK 测试）。 |
| `reports/` | 2026-11-13 OpenHands / SWE-Agent 训练分析与 6 题对比评测报告。 |
| `configs/`、`examples/` | 评测配置、本地 Ollama 配置样例（`examples/local-ollama/everos.toml`、8K Modelfile）。 |
| `artifacts/` | 打包交付物目录（如 Agent Chat LoRA 适配器归档，不直接作为运行时代码）。 |
| `.everos-ollama/`、`.memo-vault/` | 本机运行时数据与日志目录（非源码，切换目录即切换本地数据）。 |

### 2.2 后端代码分层与关键入口速查

后端遵循 `entrypoints -> service -> memory -> infra` 单向分层（由 `import-linter` 强校验）。排障或新增功能时优先查看下表：

| 业务域 | 关键代码文件（相对仓库根目录） |
|---|---|
| **管理 API 与外部网关入口** | `src/everos/entrypoints/memo_vault/app.py`（`8765`）、`external_app.py`（`8766`）、`config.py`、`storage.py` |
| **认证、Agent ID 与多租户隔离** | `src/everos/entrypoints/memo_vault/auth.py`、`tenancy.py`（`TenantManager` 按用户物理分库/分目录） |
| **多平台导入与 UMIF** | `src/everos/entrypoints/memo_vault/imports.py`、`chatgpt_export.py`、`claude_export.py`、`claude_manifest.py`、`deepseek_harness.py`、`deepseek_web.py`、`import_jobs.py`、`umif_projection.py`、`src/everos/umif/` |
| **候选抽取与审核** | 核心侧：`src/everos/entrypoints/api/routes/memo_vault_candidates.py`、`src/everos/service/memo_vault_candidates.py`、`memo_vault_candidate_prompts.py`<br>Vault 侧：`src/everos/entrypoints/memo_vault/routes/candidates.py`、`evidence.py` |
| **正式记忆库与生命周期** | `src/everos/entrypoints/memo_vault/library.py`、`adapter.py`、`routes/memories.py`、`src/everos/service/memo_vault_lifecycle.py` |
| **Memory Pack / Knowledge / ADP 导出** | `src/everos/entrypoints/memo_vault/memory_pack.py`、`adp_export.py`、`adp_converter.py`、`atif_converter.py`、`routes/exports.py`、`routes/knowledge_exports.py`、`src/everos/service/knowledge_export.py` |
| **Chrome 插件（MEMO Plugins）对接** | `src/everos/entrypoints/memo_vault/routes/plugin_ingest.py`（Data Vault + Agent Vault 入库）、`routes/data_vault_export.py`（Web Data HTML5/ZIP 导出） |
| **授权管理与外部网关路由** | `src/everos/entrypoints/memo_vault/routes/grants.py`、`routes/external_gateway.py`、`gateway_runtime.py`、`src/everos/service/memo_vault_grants.py`、`memo_vault_gateway.py`、`src/everos/infra/memo_vault_gateway.py` |
| **本地与远程 MCP 服务** | `src/everos/entrypoints/memo_vault_mcp/server.py`（stdio + 共享客户端）、`http_server.py`（`8767/mcp` Streamable HTTP）、`src/everos/entrypoints/cli/commands/vault.py` |
| **Web3 计费、x402 与 BSC 合约** | `src/everos/entrypoints/memo_vault/routes/billing.py`、`contract_payment.py`、`binance_web3_client.py`、`qr_svg.py`、`contracts/bridge.mjs`、`contracts/verify-receipt.mjs`、`contracts/src/*.sol` |
| **Agent Chat 与 Personalized RAG** | `src/everos/entrypoints/memo_vault/routes/agent_chat.py`、`agent_chat_service.py`、`agent_chat_context.py`（子树 RAG）、`agent_chat_attachments.py`、`agent_chat_runtime.py`、`agent_inference_worker.py`、`{openhands,swe,agentlab}_{runtime,worker}.py` |
| **Qwen3.5 训练与评测脚本** | `src/everos/agent_training/`（含 `README.md`）、`scripts/train_{openhands,swe,agentlab}_qlora_*.sh` |

### 2.3 前端页面与组件速查（`apps/memo-vault-ui/src/`）

- **启动与全局外壳**：`main.tsx` -> `i18n.tsx`（默认英文 `en`，支持 `?lang=en|zh` 与界面切换）-> `OwnerSessionGate.tsx`（波浪背景登录/注册门禁：邮箱登录、邮箱注册、`.ai` Agent ID 查验/快速注册）-> `App.tsx`（8 大顶层页面导航）。
- **核心业务页面**：
  1. **导入（`imports`）**：`App.tsx`、`ClaudeImport.tsx`、`ChatGPTReview.tsx`、`TrackInventory.tsx`
  2. **候选审核（`review`）**：`App.tsx`（支持 `?batch_id=&record_id=` 深链跳转、手工新增、来源高亮）
  3. **记忆库（`library`）**：`App.tsx`、`projectTree.ts`
  4. **导出中心（`pack`）**：Memory Pack（`App.tsx`）、Knowledge（`KnowledgeExport.tsx`）、Web Data 离线阅读器与 ZIP（`WebDataExport.tsx`、`webReaderTemplate.ts`）
  5. **授权与 MCP（`authorization`）**：`AuthorizationMcpPage.tsx`、`RemoteMcpGuide.tsx`、`authorizationText.ts`、`gatewayApi.ts`
  6. **ADP / ATIF 导出 Beta（`adp`）**：`AdpExport.tsx`
  7. **Chat Agent（`agent-chat`）**：`AgentChatPage.tsx`、`ChatSelect.tsx`、`agentChat.css`
  8. **用量与计费（`billing`）**：`BillingPage.tsx`、`billingApi.ts`
- **认证与请求封装**：`ownerSession.ts`（`ownerFetch` 自动携带 Cookie、`X-Vault-CSRF` 与 `X-Vault-User`，401 时触发重新登录）与 `api.ts`。

---

## 3. 当前开发进展与功能边界（截至 2026-12-09）

| 模块 | 当前状态 | 已实现能力 | 已知边界 / 未完成项 |
|---|---|---|---|
| **多源导入与 UMIF** | 已实现 | 通用文件、DeepSeek（Web ZIP / Harness v4）、ChatGPT ZIP、Claude 多 ZIP / Manifest、Chrome 插件入库；全部经 UMIF 1.0 强校验归档。 | Claude 远端下载常受地区限制（`CLAUDE_REGION_UNAVAILABLE`），依赖用户上传本地 ZIP；`Cursor / Agent` 与 `Auto-Capture` 前端仍为禁用占位卡片；工具轨迹暂不自动抽取为 Agent Case / Skill。 |
| **候选抽取与审核** | 已实现 | 后台单槽异步抽取，已切换**英文原生抽取提示词**（`memo_vault_candidates.py`）；支持 MemCell 证据定位、编辑、批量确认/拒绝、手工录入；确认后幂等写入 EverOS Markdown。 | 服务重启会中断运行中的抽取任务并标记 `EXTRACTION_INTERRUPTED`，需手动重试；`memo_vault_candidate_prompts.py` 仍残留未使用的旧中文常量。 |
| **记忆库与导出中心** | 已实现 | 正式记忆检索/修正/撤回/删除；Memory Pack（MD / `vault-memory/1` JSON、`allow/ask/deny` 与防漂移校验）；Knowledge 原件与异步 ZIP；Web Data 离线 HTML5 预览与批量 ZIP；ADP / ATIF-v1.7 Beta 脱敏导出。 | ADP / ATIF 使用本地子集 Schema，不支持按主题拆会话，脱敏规则不覆盖通用 PII（姓名/手机号/邮箱/IP 等）。 |
| **账号认证与多租户隔离** | 已实现 | 邮箱+密码（`scrypt`）与 `.ai` Agent ID 登录，24h `HttpOnly` Cookie + CSRF；首账户沿用 `legacy` 空间，其余账户自动隔离在 `users/<32-hex>/`（独立 SQLite、证据、EverOS 命名空间与聊天运行时）；Chrome 插件令牌 `mvp_...`。 | 设计文档中的 **SIWE 钱包签名登录**未实现；前端暂无插件 Token 管理面板；登录页“保持登录”勾选框暂未传给后端（固定 24h）。 |
| **授权、外部网关与 MCP** | 已实现 | 动态范围（`live_scope`）与固定快照包（`approved_pack`）授权、凭据 AES-GCM 托管/轮换/撤销/审计、独立外部网关（`8766`）、本地 stdio MCP 与远程 Streamable HTTP MCP（`8767/mcp`，静态 `Bearer mv_...`）。 | 外部网关搜索为关键词子串匹配（非语义检索）；远程 MCP 不支持 OAuth 及浏览器直连 CORS；前端 `AuthorizationMcpPage.tsx` 远程 MCP 地址目前硬编码为 GPU 测试域名。 |
| **Web3 计费与 BSC 主网双合约** | 已上线接线 | BSC 主网（Chain ID 56）已部署并通过 Sourcify 验证：`MemoVaultRegistration`（`0x79E906d171879518Dfb7dF8f2bc3Bb73844e0BCe`，`0.0001 USDT`）与 `MemoVaultPayment`（`0x8Bda7551a340AC5c8922CE82d904F71CeD5E20Ba`，`0.001 USDT/次`），共用收款地址 `0x4E68a5FBa65Ca722682e173cDD800842f06f1F72`。支持合约模式、Sandbox、BSC ERC-20 直转与 Binance B402 V2 四种结算路径，含防重复扣款与重试状态机。 | `MEMO_VAULT_ENABLE_B402=0` 默认关闭（待币安商户白名单）；真实 Binance Agentic Wallet 主网付款全链路待现场验收；设计中的 `MemoVaultAgentHub.sol` 与 Pack 市场 API 未开发；前端 `BillingPage.tsx` 免费调用剩余次数当前硬编码为 `10`。 |
| **Agent Chat 与 Personalized RAG** | 已实现（扩展中） | 单常驻推理子进程加载 `Qwen3.5-0.8B`（CUDA 4-bit NF4 / CPU 回退）并热切换 3 个 LoRA 适配器；默认开启**项目子树级 Personalized RAG**（并行混合检索记忆 + Knowledge，经 SQLite 二次校验）；支持 TXT/MD/HTML/DOCX/PDF 附件；**当前工作区正在补全图片多模态附件**（未提交）。 | OpenHands / SWE-Agent / AgentLab 仅做**纯文本聊天桥接**（无 shell/文件/浏览器工具执行），且暂不支持图片输入；前端尚未接出后端已有的停止生成（`/cancel`）按钮与图片上传控件；与 Vault 共享进程（无 SSE 流式，采用轮询）。 |
| **Qwen3.5 三框架训练** | 实验完成 | 3 套数据清洗、审计与 LLaMA-Factory QLoRA 训练脚本完备，已在外部 GPU-5090 完成 1-epoch 全量训练（OpenHands 22.5k / SWE 25k / AgentLab 7.5k）并同步权重到本地。 | 数据仍标记 `training_ready=false`；缺少闭环基准评测；6 题静态诊断（`reports/agent-eval-20261113/测试设计.zh-CN.md`）显示 0.8B 适配器在 Web（0/2）与 CodeAct 格式遵循上尚未稳定优于基座；对话自动反哺长期记忆与个人 LoRA 尚未启动。 |

---

## 4. 服务端口与 API 入口一览

| 服务 | 默认监听地址 | 路由/接口概览 |
|---|---|---|
| **Ollama** | `127.0.0.1:11434` | `/api/tags`、`/api/ps`、`/v1/*`（本地聊天与 Embedding 推理） |
| **EverOS 核心 API** | `127.0.0.1:8000` | 22 个核心操作（`/api/v2` 与 `/api/v1` 双挂载）：记忆 4、Vault 候选 3、Knowledge 11、OME 1、级联控制 1、`/health`、`/metrics` |
| **Vault 管理 API** | `127.0.0.1:8765` | 挂载于 `/api/v1/*`，共 120+ 操作：Auth（12）、System/Projects（3）、Imports（7）、Claude Import Jobs（9）、Import Content/Knowledge Delivery（15）、Candidates（6）、Memories（6）、Memory Pack & ADP（6）、Knowledge Export（7）、Data Vault Export（5）、Grants & Gateway Control（13）、Billing & x402（9）、Plugin Ingest（7）、Agent Chat + Plugin Agent Chat（18） |
| **外部网关** | `127.0.0.1:8766` | `GET /health` + `/api/v1/external/{capabilities, memories/search, memories/get, evidence/get, context/build, packs/{pack_id}, packs/{pack_id}/deliver}`（仅接受 `Bearer mv_...`） |
| **远程 MCP 服务** | `127.0.0.1:8767` | `/mcp`（Streamable HTTP `GET/POST/DELETE`，静态 `Bearer mv_...`，按授权动态暴露最多 6 个工具） |
| **前端 UI** | `127.0.0.1:5173`（本地） / `127.0.0.1:3000`（Nginx） | Vite 开发模式将 `/api/*` 代理至 `127.0.0.1:8765`；生产环境由 Nginx 托管静态构建产物并反代 `/api/` -> `8765`、`= /mcp` -> `8767` |

---

## 5. 启动、停止与重启操作指南（命令行速查）

无论本地开发还是服务器运维，均将 **EverOS（8000）+ Vault API（8765）+ 外部网关（8766）+ 远程 MCP（8767）+ 前端** 作为完整一套服务统一管理。

### 5.1 本地开发机：一键启停 / 重启（推荐）

仓库根目录提供了统一管理脚本 `scripts/start-memo-vault-local.sh`，会**自动加载仓库根目录的 `.env`**（含 BSC 主网合约配置与 `MEMO_VAULT_ORDER_SIGNER_KEY`），并按顺序拉起全部 5 个进程（`everos` `8000` -> `vault-api` `8765` -> `vault-gateway` `8766` -> `vault-mcp` `8767` -> `vault-ui` `5173`），日志统一输出到 `.memo-vault/logs/`。下文默认项目目录为 `~/MEMO_Vault_App`，如克隆在其他路径请自行替换。

启动前先确认 Ollama 已运行（见 5.2 节终端 1）：

```bash
cd ~/MEMO_Vault_App

# 启动全部 5 个服务（含网关 8766 与远程 MCP 8767）
./scripts/start-memo-vault-local.sh start

# 修改代码或 .env 后一键重启全部服务
./scripts/start-memo-vault-local.sh restart

# 查看全部进程存活状态
./scripts/start-memo-vault-local.sh status

# 停止全部 5 个服务
./scripts/start-memo-vault-local.sh stop
```

> **重要排查提示**：当前 `scripts/start-memo-vault-local.sh` 第 119 行和第 157 行探测 Vault API 时访问的是 `http://127.0.0.1:8765/health`，而 `app.py` 实际对外暴露的免鉴权存活接口为 `http://127.0.0.1:8765/api/v1/auth/session`。若执行 `start` 时在 `Vault API` 等待处超时，先用下方 5.3 节验收命令确认 `8765` 是否实际已启动并查看 `.memo-vault/logs/vault-api.log`（建议后续将脚本中两处 `8765/health` 改为 `8765/api/v1/auth/session`）。

### 5.2 本地开发机：分终端手动启动（方便看实时日志与单服务调试）

如果希望在前台直接看每个服务的实时日志，或者只需要重启其中某个进程，按下面 **6 个终端**顺序启动（每条命令可直接复制执行）：

**终端 1：启动 Ollama（若系统服务已运行则跳过 `ollama serve`）**

```bash
# 先检查系统级 Ollama 是否已在运行
systemctl status ollama 2>/dev/null || curl -fsS http://127.0.0.1:11434/api/tags

# 若未运行，在当前终端手动启动：
export OLLAMA_MAX_LOADED_MODELS=1
export OLLAMA_NUM_PARALLEL=1
export OLLAMA_CONTEXT_LENGTH=8192
ollama serve
```

**终端 2：启动 EverOS 核心 API（8000）**

```bash
cd ~/MEMO_Vault_App
.venv/bin/everos server start --root .everos-ollama --host 127.0.0.1 --port 8000
```

**终端 3：启动 Vault 管理 API（8765，单 worker）**

```bash
cd ~/MEMO_Vault_App
set -a; [ -f .env ] && source .env; set +a
export MEMO_VAULT_DATA_DIR="$PWD/.memo-vault"
export MEMO_VAULT_EVEROS_URL="http://127.0.0.1:8000"
.venv/bin/uvicorn everos.entrypoints.memo_vault.app:app --host 127.0.0.1 --port 8765 --workers 1
```

**终端 4：启动外部网关（8766，与管理 API 共用同一数据目录和 `.env`）**

```bash
cd ~/MEMO_Vault_App
set -a; [ -f .env ] && source .env; set +a
export MEMO_VAULT_DATA_DIR="$PWD/.memo-vault"
export MEMO_VAULT_EVEROS_URL="http://127.0.0.1:8000"
.venv/bin/everos vault-gateway --host 127.0.0.1 --port 8766
```

**终端 5：启动远程 MCP 服务（8767，依赖 8766 网关）**

```bash
cd ~/MEMO_Vault_App
set -a; [ -f .env ] && source .env; set +a
export MEMO_VAULT_MCP_GATEWAY_URL="http://127.0.0.1:8766"
.venv/bin/uvicorn everos.entrypoints.memo_vault_mcp.http_server:app --host 127.0.0.1 --port 8767 --workers 1 --no-access-log
```

**终端 6：启动前端开发服务（5173）**

```bash
cd ~/MEMO_Vault_App/apps/memo-vault-ui
npm run dev
```

#### 本地精准重启对照表（改了什么就重启什么）

| 修改范围 | 需要重启的服务 |
|---|---|
| 修改 `src/everos/entrypoints/memo_vault/` 后端代码 | 重启 **Vault API (`8765`)** + **外部网关 (`8766`)**（涉及网关/计费/多租户时必须同启） |
| 修改 `src/everos/entrypoints/memo_vault_mcp/` 代码 | 重启 **远程 MCP (`8767`)** |
| 修改 `src/everos/{service,memory,infra,component,entrypoints/api}/` 或 `.everos-ollama/everos.toml` | 重启 **EverOS (`8000`)** -> 再重启 **Vault API (`8765`)** 与 **外部网关 (`8766`)** |
| 修改根目录 `.env`（支付模式、合约地址、私钥、超时、CORS 来源等） | 同时重启 **Vault API (`8765`)** + **外部网关 (`8766`)** + **远程 MCP (`8767`)** |
| 修改 `apps/memo-vault-ui/` 前端代码 | 本地 `npm run dev` 自动热更新；服务器环境需重新 `npm run build` |
| 修改 `contracts/` 合约或 `bridge.mjs` | 在 `contracts/` 重新 `npm ci` 后重启 `8765` 与 `8766` |

### 5.3 全链路健康验收命令（本地与服务器通用）

启动或重启完成后，执行以下一组命令确认所有端口全部就绪：

```bash
# 1. Ollama 模型列表（预期 200，包含 qwen2.5:3b 与 qwen3-embedding:0.6b）
curl --noproxy '*' -fsS --max-time 5 http://127.0.0.1:11434/api/tags | head -c 200 && echo ""

# 2. EverOS 核心 API（预期 200）
curl --noproxy '*' -fsS --max-time 5 http://127.0.0.1:8000/health && echo ""

# 3. Vault 管理 API 会话检查（预期 200）
curl --noproxy '*' -fsS --max-time 5 http://127.0.0.1:8765/api/v1/auth/session && echo ""

# 4. 外部网关健康检查（预期 {"status":"ok"}）
curl --noproxy '*' -fsS --max-time 5 http://127.0.0.1:8766/health && echo ""

# 5. 远程 MCP 存活检查（预期返回 HTTP 401，说明鉴权拦截正常生效）
curl --noproxy '*' -sS -o /dev/null -w 'MCP HTTP %{http_code}\n' http://127.0.0.1:8767/mcp

# 6. 前端页面检查（本地 5173，服务器静态 Nginx 为 3000）
curl --noproxy '*' -sS -o /dev/null -w 'UI HTTP %{http_code}\n' http://127.0.0.1:5173
```

### 5.4 GPU / 测试服务器（systemd 托管）：拉代码、构建与标准重启

GPU 测试服务器（参考账号 `memo-vault`、代码目录 `/srv/memo-vault/app`、环境文件 `/etc/memo-vault/runtime.env`）由 `systemd` 托管 4 个业务服务：`memo-everos`、`memo-vault`、`memo-gateway`、`memo-mcp`。**不要在已启用 systemd 的服务器上再运行 `start-memo-vault-local.sh`，也不要擅自重启共享的宿主机 Ollama。**

**1）常规更新代码并构建依赖（切到服务运行用户执行）：**

```bash
sudo -iu memo-vault
cd /srv/memo-vault/app

git pull --ff-only origin main
git rev-parse --short HEAD

# 同步 Python 依赖（包含本地重排与 MCP）
uv sync --locked --python 3.12 --extra local-rerank --extra mcp

# 安装/同步合约 Node 验单桥依赖（ethers，首次更新必做）
cd /srv/memo-vault/app/contracts
npm ci

# 重新构建前端静态产物
cd /srv/memo-vault/app/apps/memo-vault-ui
npm ci
npm run build
exit
```

> 若在旧版 CPU 测试服（静态文件部署在 `/var/www/memo-vault/`），构建后还需同步 `dist/` 到 `/var/www/memo-vault/`；GPU 测试服 Nginx 直接指向 `/srv/memo-vault/app/apps/memo-vault-ui/dist`。

**2）按依赖顺序重启全部后端服务（管理员执行）：**

```bash
# 如修改了 systemd unit 文件，先执行：
# sudo systemctl daemon-reload

# 第 1 步：重启 EverOS 核心并等待健康检查通过
sudo systemctl restart memo-everos
curl --noproxy '*' --retry 15 --retry-connrefused --retry-delay 2 --max-time 5 --fail http://127.0.0.1:8000/health

# 第 2 步：依次重启 Vault 管理 API、外部网关与远程 MCP
sudo systemctl restart memo-vault
sudo systemctl restart memo-gateway
sudo systemctl restart memo-mcp

# 第 3 步：如修改了 Nginx 配置，检查并重载
# sudo nginx -t && sudo systemctl reload nginx

# 第 4 步：检查全部服务状态
systemctl status memo-everos memo-vault memo-gateway memo-mcp --no-pager
```

**3）完整停止与按序冷启动（维护窗口停机时使用）：**

```bash
# 逆序停止全部服务
sudo systemctl stop memo-mcp memo-gateway memo-vault memo-everos

# 正序启动全部服务
sudo systemctl start memo-everos
curl --noproxy '*' --retry 15 --retry-connrefused --retry-delay 2 --max-time 5 --fail http://127.0.0.1:8000/health
sudo systemctl start memo-vault
sudo systemctl start memo-gateway
sudo systemctl start memo-mcp
```

**4）服务器实时日志排查命令：**

```bash
journalctl -u memo-everos -n 100 --no-pager
journalctl -u memo-vault -n 100 --no-pager
journalctl -u memo-gateway -n 100 --no-pager
journalctl -u memo-mcp -n 100 --no-pager
```

---

## 6. 首次环境搭建与关键配置（新机器从零上手）

### 6.1 依赖工具版本要求

| 工具 | 最低要求 | 用途 |
|---|---|---|
| Python + `uv` | Python `3.12+` | 管理 `.venv` 与 `pyproject.toml` / `uv.lock` 依赖 |
| Node.js + `npm` | Node `22.12+` 或 `24 LTS` | 构建前端（`apps/memo-vault-ui`）与运行合约验单桥（`contracts/bridge.mjs`） |
| Ollama | 稳定版 | 运行 `qwen2.5:3b` 与 `qwen3-embedding:0.6b` |
| `poppler-utils`（`pdftotext`） | 可选但建议安装 | Agent Chat 解析用户上传的 PDF 附件 |

### 6.2 克隆仓库与首次安装

新开发机直接从项目主仓库拉取代码（默认目录名为 `MEMO_Vault_App`），再依次安装 Python 后端、合约验单桥与前端依赖：

```bash
# 1. 拉取项目代码
cd ~
git clone https://github.com/memoio/MEMO_Vault_App.git
cd ~/MEMO_Vault_App

# 2. 创建 Python 3.12 虚拟环境并安装完整后端依赖（含本地重排与 MCP）
uv python install 3.12
uv sync --locked --python 3.12 --extra local-rerank --extra mcp

# 3. 安装合约桥 Node 依赖（ethers，未安装会导致合约报价/验单报错）
cd ~/MEMO_Vault_App/contracts && npm ci

# 4. 安装前端依赖
cd ~/MEMO_Vault_App/apps/memo-vault-ui && npm ci
```

### 6.3 首次初始化配置与模型拉取

```bash
# 1. 拉取本地 Ollama 模型
ollama pull qwen2.5:3b
ollama pull qwen3-embedding:0.6b

# 2. 仅首次创建 .everos-ollama 时初始化（已有目录切勿覆盖）
cd ~/MEMO_Vault_App
.venv/bin/everos init --root .everos-ollama
cp examples/local-ollama/everos.toml .everos-ollama/everos.toml

# 3. 准备根目录 .env（可选：如需启用 BSC 主网双合约计费，先复制模板再补充私钥）
cp contracts/vault-bsc56.env.example .env
chmod 600 .env
```

> 完成上述步骤后，直接回到第 5 节执行 `./scripts/start-memo-vault-local.sh start` 即可一键启动全部 5 个本地服务（含网关 `8766` 与远程 MCP `8767`）。

### 6.4 关键环境变量说明（`.env` / `/etc/memo-vault/runtime.env`）

生产与联调主要配置项汇总（完整 BSC 主网模板见 [contracts/vault-bsc56.env.example](contracts/vault-bsc56.env.example) 与 [BSC 主网双合约配置说明](docs/memo-vault-gpu-bsc56-contract-update.zh-CN.md)）：

- **基础运行**：`MEMO_VAULT_DATA_DIR`、`MEMO_VAULT_EVEROS_URL=http://127.0.0.1:8000`、`MEMO_VAULT_MCP_GATEWAY_URL=http://127.0.0.1:8766`、`MEMO_VAULT_UI_ORIGINS`、`MEMO_VAULT_MCP_ALLOWED_HOSTS`、`MEMO_VAULT_PUBLIC_DEMO=0`。
- **大任务超时（长文档 Knowledge / 批量抽取必配）**：
  - Vault 侧：`MEMO_VAULT_EXTRACTION_TIMEOUT_SECONDS=7200`、`MEMO_VAULT_KNOWLEDGE_TIMEOUT_SECONDS=7800`、`MEMO_VAULT_KNOWLEDGE_EXPORT_TIMEOUT_SECONDS=7200`。
  - EverOS 侧（`.everos-ollama/everos.toml`）：`[llm].timeout_seconds = 600.0`、`[knowledge.extraction].total_timeout_seconds = 7200.0`。
- **BSC 主网双合约计费（Chain ID 56）**：
  - `MEMO_VAULT_PAYMENT_MODE=contract`、`MEMO_VAULT_CONTRACT_CHAIN_ID=56`、`MEMO_VAULT_CONTRACT_RPC_URL=https://bsc-dataseed.bnbchain.org`、`MEMO_VAULT_PAYMENT_CONTRACT=0x8Bda7551a340AC5c8922CE82d904F71CeD5E20Ba`、`MEMO_VAULT_REGISTRATION_CONTRACT=0x79E906d171879518Dfb7dF8f2bc3Bb73844e0BCe`、`MEMO_VAULT_PAYEE_ADDRESS=0x4E68a5FBa65Ca722682e173cDD800842f06f1F72`、`MEMO_VAULT_CONTRACT_CONFIRMATIONS=3`、`MEMO_VAULT_REQUIRE_MCP_DELIVERY_PAYMENT=1`、`MEMO_VAULT_PAID_MCP_OPERATIONS=build_context,read_memory_pack`。
  - **机密项**：`MEMO_VAULT_ORDER_SIGNER_KEY`（对应签名人地址 `0x4Eb8e86126A63C095AdBc77c2E26b667777275bB`）**严禁提交到 Git 或打印到日志**，需通过私密渠道单独交接并写入权限为 `600` 的 `.env` / `/etc/memo-vault/runtime.env`。
- **本地 Agent Chat 推理（按需）**：默认读取 `.memo-vault/model-weights-20261113/` 与 `.memo-vault/agent-training/envs/qwen35-inference-py312/bin/python`，GPU 服务器通过 `MEMO_AGENT_*` 环境变量覆盖路径，详见 [Agent Chat GPU 部署指南](docs/memo-vault-agent-chat-gpu-deployment.zh-CN.md)。

### 6.5 本地样例导入数据与快速验证

测试样本位于 `docs/memo_input/`：
- **DeepSeek**：`docs/memo_input/deepseek/deepseek_web_smoke_test.zip`（网页导出）、`dsh-session-*.zip`（Harness v4）。
- **ChatGPT**：`docs/memo_input/ChatGPT/*.zip`。
- **Claude**：`docs/memo_input/Claude/` 同批次的 `memories-000.zip`、`conversations-000.zip`、`projects-000.zip`、`light_metadata-000.zip`（一次多选上传）。

导入与确认后，在前端 **Auth & MCP** 页面打开外部访问开关（新 Vault 网关初始处于暂停态，开关状态会持久化）并创建授权，即可通过 `8766` 或 `8767/mcp` 验证外部读取与计费。

---

## 7. 交接必读：文档索引、测试命令与待收口事项

### 7.1 `docs/` 核心必读索引（按优先级）

| 主题 | 优先阅读文档 | 备注 |
|---|---|---|
| **EverOS 核心架构** | [docs/architecture.md](docs/architecture.md)、[README.zh-CN.md](README.zh-CN.md) | 理解 Markdown / SQLite / LanceDB 三件套与 DDD 分层 |
| **数据格式与导入** | [UMIF 接入规范](docs/superpowers/specs/UMIF统一中间数据格式与EverOS接入规范.md)、[ChatGPT 导入](docs/chatgpt-import.md)、[Claude 导入](docs/claude-import.md)、[ADP 导出 Beta](docs/adp-export-beta.zh-CN.md) | 理解解析、投影与脱敏边界 |
| **认证、多租户与 MCP** | [用户数据隔离说明](docs/memo-vault-user-isolation.zh-CN.md)、[远程 MCP 部署说明](docs/memo-vault-remote-mcp.zh-CN.md)、[授权与网关说明](docs/memo-vault-authorization.md) | 注：`memo-vault-authorization.md` 仍保留旧版“仅展示一次 token”描述，实际已改为 AES-GCM 加密保管 |
| **Web3 支付与 BSC56 合约** | [支付架构与 API 全链路说明](docs/MEMO_Vault_支付架构实现与API全链路说明.zh-CN.md)、[GPU 服务器 BSC56 合约更新](docs/memo-vault-gpu-bsc56-contract-update.zh-CN.md)、[contracts/README.md](contracts/README.md)、[contracts/DEPLOYMENT.zh-CN.md](contracts/DEPLOYMENT.zh-CN.md) | 必读！涵盖主网地址、验单流程与本地 Hardhat 测试 |
| **MEMO Plugins 对接** | [MEMO Plugins 需求说明书](docs/MEMO%20Plugins%20需求说明书.md)、[开发执行计划](docs/MEMO%20Plugins%20开发执行计划.zh-CN.md) | Chrome 插件本身在独立仓库 `/root/memo-plugins` |
| **Agent Chat 与训练评测** | [个性化 RAG 设计](docs/superpowers/specs/2026-11-18-vault-agent-chat-personalized-rag-design.zh-CN.md)、[Agent Chat GPU 部署](docs/memo-vault-agent-chat-gpu-deployment.zh-CN.md)、[11-13 训练分析报告](reports/2026-11-13-openhands-sweagent-training-analysis.zh-CN.md)、[评测设计](reports/agent-eval-20261113/测试设计.zh-CN.md) | 注：`docs/vault-agent-chat.zh-CN.md` 滞后于代码（代码已默认开启子树 RAG 与文档附件） |
| **服务器运维手册** | [GPU 基础部署](docs/memo-vault-gpu-deployment.zh-CN.md)、[GPU 远程 MCP 交接](docs/memo-vault-gpu-remote-mcp-handoff.zh-CN.md)、[旧 CPU 服务器运维](docs/memo-vault-server-operations.zh-CN.md) | 按服务器类型选用 |

### 7.2 常用自动化测试命令

```bash
cd ~/MEMO_Vault_App

# 代码规范 + 分层架构检查
make lint

# 单元测试 / 集成测试 / 完整 CI
make test
make integration
make ci

# 关键业务定向回归
.venv/bin/pytest -q tests/integration/test_memo_contract_flow.py           # 本地 EVM 双合约注册 + MCP 支付闭环
.venv/bin/pytest -q tests/integration/test_memo_vault_user_isolation.py    # 多租户数据隔离
.venv/bin/pytest -q tests/unit/entrypoints/memo_vault/                     # Agent Chat RAG / 插件 / Web Data 导出
.venv/bin/pytest -q tests/unit/test_entrypoints/test_memo_vault_billing.py # 计费与 x402
.venv/bin/pytest -q tests/unit/test_entrypoints/test_memo_vault_mcp_http.py # 远程 Streamable HTTP MCP

# 合约单元测试（Hardhat 内存链 31337）
cd ~/MEMO_Vault_App/contracts && npm test

# 前端类型检查与生产构建验证
cd ~/MEMO_Vault_App/apps/memo-vault-ui && npm run build
```

### 7.3 交接时已知待收口事项（建议接手后优先处理）

1. **工作区未提交代码收口**：当前本地有 5 个未提交修改文件（`agent_chat_attachments.py`、`agent_chat_context.py`、`agent_inference_worker.py`、`routes/agent_chat.py`、`test_plugin_agent_chat.py`），正在补全 Agent Chat 图片多模态能力，验证后需提交并补齐前端上传 UI 与框架模式降级提示。
2. **修复脚本探针路径**：将 `scripts/start-memo-vault-local.sh` 中的 `http://127.0.0.1:8765/health` 改为 `http://127.0.0.1:8765/api/v1/auth/session`。
3. **前端硬编码与未接线控件清理**：
   - `BillingPage.tsx` 硬编码的剩余免费调用次数 `10` 改为后端返回；
   - `AuthorizationMcpPage.tsx` 硬编码的远程 MCP 测试域名改为读取配置或当前域名；
   - 按需补齐 `AgentChatPage.tsx` 的停止生成按钮（调用后端 `/cancel`）及插件 Token（`mvp_...`）的 UI 管理入口。
4. **GPU 服务器同步与主网实测**：确认 GPU 测试服拉齐到最新 `main`、完成 `contracts/ npm ci` 与 `/etc/memo-vault/runtime.env` 17 项 BSC56 配置及私钥注入，并走通一次真实的 Binance Agentic Wallet 链上注册 + MCP 付费交付闭环。
5. **仓库发布前基线核查**：历史校验记录曾提示需复核全仓 Ruff、`docs/openapi.json` 同步、以及早期提交 `25df783` 中误追踪的 Claude Manifest 文件清理。

---

## 8. 常用术语速查

- **UMIF（Unified Memory Interchange Format）**：多平台导入的统一中间包格式（`schema_version=1.0.0`），用于校验、归档与投影，不是正式记忆本身。
- **候选记忆 / MemCell**：从会话切分的记忆单元中抽取出的草稿；只有用户审核确认后才写入 EverOS 成为正式记忆（Markdown）。
- **正式记忆库 & 项目空间**：以项目树为边界管理已确认记忆；Memory Pack、Knowledge 与 Agent Chat RAG 均按项目子树隔离检索。
- **Data Vault vs Agent Vault**：面向 Chrome 插件（MEMO Plugins）的两条通道。前者保存完整离线网页 HTML5（不进入抽取与 Knowledge），后者将抓取的对话转为 UMIF 并可触发候选抽取。
- **多租户命名空间（Tenant Space）**：最早创建的账户使用 `legacy` 根目录空间，其余账户自动分配独立 32 位十六进制目录，数据库、证据、授权与聊天状态完全隔离。
- **外部授权、网关与 MCP**：所有者创建的 `live_scope` 或 `approved_pack` 凭据（`mv_...`）；外部客户端通过 `8766` HTTP 网关或 `8767/mcp` 远程 MCP 在权限与计费约束下读取数据。
- **Agent ID 与 BSC 双合约**：用户持有的 `.ai` 域名（SPACE ID 解析 + BSC Agent ID ERC-721 校验）；首次注册通过 `MemoVaultRegistration` 付费激活，受费 MCP 调用通过 `MemoVaultPayment` 按次核销。
