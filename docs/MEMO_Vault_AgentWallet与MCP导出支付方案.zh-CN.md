# MEMO Vault × Binance Agentic Wallet：Agent 端 MCP 导出自动支付技术方案

> **版本**：v3.2（2026-12-01，明确划分「外部现成能力 vs 我们 MEMO Vault 研发范围」）  
> **参考赛事与工具栈**：
> - [Binance Wallet × BNB Chain Agent ID 黑客松](https://www.binance.com/zh-CN/support/announcement/detail/95f5dbe0ea674a48a739b59e046648bf)
> - **外部现成组件（无需我们开发功能）**：Binance App、币安官方 `binance-agentic-wallet` Skill（`baw` CLI）、外部宿主 Agent（WorkBuddy / Codex / Claude Code / Cursor）
> - **我们负责开发的系统**：**MEMO Vault**（管理端 `8765`、外部网关 `8766`、MCP Server `/mcp`、前端接入说明文案）

---

## 一、研发边界总表：流程图中哪些不是我们做 vs 哪些是我们做？

产品流程图画的是**用户端到端全链路体验**，其中有一半节点属于**币安官方 App / 官方 Skill / 外部 Agent 宿主自带的现成能力**，**我们 MEMO Vault 完全不需要写任何钱包登录或扣款客户端代码**。具体归属对照如下：

| 产品流程图中的环节 | 负责方 / 代码归属 | **我们 MEMO Vault 需要写功能代码吗？** | 我们最多需要配合什么？ |
| :--- | :--- | :---: | :--- |
| **Binance · 钱包准备**<br>（打开币安 App → 创建 Agentic Wallet → 申领 `.ai` Agent ID → 设资金规则及限额） | **币安官方 App 现成功能**<br>（用户自己在手机上点） | **不需要** | 在网页「MCP 接入指南」里用静态文字提示用户先完成这几步准备。 |
| **Agent 钱包接入**<br>（安装 `Agentic Wallet Skill` → 发送连接登录提示词 → Binance App 扫码确认登录） | **币安官方开源 Skill (`baw`) 自带能力**<br>（用户在 Codex / WorkBuddy 里跑官方命令） | **不需要**<br>（我们不做任何扫码登录功能！） | 仅在网页「MCP 接入指南」里给用户展示现成的安装命令与示例提示词文案。 |
| **Agent 侧支付决策与签名**<br>（已授权支付权限？→ 请求用户同意 → Agentic Wallet 支付预检 → 签名并提交 x402） | **外部 Agent 大模型 + 币安官方 Skill 自动完成** | **不需要** | 在我们 MCP 工具的 `description` 提示语和 `402` 返回 JSON 里把金额、用途描述清楚，供外部 Agent 读取展示。 |
| **MEMO Vault · 数据管理**<br>（登录 Vault → 上传/整理记忆 → 创建访问授权 → 获取专属 MCP 配置） | **我们 MEMO Vault 前端 + Owner 后端** | **已完成**<br>（且已关闭创建授权时的前端支付弹窗） | 在 MCP 配置卡片旁补充几句「如何配合币安 Agentic Wallet 使用」的静态操作步骤说明。 |
| **权限校验与返回 x402 账单**<br>（数据访问权限有效？→ 否：拒绝访问不收费 / 是：返回 x402 支付要求） | **我们 MEMO Vault 外部网关 (`8766`) + MCP Server** | **需要我们开发（核心 ①）** | 编写 `mv_...` 预检逻辑与标准 `HTTP 402` 报价单生成逻辑。 |
| **服务端验钞、验身份与落库交付**<br>（支付及 Agent ID 验证通过？→ 记录付款地址与 Agent ID → 复核权限执行服务 → 原订单幂等重试 → 返回记忆上下文 & 记录计费与审计） | **我们 MEMO Vault 外部网关 (`8766`) + 数据库** | **需要我们开发（核心 ②）** | 调币安 B402 `/verify` & `/settle` 接口 + 查 BSC Agent ID 合约 + 实现原订单幂等重试 + 写计费表与审计表。 |

> **一句话总结我们的开发边界**：  
> **钱包创建、扫码登录钱包、查余额限额、拉起签名——全都是币安官方 `Agentic Wallet Skill` 现成自带的，我们一行代码都不用写（最多只在前端页面写几句静态使用步骤文案教用户怎么配）；我们 MEMO Vault 只专注把自己的「MCP 服务端 x402 开单、验钞结算、Agent ID 校验、幂等发货、记账审计」做好！**

---

## 二、为什么是 Agent 付款，我们 Vault 后端却必须配币安 API？

理解了上面的边界后，就能彻底想通 Vault 后端的作用：
- **Agent（买方）** 用币安 `Agentic Wallet Skill` 做的 `x402` 支付，本质上是签了一张**离线加密支票（`PAYMENT-SIGNATURE`）** 传给我们的 MCP 接口，**此时链上还没有真正扣钱**。
- **我们 MEMO Vault 后端（卖方收银机）** 收到这张支票后，必须用我们自己申请的商户 `MEMO_VAULT_BINANCE_API_KEY` 和 `SECRET_KEY` 去调用币安官方服务端接口：
  1. 调 `/build/papi/v2/b402/verify` 验支票真伪并拿到付款钱包地址；
  2. 调 BNB Chain RPC 查官方合约（`0x60b9262456de011f7d15a54cdd8c48baaa8b022f`），确认该付款钱包持有 `.ai` Agent ID；
  3. 调 `/build/papi/v2/b402/settle` 让币安官方中继器真正把 `USDC` 从 Agent 钱包划转到我们的平台收款地址（`0x5aea...`）。

---

## 三、完整流程图（按「谁来做」分色标注职责归属）

图中**白色虚线框为外部现成能力（不用我们写代码）**，**实线高亮部分才是我们 MEMO Vault 系统内部逻辑**：

```mermaid
flowchart TD
    User(["用户"])

    subgraph VaultPrep["【我们系统 · 已完成】MEMO Vault 数据管理"]
        V1["登录 MEMO Vault"] --> V2["采集上传 AI 记忆或 Agent 轨迹"]
        V2 --> V3["整理与审核记忆"]
        V3 --> V4["创建 Agent 访问授权（不收费）"]
        V4 --> V5["获取专属 MCP 配置 + 查看接入操作说明文案"]
    end

    subgraph BinancePrep["【外部现成 · 用户在币安 App 操作】钱包准备"]
        B1["打开 Binance App"] --> B2["创建 Agentic Wallet"]
        B2 --> B3["申领 Agent ID（.ai）"]
        B3 --> B4["设置使用资金规则及支付限额"]
    end

    User --> V1
    User --> B1

    subgraph AgentSetup["【外部现成 · 用户在 WorkBuddy / Codex 配置】Agent 接入"]
        A1["粘贴配置 MEMO Vault MCP"]
        A2["安装币安官方 Agentic Wallet Skill"] --> A3["在 Agent 发送登录提示词"]
        A3 --> A4["Binance App 扫码确认登录（官方 Skill 自带）"]
        A1 --> A5["完成 Agent 接入"]
        A4 --> A5
    end

    V5 --> A1
    B4 --> A2

    A5 --> R1["用户向 Agent 提出任务"]
    R1 --> R2["Agent 调用 Vault MCP 请求记忆服务"]

    subgraph VaultRuntime1["【我们要开发 · 模块 1】Vault 网关验权与开单"]
        R2 --> D1{"1. 数据访问权限有效？"}
        D1 -- "否" --> E1["拒绝访问 · 不收费（返回 401 / 403）"]
        D1 -- "是" --> R3["Vault 返回标准 x402 支付要求（HTTP 402 报价单）"]
    end

    subgraph ExternalAgentPay["【外部现成 · Agent + 币安官方 Skill 自动执行】"]
        R3 --> D2{"2. 已授权支付权限？"}
        D2 -- "否" --> R4["Agent 向用户展示金额请求同意"]
        R4 -- "拒绝" --> E2["取消调用"]
        R4 -- "同意" --> R5["官方 Skill 执行钱包支付预检"]
        D2 -- "是" --> R5
        R5 --> D3{"3. 钱包检查通过？"}
        D3 -- "否" --> E3["官方 Skill 报错原因 · 停止支付"]
        D3 -- "是" --> R6["官方 Skill 签名并重调 Vault MCP 提交 x402 支付"]
    end

    subgraph VaultRuntime2["【我们要开发 · 模块 2】Vault 网关验钞、幂等交付与审计"]
        R6 --> D4{"4. 支付及 Agent ID 验证通过？"}
        D4 -- "否" --> E4["拒绝交付 · 核对结算状态"]
        D4 -- "是" --> R7["自动记录付款钱包地址及 Agent ID"]
        R7 --> R8["5. 复核权限并执行记忆读取服务"]
        R8 -- "失败" --> E5["原订单幂等重试或处置（保留已付状态，绝不二次扣费）"]
        R8 -- "成功" --> R9["返回记忆上下文"]
        R9 --> O2["Vault 写入调用计费表 + 访问审计日志"]
    end

    R9 --> O1["【外部 Agent】使用记忆上下文完成用户任务"]
```

---

## 四、我们 MEMO Vault 实际要开发的 4 项具体任务

剥离掉所有外部现成组件后，我们团队在 `/root/EverOS` 仓库里要做的事情非常清晰聚焦，只有以下 **4 项**：

### 任务 1：外部网关实现「先验权 → 返 402 报价单 → 验钞与验 Agent ID → 幂等交付」
- **涉及文件**：`src/everos/entrypoints/memo_vault/routes/external_gateway.py`、`service/memo_vault_gateway.py`、`binance_web3_client.py`
- **具体逻辑**：
  1. **严格先验权后报价**：Agent 调用 `read_memory_pack`（及可选扩展 `build_context`）时，先检查网关未暂停、`mv_...` 凭证有效未过期未消费、记忆快照未失效。若无效直接返回 `401/403/409`（不收费）；若有效但未带支付凭证，返回 `HTTP 402` + 标准 `x402` `paymentRequirements` 报价单（**且不标记 `consumed=1`**）。
  2. **防资损顺序核验（先验签 & 先验 Agent ID → 最后扣款结算）**：
     - 收到 Agent 重试提交的 `x402` 签名后，先调 `/build/papi/v2/b402/verify` 验签提取 `payer_wallet`；
     - 再查 BNB Chain 官方 Agent ID 合约（`0x60b9262456de011f7d15a54cdd8c48baaa8b022f`）确认持有 `.ai` 身份（若未持有直接返回 `403 AGENT_ID_REQUIRED`，此时尚未扣款，零资损纠纷）；
     - 全部通过后再调 `/build/papi/v2/b402/settle` 完成链上结算拿到 `tx_hash`（在 B402 商户权限审批完成前，同时兼容 `baw wallet send` 的链上 `tx_hash` 回执核验与本地沙盒模拟模式）。
  3. **复核权限与原订单幂等重试保护**：
     - 结算成功后订单标为 `settled` 并绑定 `grant_id`；
     - 执行记忆读取与渲染：若因瞬时异常失败，保留 `settled` 状态返回可重试错误，Agent 下次重试时识别到已有 `settled` 原订单**直接免二次付款放行交付**；若因车主主动撤销授权导致无法交付，标记为 `settled_undelivered` 留待后台处置。

### 任务 2：Vault MCP Server 适配支付参数与引导提示语
- **涉及文件**：`src/everos/entrypoints/memo_vault_mcp/server.py`
- **具体逻辑**：
  1. 在 `read_memory_pack` 工具的 `inputSchema` 中增加可选字段 `payment_signature`（x402 签名）、`tx_hash`（链上直转哈希兜底）、`order_id`（原订单幂等重试 ID）。
  2. 在 `GatewayMcpClient.request()` 中放行 `HTTP 402` 的完整 JSON 报价单与 `PAYMENT-REQUIRED` 响应头，不再将其掩码为普通 `ACCESS_DENIED`。
  3. 在工具 `description` 提示语中写明标准行为规范（如：“收到 `PAYMENT_REQUIRED` 时，若尚未获得用户支付许可，请先告知用户 Token 数量与 USDC 费用征求同意，再调用 Agentic Wallet 完成支付并携带凭证重试”）。

### 任务 3：数据库双表落库（自动绑定付款地址、Agent ID、计费与审计）
- **涉及文件**：`src/everos/infra/memo_vault_gateway.py`
- **具体逻辑**：
  1. 支付验证通过后自动记录 `payer_wallet` 与 `agent_id_name`；
  2. 记忆交付成功时，在同一 SQLite 事务内同步写入：
     - `mcp_export_billing` 表（供网页「调用计费」查看用量、实付 USDC、付款地址、Agent ID 与 BscScan 交易链接）；
     - `gateway_audit` 表的 `metadata_json`（供网页「外部授权与 MCP → 审计日志」查看完整支付与访问审计记录）。

### 任务 4：前端「MCP 接入指南」补充静态操作步骤提示文案（纯文案提示）
- **涉及文件**：`apps/memo-vault-ui/src/RemoteMcpGuide.tsx`
- **具体逻辑**：
  - **不做任何钱包连接或扫码登录组件**；仅在现有的图 1「添加 MCP Server」操作步骤下方，增加一个简洁的折叠/提示说明块，用 3 步文字告诉用户如何在 Agent 中配合币安钱包使用：
    1. 在手机 Binance App 创建 **Agentic Wallet**、申领 `.ai` **Agent ID** 并设置每日支付限额；
    2. 在 Agent 客户端安装币安官方 `binance-agentic-wallet` Skill，按官方提示发送登录指令并用 Binance App 扫码登录；
    3. 向 Agent 提问调用 MEMO Vault 记忆时，Agent 将自动通过 `x402` 协议按 Token 计费结算。

---

## 五、环境变量配置规划（`/root/EverOS/.env`）

```ini
# 1. 网页创建授权前支付（已关闭，仅保留代码备用）
MEMO_VAULT_REQUIRE_PACK_PAYMENT=0

# 2. Agent 通过 MCP 请求记忆服务时触发 x402 支付（主流程开启）
MEMO_VAULT_REQUIRE_MCP_DELIVERY_PAYMENT=1

# 3. 是否强制要求付款 AgentWallet 持有 BNB Chain .ai Agent ID（1=强制要求，0=仅记录不拦截）
MEMO_VAULT_REQUIRE_AGENT_ID=1

# 4. 支付运行模式与币安 Web3 API 配置
# 本地联调设 SANDBOX=1；真链测试设 SANDBOX=0
# B402 商户权限获批后设 ENABLE_B402=1（获批前设 0 兼容链上 USDC 转账回执核销）
MEMO_VAULT_PAYMENT_SANDBOX=0
MEMO_VAULT_ENABLE_B402=0
MEMO_VAULT_PAYEE_ADDRESS=0x5aea06EE6a753e3323Ec3D547f3cEe3A064FC641
MEMO_VAULT_BINANCE_API_KEY=BX-...
MEMO_VAULT_BINANCE_SECRET_KEY=...

# 5. 按 Token 计费单价与最低门槛
MEMO_VAULT_MCP_PRICE_PER_1K_TOKENS=0.002
MEMO_VAULT_MCP_MIN_FEE_USDC=0.001
MEMO_VAULT_BILLING_CURRENCY=USDC
```
