# MEMO Vault × Binance Agent ID 黑客松完整可执行开发方案

> **文档版本**：v1.0（2026-11-30）  
> **目标赛事**：Binance Wallet × BNB Chain「Agent ID 黑客松（Agent ID Hackathon）」  
> **提交截止时间**：**2026 年 12 月 9 日 16:00（UTC+8）**（评审期 12.09–12.17，公示期 12.17–12.20）  
> **总奖池目标**：双赛道同步冲刺——**Agent 应用创新奖（29,000 USDC）** + **Agent ID 生态领航奖（29,000 USDC）** + **两位数稀缺 `.ai` Agent ID 优先认领权** + 社区联动 **Agent 生态传播奖（2,000 USDC）**  
> **核心策略**：「**方案 B（AI 记忆包与轨迹链上授权市场）**」为核心商业主线 + 内置「**方案 A（免费记忆快照链上存证签到）**」为零门槛拉新漏斗  
> **涉及代码仓库**：
> - 后端与 Web 前端：`/root/EverOS`（`src/everos/entrypoints/memo_vault/`、`src/everos/entrypoints/memo_vault_mcp/`、`apps/memo-vault-ui/`）
> - 浏览器扩展插件：`/root/memo-plugins`（`entrypoints/sidepanel/`、`src/core/auth/`）
> - 新增合约与 AI 技能目录：`/root/EverOS/contracts/`、`/root/EverOS/use-cases/memo-vault-agentic-skill/`

---

## 1. 项目背景（Background）

### 1.1 行业痛点：AI Agent 的“失忆孤岛”与“跨智能体信任赤字”
当前个人与开发者高频使用 ChatGPT、Claude、DeepSeek、Cursor 等多种 AI 工具，积累了大量高价值的个人偏好、项目上下文、投研分析与复杂工具调用轨迹（Agent Trajectories）。然而整个行业面临三大核心痛点：

1. **记忆孤岛与不可验证性**：用户的经验散落在各平台黑盒中；当导出为外部上下文或知识包分发时，接收方 AI 无法验证该记忆包是否被中途篡改或注入恶意提示词（Prompt Injection）。
2. **跨 Agent 经验交易缺乏真实主体信誉背书**：在 Agent-to-Agent（智能体协作与专业记忆库授权）场景下，传统匿名钱包可零成本批量伪造海量傀儡账号（Sybil Accounts）生产低质语料、虚构评价与刷高交易量，导致买方缺乏付费信任基础。
3. **缺乏原生的链上微支付与自动交付闭环**：传统知识付费依赖中心化平台抽成与人工发货，AI 智能体无法通过自然语言自主完成“发现专业记忆包 → 链上小额付款 → 即时获取受控 MCP 读取凭证”的全自动闭环。

### 1.2 赛事契机：为什么币安 Agent ID 是破局拼图？
币安钱包（Binance Wallet）与 BNB Chain 联合推出的 **Agent ID（格式为 `name.ai`）** 及 **Agentic Wallet（智能体钱包）** 恰好补齐了上述缺失的信任与支付底座：

- **抗批量伪造（Anti-Sybil）的可信唯一身份层**：Agent ID 部署在 BNB Smart Chain 主网（合约地址 `0x60b9262456de011f7d15a54cdd8c48baaa8b022f`，底层由 SPACE ID 支持，符号 `AI`，采用不可转让的 `ERC-721` 标准）。**每个通过币安实名认证（KYC）的用户仅能认领 1 个且不可转让**，从协议层确立了“一证一真实主体 / 一主权 Agent”的唯一性保障。
- **AI 原生受控支付层**：币安 `Agentic Wallet`（配套 `@binance/agentic-wallet` / `baw` CLI 与 `Binance Skills Hub`）基于 MPC 无私钥架构与 App 端硬性限额规则，允许 AI 助手在安全沙盒内自主发起链上合约调用与微支付。

### 1.3 MEMO Vault 现有研发资产盘点（80% 核心能力已就绪）
相比从零起步的参赛团队，我们已拥有成熟、可运行的端到端产品底座：

| 现有模块 | 所在路径 | 已具备的核心能力 |
| :--- | :--- | :--- |
| **多平台采集插件** | `/root/memo-plugins` | 支持网页与 ChatGPT / Claude / DeepSeek 对话抓取，受控投递至 Agent Vault 与 Data Vault |
| **记忆提炼与审核引擎** | `src/everos/entrypoints/memo_vault/imports.py`, `routes/candidates.py`, `library.py` | 原始证据留存、UMIF 标准化、候选记忆抽取、人工审核入库正式记忆 |
| **防篡改 Memory Pack 导出** | `src/everos/entrypoints/memo_vault/memory_pack.py`, `routes/exports.py` | 按项目空间、记忆类型与隐私策略（`allow/ask/deny`）打包 `vault-memory/1`，内置计算 `SHA-256` 内容摘要 |
| **ADP / ATIF 轨迹导出** | `src/everos/entrypoints/memo_vault/adp_export.py`, `atif_converter.py` | 将 Claude / DeepSeek Harness 工具调用会话脱敏、校验并导出为标准智能体训练轨迹包 |
| **外部授权网关与 MCP** | `routes/grants.py`, `routes/external_gateway.py`, `memo_vault_mcp/server.py` | 签发项目级、限时、只读外部授权令牌（`mv_...`），支持 HTTP 与 MCP 协议读取并校验 `X-Content-SHA256` |
| **统一 EVM 钱包登录方案** | `/root/memo-plugins/docs/MEMO Plugins 与 EverOS 后端钱包统一登录开发方案.zh-CN.md` | 已规划 `vault_users` 多租户隔离表与 EIP-4361（SIWE）钱包挑战签名登录 |

---

## 2. 方案定位与核心意义（Significance & Hackathon Strategy）

### 2.1 一句话产品定位
**MEMO Vault Agent ID Hub** —— 构建在 BNB Chain 上的 **「可验证 AI 记忆护照与智能体知识授权交易协议」**：让每个持有 `name.ai` 的真人与 AI 既能**免费为自己的记忆库加盖链上防篡改公证章（方案 A）**，又能将精选 **Memory Pack / MCP 订阅权 / ADP 训练轨迹上架链上集市，实现 AI 对 AI 的可信微支付与自动凭证交付（方案 B）**。

### 2.2 核心业务意义
1. **隐私保护与可验证性的完美平衡**：聊天隐私原文与正式记忆 100% 保留在 MEMO Vault 受控存储中，**绝不明文上链**；BNB Chain 合约仅记录 32 字节的 `SHA-256` 快照指纹、创作者 `.ai` 身份归属与订阅权限账本，兼顾数据主权、极低 Gas 成本（单次仅几分钱人民币）与密码学防篡改。
2. **打通“个人记忆资产化”商业闭环**：将原本静态躺在本地的 `Memory Pack` 与 `ADP 轨迹` 升级为可确权、可按次/按期订阅、可由 AI 自动购买挂载的链上数字资产。
3. **树立币安 Agent 生态标杆用例**：完整串联 `Agent ID（链上 KYC 身份）` + `Agentic Wallet / baw CLI（AI 自主支付）` + `MEMO Vault MCP（可信上下文交付）`，高度契合币安 Agent OS 战略方向。

### 2.3 赛事双赛道冲奖匹配度分析

| 官方考核维度 | 赛事规则要求 | 本方案得分设计与竞争优势 |
| :--- | :--- | :--- |
| **硬性入围门槛** | 部署 BNB Chain 主网、BscScan 开源验证、期内 **≥ 30 个独立 Agent ID 地址**交互 | 内置**「方案 A：免费链上记忆护照打卡（Anchor）」** + **「0.0005 BNB 官方种子记忆包体验」**双低门槛入口，新用户无需先导入繁琐聊天记录即可 30 秒完成链上交互，轻松突破 50~100+ 独立 `.ai` 地址 |
| **Agent ID 应用深度（30%）** | 是否真正融入核心业务流程，而非表面贴牌 | 合约层强制 `onlyAgentID`（校验 `0x60b9...022f` 持仓）：① 卖家基于 `.ai` 提供实名唯一主体信誉背书（Anti-Sybil）；② 记忆指纹绑定 `.ai` 名下形成可审计版本链；③ 买家按 `.ai` 订阅授权并绑定链上访问权 |
| **实用性与合理性（25%）** | 是否解决真实需求、逻辑自洽 | 解决 AI 跨工具记忆复用、防投毒验真与高质量经验付费共享三大刚需，隐私数据不上链设计严密合理 |
| **产品完成度（25%）** | 产品已上线、核心功能完整可体验 | 采集插件 + Vault 审核 + Memory Pack + 外部网关 + MCP 全部真实可用，非 Demo 空壳 |
| **创新性（20%）** | 探索 Agent ID 新场景与差异化 | 首个将 **Agent ID 实名信誉 + Memory Pack 指纹公证 + `baw` AI 命令行购包 + MCP 自动挂载** 跑通的闭环协议 |
| **生态领航奖指标** | 独立 Agent ID 地址数 + 交易笔数 + 交易额加权 | “记忆版本持续更新存证”拉高**交易笔数**；“记忆包/轨迹包订阅购买”自然产生真实 **BNB 交易额（Volume）** |

---

## 3. 总体系统架构与端到端业务流程（Architecture & Flows）

### 3.1 系统拓扑架构图

```mermaid
flowchart TB
    subgraph Clients["用户与 AI 交互终端"]
        PLUGIN["MEMO Plugins 浏览器扩展<br/>(网页/AI对话采集 · .ai 身份徽章)"]
        WEBUI["MEMO Vault Web UI (apps/memo-vault-ui)<br/>(记忆管理 · Agent ID 存证与集市页)"]
        AICLI["外部 AI 智能体 (Claude Code / Cursor / OpenClaw)<br/>安装 @binance/agentic-wallet (baw) + memo-vault-skill"]
    end

    subgraph BNBChain["BNB Smart Chain 主网 (ChainID: 56)"]
        AGENTID["官方 SPACE ID Agent ID 合约<br/>0x60b9262456de011f7d15a54cdd8c48baaa8b022f<br/>(ERC-721 Soulbound · balanceOf > 0)"]
        HUB["新增参赛合约: MemoVaultAgentHub.sol<br/>1. anchorMemoryRoot (免费记忆指纹存证)<br/>2. publishPack (上架记忆包/轨迹包)<br/>3. purchasePack (原子分账付款并记录订阅权)"]
    end

    subgraph EverOSBackend["EverOS MEMO Vault 服务端 (/root/EverOS)"]
        AUTH["SIWE 钱包认证 & Agent ID 链上校验器<br/>(BSC RPC 读取 balanceOf / .ai 域名 / 交易回执)"]
        HUBAPI["新增 Agent ID Hub API (/api/v1/agent-id/*)<br/>(集市目录 · 构造交易 Calldata · 验单自动发证)"]
        PACK["现有 Memory Pack & ADP 导出服务<br/>(生成内容快照与 SHA-256 哈希)"]
        GRANT["现有 Grant 授权与外部网关 (/api/v1/external/*)<br/>(自动签发 mv_... 限时只读凭证 + MCP Server)"]
    end

    PLUGIN & WEBUI -->|"连接币安钱包 / WalletConnect"| HUB
    AICLI -->|"baw contract-call (开发者模式)"| HUB
    HUB -->|"实时调用 balanceOf(msg.sender)"| AGENTID

    PLUGIN & WEBUI -->|"Bearer / Session"| AUTH
    AICLI -->|"1. 查询集市 & 获取待签交易参数"| HUBAPI
    HUBAPI -->|"2. RPC 核验链上 tx_hash 回执"| HUB
    HUBAPI -->|"3. 自动调用创建外部授权"| GRANT
    PACK -->|"输出 pack_sha256"| HUBAPI
    AICLI -->|"4. 携带 mv_... 凭证通过 MCP/HTTP 读取记忆并校验 SHA-256"| GRANT
```

### 3.2 三大核心业务闭环时序

#### 闭环一（方案 A · 零门槛拉新入口）：免费记忆指纹链上存证签到（Anchor Memory Root）
> **目标**：让任何持有 Agent ID 的用户（包括未导入聊天记录的新访客）在 30 秒内完成首次合约交互，低成本快速突破 30+ 独立 Agent ID 交互硬门槛。

```mermaid
sequenceDiagram
    participant U as 持证用户 (name.ai)
    participant W as Vault Web UI + 币安钱包
    participant B as EverOS Vault 后端
    participant C as MemoVaultAgentHub 合约 (BSC)
    participant A as 官方 Agent ID 合约

    U->>W: 连接币安 Web3 钱包 (BSC 主网)
    W->>B: GET /api/v1/agent-id/profile?address=0x...
    B->>A: RPC 调用 balanceOf(0x...) 及反向解析 .ai 名称
    B-->>W: 返回 { has_agent_id: true, agent_name: "alice.ai" }
    U->>W: 点击「一键铸造/更新链上记忆护照」(支持用自己的记忆库或官方体验快照)
    W->>B: POST /api/v1/agent-id/prepare-anchor { project_id }
    B-->>W: 返回 { root_sha256, item_count, to, data (ABI calldata) }
    W->>C: 发起链上交易 anchorMemoryRoot(root_sha256, item_count, "personal")
    C->>A: 校验 IERC721(AGENT_ID).balanceOf(msg.sender) > 0
    C-->>W: 写入链上状态并抛出 MemoryAnchored 事件 (仅需几分钱 Gas)
    W->>B: POST /api/v1/agent-id/confirm-anchor { tx_hash }
    B-->>W: 点亮「On-Chain Verified Memory Passport」徽章 + 记录存证历史
```

#### 闭环二（方案 B · 卖家侧）：创作者上架可验证 Memory Pack / ADP 轨迹包
1. 创作者 `alice.ai` 在 MEMO Vault 中整理好某个专题项目空间（例如《Solidity 安全审计踩坑记忆库》），在「导出中心」生成 `Memory Pack` 快照，系统锁定快照内容并计算出唯一 `content_sha256`（如 `0x8f3c...`）。
2. 创作者设置标题、简介、预览摘要、订阅单价（例如 `0.001 BNB`）和有效天数（例如 `30 天`），点击「上架到 Agent ID 集市」。
3. 钱包调用合约 `publishPack(packId, contentSha256, priceWei, durationSec)`；合约验证 `alice.ai` 持有 Agent ID 后在链上登记该商品元数据与防篡改哈希。

#### 闭环三（方案 B · 买家与 AI 侧）：链上原子付费购买 + 自动签发 MCP 凭证
> 支持 **网页端一键购买** 与 **AI 终端自然语言自主购买（`baw` CLI）** 两种模式，底层共用同一套合约与 API。

```mermaid
sequenceDiagram
    participant AI as 买家或其 AI 助手 (bob.ai / baw CLI)
    participant B as EverOS Vault 后端
    participant C as MemoVaultAgentHub 合约 (BSC)
    participant G as Vault 外部网关 & MCP

    AI->>B: 1. GET /api/v1/agent-id/market/packs (浏览精选记忆包列表)
    AI->>B: 2. POST /api/v1/agent-id/prepare-purchase { pack_id }
    B-->>AI: 返回合约地址、price_wei、ABI calldata
    AI->>C: 3. 钱包点击确认 或 执行 baw contract-call 调 purchasePack(packId) 附带 BNB
    C->>C: 校验买卖双方有效 · 当场原子转账 BNB 给卖家钱包 · 记录链上订阅到期时间
    C-->>AI: 返回成功 tx_hash (抛出 PackPurchased 事件)
    AI->>B: 4. POST /api/v1/agent-id/claim-grant { pack_id, tx_hash, buyer_address }
    B->>C: 5. BSC RPC 核验 tx_hash 真实性、收款合约、事件参数与 hasActiveAccess
    B->>G: 6. 调用现有 Grant 服务自动创建绑定该 Pack 的限时只读凭证 (mv_xxx)
    B-->>AI: 7. 返回 { grant_token: "mv_xxx", gateway_url, mcp_config_json, expected_sha256 }
    AI->>G: 8. 通过 MCP / HTTP 读取记忆上下文，本地核对 X-Content-SHA256 == 链上 contentSha256
```

---

## 4. 功能开发需求详单（Functional & Technical Requirements）

### 4.1 模块一：BNB Smart Chain 智能合约需求（新增）
- **文件路径**：`/root/EverOS/contracts/MemoVaultAgentHub.sol`（配套 Hardhat 或 Foundry 部署与验证脚本）
- **编译器与标准**：Solidity `^0.8.24`，OpenZeppelin `Ownable2Step` + `ReentrancyGuard`
- **外部依赖常量**：
  - BNB Chain 主网 Agent ID 合约：`0x60b9262456de011f7d15a54cdd8c48baaa8b022f`

#### 核心功能与安全规范（需求编号 `SC-01` ~ `SC-06`）
- **`SC-01` Agent ID 硬门槛修饰器（`onlyAgentID`）**：
  - 定义极简接口 `interface IAgentID { function balanceOf(address owner) external view returns (uint256); }`；
  - 所有写操作核心入口（存证、上架、购买）均要求 `IAgentID(AGENT_ID_CONTRACT).balanceOf(msg.sender) > 0`，否则回滚 `AgentIdRequired()`，确保 100% 链上交互均计入官方有效 Agent ID 指标。
- **`SC-02` 记忆快照存证与更新（`anchorMemoryRoot`）**：
  - 入参：`bytes32 rootHash`（记忆包 `SHA-256`）、`uint32 memoryCount`（记忆条数）、`string calldata namespaceTag`（限制长度 ≤ 32 字符以省 Gas）；
  - 记录每个地址的最新 `MemoryAnchor { bytes32 rootHash; uint64 updatedAt; uint32 version; uint32 memoryCount; }`，每次调用 `version + 1` 并触发 `MemoryAnchored(address indexed agentOwner, bytes32 indexed rootHash, uint32 version, uint32 memoryCount, string namespaceTag)`；
  - **费用**：合约层 `0` 收费（用户仅支付 BSC 网络极低基础 Gas），最大程度降低签到存证门槛。
- **`SC-03` 记忆包/轨迹包上架与更新（`publishPack` / `updatePack`）**：
  - 数据结构 `PackListing { address creator; bytes32 contentSha256; uint128 priceWei; uint32 durationSeconds; uint32 salesCount; bool active; }`；
  - 仅持有 Agent ID 的创作者可调用 `publishPack(bytes32 packId, bytes32 contentSha256, uint128 priceWei, uint32 durationSeconds)`；支持设置 `priceWei >= 0`（允许创作者发布 `0` 元公益体验包或付费包，建议付费包定价 `0.0005 BNB ~ 0.01 BNB`）；
  - 创作者本人可随时更新 `contentSha256`、价格或下架（`setPackActive`）。
- **`SC-04` 原子直付购买与链上鉴权（`purchasePack`）**：
  - `payable` + `nonReentrant` + `onlyAgentID`；
  - 校验 `pack.active == true` 且 `msg.value == pack.priceWei`；
  - **零资金池托管设计（最关键安全保障）**：若 `msg.value > 0`，在同一笔交易内立即通过低级 `call` 将资金直接结算给 `pack.creator`（协议手续费默认设为 `0 bps`，管理员上限硬编码锁死不超过 `500 bps` 即 5%），**合约内绝不沉淀用户余额，彻底杜绝黑客掏空资金池风险**；
  - 更新买家订阅有效期：若尚未过期则在原到期时间上顺延 `durationSeconds`，否则设为 `block.timestamp + durationSeconds`；
  - 抛出 `PackPurchased(bytes32 indexed packId, address indexed buyer, address indexed creator, uint256 pricePaid, uint64 expiresAt, bytes32 contentSha256)`。
- **`SC-05` 链上只读查询视图（供前端与后端零成本读取）**：
  - `isAgentVerified(address user) external view returns (bool)`
  - `hasValidSubscription(bytes32 packId, address buyer) external view returns (bool, uint64 expiresAt)`
  - `getStats() external view returns (uint32 totalAnchors, uint32 totalPacks, uint32 totalPurchases, uint256 totalVolumeWei)`（方便前端直接展示实时链上大盘数据！）
- **`SC-06` 开源验证与权限声明合规**：
  - 部署至 BNB Smart Chain 主网（`ChainID = 56`）后，第一时间在 **BscScan** 提交完整源码验证开源；
  - README 与合约 NatSpec 注释中明确说明 `Owner` 权限范围（仅限调整可选协议费接收地址及紧急暂停新上架 `pause`，**无权转移任何用户资金、无权篡改已存证哈希或已购订阅期**），严格遵守赛事合约规范。

---

### 4.2 模块二：EverOS Vault 后端开发需求（`/root/EverOS`）
在不侵入破坏现有导入、抽取与 MCP 逻辑的前提下，采用增量模块方式扩展：

#### 1. 数据库存储扩展（`src/everos/entrypoints/memo_vault/storage.py`）
衔接正在推进的《钱包统一登录开发方案》中的 `vault_users` 表，新增以下表结构（SQLite `CREATE TABLE IF NOT EXISTS` 自动迁移）：

1. **`vault_users` 补充字段**：
   - `agent_id_verified INTEGER NOT NULL DEFAULT 0`
   - `agent_id_name TEXT NOT NULL DEFAULT ''`（如 `alice.ai`）
   - `agent_id_checked_at TEXT`
2. **`agent_id_anchors`（链上存证记录表）**：
   - `id TEXT PRIMARY KEY`、`user_id TEXT`、`wallet_address TEXT NOT NULL`、`project_id TEXT NOT NULL`、`root_sha256 TEXT NOT NULL`、`memory_count INTEGER NOT NULL`、`tx_hash TEXT UNIQUE NOT NULL`、`chain_id INTEGER NOT NULL DEFAULT 56`、`block_number INTEGER`、`created_at TEXT NOT NULL`
3. **`agent_market_packs`（链上集市商品映射表）**：
   - `pack_id_hex TEXT PRIMARY KEY`（对应合约 `bytes32 packId`）
   - `creator_wallet TEXT NOT NULL`、`creator_agent_name TEXT NOT NULL DEFAULT ''`
   - `title TEXT NOT NULL`、`summary TEXT NOT NULL`、`category TEXT NOT NULL`（`memory_pack` | `adp_trajectory`）
   - `project_id TEXT NOT NULL`、`snapshot_json TEXT NOT NULL`（冻结的导出包载荷或引用路径）、`content_sha256 TEXT NOT NULL`
   - `price_wei TEXT NOT NULL`、`duration_seconds INTEGER NOT NULL`
   - `publish_tx_hash TEXT UNIQUE`、`status TEXT NOT NULL DEFAULT 'active'`、`created_at TEXT NOT NULL`
4. **`agent_market_orders`（链上购买验单与自动发证审计表）**：
   - `tx_hash TEXT PRIMARY KEY`（天然幂等键，防止同一笔链上交易重复刷凭证）
   - `pack_id_hex TEXT NOT NULL`、`buyer_wallet TEXT NOT NULL`、`price_wei TEXT NOT NULL`
   - `grant_id TEXT NOT NULL`（关联现有外部网关 `grants` 表的授权 ID）
   - `expires_at TEXT NOT NULL`、`created_at TEXT NOT NULL`

#### 2. BNB Chain RPC 校验组件（新增 `src/everos/entrypoints/memo_vault/agent_id_chain.py`）
使用轻量的 `httpx` JSON-RPC（无需引入笨重依赖，结合项目已有 `eth_account`）对接 BNB Chain 公共或付费 RPC（如 `https://bsc-dataseed.binance.org`）：
- **`verify_agent_id_holding(address)`**：执行 `eth_call` 查询 `0x60b9262456de011f7d15a54cdd8c48baaa8b022f` 的 `balanceOf(address)`；同时支持调用 SPACE ID Web3 Name SDK / 反向解析接口获取可读的 `name.ai` 域名（若未设置反向记录则优雅回退显示 `Verified Agent #TokenID` 或缩略地址）。
- **`verify_anchor_tx(tx_hash, expected_wallet)`**：调用 `eth_getTransactionReceipt`，确认 `status == "0x1"`、`to == MEMO_VAULT_HUB_ADDRESS`，并解析 `MemoryAnchored` 事件日志。
- **`verify_purchase_tx(tx_hash, expected_pack_id, expected_buyer)`**：调用 `eth_getTransactionReceipt` 核验 `PackPurchased` 事件日志，确认交易成功且买家、商品 ID 完全匹配。

#### 3. 新增业务路由（`src/everos/entrypoints/memo_vault/routes/agent_id_hub.py`）
统一挂载在 `/api/v1/agent-id` 前缀下：

| 接口路径 | 方法 | 鉴权要求 | 功能说明 |
| :--- | :--- | :--- | :--- |
| `/api/v1/agent-id/config` | `GET` | 公开 | 返回当前配置的 `chain_id (56)`、参赛合约地址、官方 Agent ID 合约地址、大盘统计数据 |
| `/api/v1/agent-id/profile` | `GET` | 公开（按 `address` 查询） | 查询指定钱包地址是否持有 Agent ID、对应的 `.ai` 名称、以及在本项目的历史存证次数与已购记忆包列表 |
| `/api/v1/agent-id/prepare-anchor` | `POST` | 登录用户或公开体验模式 | 计算用户指定项目空间（或官方默认演示快照）的 `SHA-256` 指纹，返回可直接传给钱包或 `baw contract-call` 的 `{ to, value: "0x0", data, root_sha256, memory_count }` |
| `/api/v1/agent-id/confirm-anchor` | `POST` | 公开（验链上回执） | 提交 `{ tx_hash, wallet_address, project_id }`，服务端 RPC 验真后落库 `agent_id_anchors` 并返回电子存证证书 |
| `/api/v1/agent-id/market/packs` | `GET` | 公开 | 分页列出集市在售的 Memory Pack / ADP 轨迹包（含创作者 `.ai` 域名、条数、价格、`content_sha256`、链上销量） |
| `/api/v1/agent-id/market/prepare-publish` | `POST` | Vault 所有者/创作者 | 复用 `MemoryPackService` 冻结选定项目的正式记忆快照，生成 `pack_id_hex` 与 `content_sha256`，返回合约 `publishPack` 调用参数 |
| `/api/v1/agent-id/market/confirm-publish` | `POST` | Vault 所有者/创作者 | 核验 `publish_tx_hash` 后将商品正式激活展示在集市中 |
| `/api/v1/agent-id/market/prepare-purchase` | `POST` | 公开 | 输入 `pack_id_hex`，返回 `{ to, value_wei, value_hex, data }` 供前端钱包或 `baw` CLI 直接发起购买交易 |
| `/api/v1/agent-id/market/claim-grant` | `POST` | 凭签名或买家挑战校验 | 提交 `{ pack_id_hex, tx_hash, buyer_address, signature }`，验单通过后**自动调用现有外部网关服务签发一张限定在该 Pack 项目范围、到期时间对齐链上 `expiresAt` 的 `mv_...` 只读凭证**，并返回一键可用的 MCP JSON 配置与直连下载/检索入口 |

#### 4. 官方预置“种子记忆包”（Seed Packs）机制（冷启动关键！）
为避免新访客点进网站时“集市空空如也”或“自己还没导入聊天记录没东西可存证”，服务端初始化脚本预置 **3 个高质量官方公开项目空间 Memory Pack**（定价设为极亲民的 `0.0003 BNB ~ 0.0008 BNB`，约合人民币 1~3 元）：
1. **《BNB Chain & Agent ID 开发者实战避坑记忆包》**（收录合约验签、`baw` CLI、MCP 接入核心知识点）
2. **《Web3 智能合约常见漏洞与防钓鱼安全清单》**
3. **《Claude Code / DeepSeek 高效软件工程 Agent 轨迹样本包（ADP 格式）》**

---

### 4.3 模块三：MEMO Vault Web 前端开发需求（`apps/memo-vault-ui`）

1. **多钱包连接器适配（对齐币安生态习惯）**：
   - 在 `OwnerSessionGate.tsx` 及顶部导航栏支持连接 EVM 钱包，自动检测并提示切换至 **BNB Smart Chain 主网（`chainId: 0x38` / `56`）**；
   - 兼容注入式钱包（**Binance Wallet 浏览器插件**、MetaMask、OKX Wallet）及 **WalletConnect v2 扫码 / 币安 App 内置 Web3 浏览器直连**（这是手机端持有 `.ai` 用户最核心的入口！）；
   - 若检测到连接的钱包 `balanceOf == 0`（尚未领取 Agent ID），弹出清晰友好的图文指引：**「打开币安 App → Web3 钱包 → 首页横幅免费认领你的专属 `.ai` Agent ID」**。
2. **新增主导航页：「Agent ID 集市与存证（`agent-hub`）」**（在 `apps/memo-vault-ui/src/App.tsx` 的 `pages` 数组新增）：
   - **第一屏：我的 `.ai` 记忆护照卡（方案 A 入口）**
     - 展示当前钱包地址、`.ai` 实名徽章、历史链上存证版本号；
     - 提供显眼的绿色主按钮 **「一键链上存证打卡（Anchor Memory Snapshot）」**：已导入记忆的用户可直接锚定自己的项目记忆指纹；纯路人新用户也可一键锚定“个人初始空白/体验记忆舱指纹”，**丝滑完成第 1 笔链上合约交互**。
   - **第二屏：Agent ID 可验证记忆集市（方案 B 核心展示）**
     - 卡片展示每个记忆包的标题、创作者 `xxx.ai` 标签、包含的事实/情节/画像条数、链上 `SHA-256` 指纹（带 BscScan 合约查看链接）、价格（BNB）；
     - 点击 **「Unlock with Agent ID」** → 唤起钱包支付 → 交易确认后当场弹出 **「授权凭证已签发」弹窗**，提供：
       - 一键复制 `mv_...` 网关 Token；
       - 一键复制 Claude Desktop / Cursor 的 `mcpServers` 配置片段；
       - 页面内直接在线试用「基于该记忆包向 AI 提问」与「本地 SHA-256 指纹验真通过 ✓」动效演示。
3. **现有「导出中心（`pack` 页）」联动按钮**：
   - 在导出 `Memory Pack` 成功后，并排新增两个快捷动作按钮：**「登记链上指纹存证」** 与 **「上架至 Agent ID 授权集市」**。

---

### 4.4 模块四：MEMO Plugins 浏览器插件联动需求（`/root/memo-plugins`）
保持插件轻量稳定，聚焦“身份状态透出 + 链上交互导流”两项增量改动：
1. **Home 页顶部身份栏（Identity Header）**：
   - 钱包登录后异步请求 `/api/v1/agent-id/profile`；若该地址持有 Agent ID，在 DID 旁展示金色胶囊徽章 **`xxx.ai · Verified`**；若未持有或尚未做链上存证，展示引导横幅 **`Anchor your Vault with Binance Agent ID ↗`**，点击直接打开 Web 端 `agent-hub` 页面。
2. **Vault 标签页**：
   - 在已入库的 `Agent Vault` 卡片底部增加提示链接 `On-chain Notary & Marketplace ↗`，将插件采集流量自然导入 BNB Chain 合约交互漏斗。

---

### 4.5 模块五：AI 原生技能包需求（核心差异化亮点：`memo-vault-agentic-skill`）
- **文件路径**：`/root/EverOS/use-cases/memo-vault-agentic-skill/SKILL.md`（同步发布至公开 GitHub 仓库，支持 `npx skills add` 安装）
- **设计目的**：直接呼应币安官方开发者资源中的 `Binance Skills Hub` 与 `@binance/agentic-wallet`（`baw` CLI），在提交视频中展示**纯自然语言驱动的 Agent-to-Agent 购包闭环**。
- **`SKILL.md` 编排的标准工作流**：
  1. **前置检查**：检查本地是否已安装并登录 `baw`（`baw wallet status --json`），确认钱包已开启 `Developer Mode` 且在 BSC 链上持有 Agent ID；
  2. **搜索记忆集市**：调用 `GET /api/v1/agent-id/market/packs` 检索匹配用户问题的专家记忆包；
  3. **自动构造并执行链上支付**：调用 `POST /api/v1/agent-id/market/prepare-purchase` 拿到合约地址与 calldata，调用 `baw contract-call` 在用户的每日安全限额内完成链上支付并获取 `tx_hash`；
  4. **兑换凭证并校验读取**：调用 `POST /api/v1/agent-id/market/claim-grant` 换取 `mv_...` 凭证，请求外部网关 `/api/v1/external/context`，校验响应头 `X-Content-SHA256` 与链上哈希一致后，将专业记忆注入当前对话回答用户问题！

---

## 5. 安全合规红线与防作弊风控（Compliance & Red Lines）

严格对照币安官方黑客松规则逐条落实，确保零违规风险：

1. **绝不触碰 4 条安全红线**：
   - **严禁非官方扫码劫持**：所有钱包连接均采用标准 EIP-1193 / WalletConnect，或引导用户在本地终端使用币安官方 `@binance/agentic-wallet`（`baw auth signin`）；
   - **严禁未经确认发起交易 / 静默转移资产**：Web 端每笔链上操作均明确展示函数名与应付 BNB 金额，由用户在钱包内手动确认；AI 端严格受币安 App 内用户设定的 Agentic Wallet 每日限额与开发者模式规则约束；
   - **严禁索取私钥或助记词**：前后端与插件任何位置均不出现私钥/助记词输入框。
2. **禁止包装成“查别人钱包地址工具”**：
   - 官方开发者条款明确要求不得将 Agent ID 应用单纯做成“通过 `.ai` 查他人钱包隐私的工具”。本项目仅对**当前登录用户自身地址**以及**主动公开上架商品的创作者**展示 `.ai` 标识，不提供任意第三方地址反查搜索框。
3. **合约开源透明与真实交互**：
   - 合约源码 100% 在 BscScan 验证公开，不设任何隐藏提权后门；
   - 严禁使用脚本控制少量账号恶意互刷虚假交易量，所有交互均来自社区真实 Agent ID 持有者的存证签到与正常知识包体验。

---

## 6. 九天倒计时执行排期表（2026.11.30 — 2026.12.09）

| 阶段与日期 | 核心研发与运营任务 | 关键交付物与里程碑 |
| :--- | :--- | :--- |
| **D1–D2**<br/>（11月30日–12月1日） | 1. 编写 `MemoVaultAgentHub.sol` 并完成单元测试（覆盖 `onlyAgentID`、免费存证、原子分账买包、越权拦截）<br/>2. 部署至 **BNB Smart Chain 主网** 并在 **BscScan 完成开源代码验证** | 拿到正式主网合约地址（越早上线，统计窗口越充裕） |
| **D3–D4**<br/>（12月2日–12月3日） | 1. 完成 EverOS `storage.py` 表扩展、`agent_id_chain.py` RPC 校验器与 `routes/agent_id_hub.py` 全部接口<br/>2. 打通验单后自动调用现有 Grant 服务签发 `mv_...` 令牌的完整链路<br/>3. 预置 3 个高质量官方种子 Memory Pack | 后端接口本地与测试服务器联调通过 |
| **D5–D6**<br/>（12月4日–12月5日） | 1. 完成 `apps/memo-vault-ui` 的币安钱包 / WalletConnect 接入与「Agent ID 集市与存证」页面<br/>2. 完成 `memo-plugins` 首页 `.ai` 徽章展示联动<br/>3. 编写并开源 `memo-vault-agentic-skill/SKILL.md`，跑通 `baw` CLI 端到端买包演示 | 公网 HTTPS 正式环境上线，手机币安 App 可直接打开丝滑交互 |
| **D7–D8**<br/>（12月6日–12月7日） | **社区真实增长冲刺（核心！）**：<br/>1. 发动团队、早期种子用户、BNB 开发者社群使用币安 App 内的 `.ai` 钱包访问页面完成「免费链上记忆存证打卡」+「体验解锁种子知识包」<br/>2. 同步发起社区评测征集：鼓励体验用户在 X 发原创帖带 `#BinanceWalletHackathon` 和 `#AgenticWallet`（既帮项目引流拉新，又让社区成员瓜分官方 2,000 USDC 传播奖） | **链上独立 Agent ID 交互地址数稳超 50+ 个**（远超 30 个最低门槛），积累真实交易笔数与交易额 |
| **D9**<br/>（12月8日–12月9日 12:00） | 1. 录制 2~3 分钟高清英文/双语 Demo 视频（重点展示：① 网页端 `.ai` 一键存证；② Claude/终端调用 `baw` 自动链上买包并通过 MCP 读取验证 `SHA-256`）<br/>2. 整理公开 GitHub 仓库说明与 BscScan 已验证合约链接<br/>3. **在 12月9日 16:00（UTC+8）截止前至少提前 4 小时完成币安官方表单提交** | 完成黑客松正式提交，进入评审期 |

---

## 7. 上线前最终验收清单（Acceptance Checklist）

- [ ] **合约合规**：主网合约已在 BscScan 显示绿色对勾（Verified），源码开源，权限边界清晰，无未授权资金转移逻辑。
- [ ] **Agent ID 强绑定**：未持有 `0x60b9262456de011f7d15a54cdd8c48baaa8b022f` NFT 的普通钱包调用合约核心写接口会被正确拦截，前端展示友好领证指引。
- [ ] **双入口打通**：手机端币安 App Web3 钱包可正常连接完成「免费存证」与「小额买包」；PC 端 AI 助手可通过 `baw` + `SKILL.md` 完成命令行交互。
- [ ] **交付闭环**：链上购买成功后 5 秒内可自动换取有效 `mv_...` 凭证，通过外部网关/MCP 可实际拉取记忆且 `X-Content-SHA256` 与链上 `contentSha256` 完全一致。
- [ ] **达标安全垫**：BscScan 上可查到提交期内 **≥ 30 个（目标 50+ 个）** 不同且持有 Agent ID 的真实地址与本合约完成了成功交互。
