# MEMO Vault 支付功能实现架构与全链路 API 详细说明

> **更新时间**：2026-12-01  
> **适用仓库**：`/root/EverOS`（后端 `src/everos/` + 前端 `apps/memo-vault-ui/`）  
> **参考赛事背景**：[Binance Wallet × BNB Chain Agent ID 黑客松公告](https://www.binance.com/zh-CN/support/announcement/detail/95f5dbe0ea674a48a739b59e046648bf)  
> **文档定位**：本文档对应**当前代码库已落地实现的真实代码架构**，方便后续开发、联调、切换通道或二次改造时直接对照查阅。

---

## 一、比赛官方 API 与链上能力接入总览

在当前已实现的支付模块（核心位于 `src/everos/entrypoints/memo_vault/binance_web3_client.py` 与 `routes/billing.py`）中，系统共集成了 **4 类官方接口 / 链上协议**：

| 序号 | 比赛官方能力 / 接口 | 具体 Endpoint / 合约地址 | 当前启用状态 | 在系统中的具体作用 |
| :---: | :--- | :--- | :--- | :--- |
| **1** | **Binance Web3 Wallet API**<br>（官方钱包资产查询） | `POST https://web3.binance.com/build/api/v1/wallet/token/balance`<br>鉴权头：`X-OC-APIKEY`、`X-OC-TIMESTAMP`、`X-OC-SIGN`（HMAC-SHA256 Base64）、`X-OC-RECV-WINDOW` | **已启用生效** | 用户连接浏览器 Web3 钱包时，查询该地址在 BNB Smart Chain（`binanceChainId: "56"`）上的实时 `USDC` 余额，余额不足时提前拦截提示。 |
| **2** | **BNB Chain Agent ID 身份核验**<br>（赛事核心 `.ai` 身份合约） | BNB Smart Chain 官方合约：<br>`0x60b9262456de011f7d15a54cdd8c48baaa8b022f`<br>方法：ERC-721 `balanceOf(address)`（选择器 `0x70a08231`） | **已启用生效** | **无论手机扫码付款还是浏览器插件付款**，后端解析出付款人钱包地址后均会链上查询其是否持有 `.ai` Agent ID（链上唯一身份认证），并在授权与账单中记录 `Verified .ai Holder` 标识。 |
| **3** | **BNB Smart Chain 链上 USDC 查账**<br>（BSC JSON-RPC 事件与回执核验） | 官方 Binance-Peg USDC 合约（18 位精度）：<br>`0x8AC76a51cc950d9822D68b83fE1Ad97B32Cd580d`<br>RPC 方法：`eth_blockNumber`、`eth_getLogs`、`eth_getTransactionReceipt` | **已启用生效**<br>（当前主力结算通道） | 无需等待 B402 商务白名单审核即可完成真链收款：前端展示收款二维码，后端每 3 秒扫描收款地址的 `Transfer` 入账事件，自动匹配精确金额并完成防重放核销。 |
| **4** | **Binance Web3 B402 Payments V2 API**<br>（官方免 Gas 离线签名代扣） | `POST https://web3.binance.com/build/papi/v2/b402/verify`<br>`POST https://web3.binance.com/build/papi/v2/b402/settle`<br>鉴权头：同第 1 项商户签名头 | **代码已完整封装**<br>（由 `.env` 开关控制） | 代码已在 `BinanceWeb3PaymentClient.verify_and_settle()` 中完整实现。因当前 API Key 尚未开通需人工审批的 B402 权限（`MEMO_VAULT_ENABLE_B402=0`），默认走第 3 项直连结算；未来权限获批后将环境变量改为 `1` 即可零代码切换。 |

---

## 二、核心架构设计思路

### 2.1 为什么把支付卡口放在「网页端生成 MCP 授权凭证之前」？
1. **Token 数量已 100% 锁定**：用户在「导出中心」选定项目空间与记忆条目后，预览接口已精确计算出本次 Memory Pack 的 `estimated_tokens` 与 `content_sha256`，按 Token 计费无估算误差。
2. **外部 MCP 客户端完全无感**：外部客户端（Cursor、Claude Desktop 等）通过标准 MCP 协议调用工具，无法优雅弹出支付窗口。在 MEMO Vault 网页端先完成支付、再签发已付清的 `mv_...` 凭证，外部客户端拉取时秒级放行，不打断对话体验。
3. **未付不发证，账单可追溯**：未完成支付结算前，`POST /api/v1/grants` 返回 `HTTP 402 Payment Required` 拒绝签发凭证；支付核销与发证在同一闭环内记入「调用计费」页面，附带真实 BscScan 交易哈希链接。

### 2.2 三通道自适应收银台（契合纯邮箱登录体系）
由于 MEMO Vault 采用**纯邮箱 + 密码注册登录**，桌面浏览器未必安装 Web3 钱包扩展，因此「新建授权」弹窗设计了三套无缝兼容的支付方式：
- **通道 A（默认主推）：收款二维码 + 手机币安 App 扫码转账自动查账**
  - 二维码直接编码平台收款 `0x...` 地址（兼容币安 Web3 钱包与币安交易所提现扫码）；
  - 后端为并发待付订单自动分配 **6 位小数唯一金额**（如 `0.001`、`0.001001` USDC），每 3 秒扫描链上 `Transfer` 日志自动对账解锁；
  - 同时提供**手动粘贴交易哈希（`TxHash`）** 立即核验的兜底入口。
- **通道 B（备选）：连接浏览器 Web3 钱包插件直接支付**
  - 支持币安浏览器插件钱包（`window.BinanceChain`）或 MetaMask（`window.ethereum`），调用 Wallet API 查余额后直接发起 BSC `USDC` 转账或 B402 签名。
- **通道 C（开发/单测）：本地沙盒模拟模式（`MEMO_VAULT_PAYMENT_SANDBOX=1`）**
  - 无需消耗真实代币，支持一键模拟手机扫码到账或沙盒钱包签名，走完完全一致的订单与计费状态机。

---

## 三、端到端完整流程与各环节 API 详解

### 3.1 全链路交互时序图

```mermaid
sequenceDiagram
    participant User as 用户 (网页 + 手机币安 App)
    participant UI as 前端 memo-vault-ui (5173)
    participant OwnerBE as Vault 管理后端 (8765)
    participant Binance as Binance Web3 API & BSC 节点
    participant ExtGW as Vault 外部网关 (8766)
    participant MCP as 外部 MCP 客户端 (Cursor/Claude)

    User->>UI: 环节1：导出中心勾选记忆，点击「通过 MCP 授权」
    UI->>OwnerBE: POST /api/v1/packs/preview & POST /api/v1/grants/pack-drafts
    OwnerBE-->>UI: 返回 draft_id、精确 estimated_tokens、应付 USDC 金额

    UI->>OwnerBE: 环节2：弹窗自动请求 POST /api/v1/billing/pay/prepare-qr
    OwnerBE->>Binance: JSON-RPC eth_blockNumber (记录起始区块高度)
    OwnerBE-->>UI: 返回唯一防撞单金额 + 收款地址矢量 SVG 二维码

    User->>Binance: 环节3A (主通道)：手机币安 App 扫码发送精确 USDC (BEP20)
    loop 每 3.2 秒自动轮询
        UI->>OwnerBE: POST /api/v1/billing/pay/check-qr { order_id }
        OwnerBE->>Binance: JSON-RPC eth_getLogs (扫描 USDC 合约 Transfer 入账事件)
        OwnerBE->>Binance: JSON-RPC eth_call -> Agent ID 合约 balanceOf(payer)
    end
    OwnerBE-->>UI: 匹配成功！订单标记 settled，返回 tx_hash 与 Agent ID 标签

    User->>UI: 环节4：点击「已收款 · 立即生成授权凭证」
    UI->>OwnerBE: POST /api/v1/grants { draft_id, payment_order_id, ... }
    OwnerBE-->>UI: 原子签发 mv_... 凭证 + 写入「调用计费」账单 (状态: paid)

    MCP->>ExtGW: 环节5：携带 Bearer mv_... 调用 POST /api/v1/external/packs/{id}/deliver
    ExtGW-->>MCP: 校验凭证放行返回记忆包，并将账单状态更新为 delivered (已交付)
```

---

### 3.2 逐环节流程与 API 明细

#### 环节 1：导出中心锁定快照与计算按 Token 费用
- **涉及代码**：
  - 前端：`apps/memo-vault-ui/src/App.tsx`、`gatewayApi.ts`
  - 后端：`src/everos/entrypoints/memo_vault/routes/exports.py`、`routes/grants.py`（`pack_draft`）
- **调用的内部接口**：
  1. `POST /api/v1/packs/preview`：组装所选项目空间的记忆，计算精确 `estimated_tokens` 与 `preview_sha256`。
  2. `POST /api/v1/grants/pack-drafts`：冻结生成有效期 **2 小时** 的一次性 `draft_id`，并按公式计算应付 `USDC`：
     $$\text{amount\_usdc} = \max\left(\text{min\_fee},\ \text{round}\left(\frac{\text{estimated\_tokens}}{1000} \times \text{unit\_price\_per\_1k},\ 6\right)\right)$$
     （默认单价 `0.002 USDC / 1K Tokens`，最低门槛 `0.001 USDC`）。
- **外部 API 调用**：无。

---

#### 环节 2：打开「新建授权」弹窗，生成防撞单收款码订单
- **涉及代码**：
  - 前端：`apps/memo-vault-ui/src/AuthorizationMcpPage.tsx`、`billingApi.ts`（`prepareQrPayment`）
  - 后端：`src/everos/entrypoints/memo_vault/routes/billing.py`（`prepare_qr_pack_payment`）、`qr_svg.py`（`generate_qr_svg_data_url`）
- **调用的内部接口**：
  - `POST /api/v1/billing/pay/prepare-qr`
  - 请求体：`{ "draft_id": "<32位草稿ID>" }`
  - 响应字段：`order_id`、`payee_address`、`network`、`amount_usdc`、`currency`、`qr_svg_data_url`、`status`、`sandbox_mode`。
- **内部逻辑与外部 API 调用**：
  1. **幂等复用**：若该 `draft_id` 已有未过期且处于 `pending` 或 `settled` 的扫码订单，直接复用原订单与原金额，避免刷新页面导致金额跳变。
  2. **防撞单尾数分配**（`BinanceWeb3PaymentClient.allocate_unique_qr_amount`）：查询最近 2 小时所有 `pending` 订单占用的金额集合；若基础金额（如 `0.001`）已被占用，自动递增 `0.000001 USDC` 直至唯一。
  3. **调用链上 RPC `eth_blockNumber`**：记录订单创建时的 BNB Smart Chain 最新区块号 `start_block`（内置 `bsc-dataseed.binance.org`、`bsc-rpc.publicnode.com`、`1rpc.io/bnb` 多节点自动容灾）。
  4. **纯 Python 生成 SVG 二维码**（`qr_svg.py`）：按 ISO/IEC 18004 标准生成 Version 4-L（33×33）二维码 Data URL。

---

#### 环节 3A（主通道）：手机币安扫码转账 & 自动查账核销
- **涉及代码**：
  - 前端：`AuthorizationMcpPage.tsx`（3.2 秒 `setInterval` 自动轮询 + 手动查账按钮 + 手动 `TxHash` 输入框）
  - 后端：`routes/billing.py`（`check_qr_pack_payment`）、`binance_web3_client.py`（`scan_incoming_usdc_transfer`、`verify_tx_hash_to_payee`、`resolve_agent_id_label`）
- **调用的内部接口**：
  - `POST /api/v1/billing/pay/check-qr`
  - 请求体：`{ "order_id": "ord_...", "tx_hash"?: "0x...", "simulate_sandbox"?: false }`
- **调用的外部 / 比赛链上 API**：
  1. **自动扫描模式 —— BSC JSON-RPC `eth_getLogs`**：
     - 查询区间：`fromBlock = hex(max(0, start_block - 5, latest_block - 600))` 至 `"latest"`；
     - 目标合约：`0x8AC76a51cc950d9822D68b83fE1Ad97B32Cd580d`（BSC 官方 `USDC`）；
     - 过滤 `topics`：`[ERC20_TRANSFER_TOPIC, null, padded_payee_address]`；
     - 匹配条件：将日志 `data` 十六进制金额除以 $10^{18}$ 转为 `USDC`，与订单 `amount_usdc` 精确匹配（误差 $\le 5 \times 10^{-7}$），且 `transactionHash` 未被数据库其他已结算订单认领过（`is_tx_hash_claimed` 防重放）。
  2. **手动哈希兜底模式 —— BSC JSON-RPC `eth_getTransactionReceipt`**：
     - 当用户手动粘贴 `0x...` 交易哈希时，直接拉取该交易回执，校验 `status == "0x1"` 且包含转入平台收款地址 $\ge \text{amount\_usdc}$ 的 `USDC` `Transfer` 日志。
  3. **赛事身份识别 —— BNB Chain Agent ID 合约 `eth_call`**：
     - 从匹配的 `Transfer` 日志 `topics[1]` 提取付款钱包地址 `payer_wallet`；
     - 向 Agent ID 合约 `0x60b9262456de011f7d15a54cdd8c48baaa8b022f` 发送 `eth_call`（`0x70a08231` + 32 字节地址）；
     - 若持仓余额 $> 0$，记录 `agent_id_name = "Verified .ai Holder"`。
- **结算动作**：调用 `repo.settle_qr_payment_order()` 在 SQLite 事务中防重校验并将订单更新为 `status = 'settled'`。

---

#### 环节 3B（备选通道）：连接浏览器 Web3 钱包插件直接支付
- **涉及代码**：
  - 前端：`AuthorizationMcpPage.tsx`（`connectInjectedWallet`、`submit`）
  - 后端：`routes/billing.py`（`get_wallet_status`、`prepare_pack_payment`、`settle_pack_payment`）、`binance_web3_client.py`
- **调用的内部与官方 API**：
  1. **查询钱包资产与身份**：`GET /api/v1/billing/wallet-status?address=0x...`
     - 后端携带商户 HMAC-SHA256 签名头调用 **Binance Web3 Wallet API**：`POST https://web3.binance.com/build/api/v1/wallet/token/balance`（异常时自动回退至 BSC RPC `USDC.balanceOf`）；
     - 同时调用 `eth_call` 查询 **Agent ID 合约**持仓。
  2. **创建插件支付单**：`POST /api/v1/billing/pay/prepare`（传入 `draft_id` 与 `payer_address`）
     - 返回 ERC-20 `transfer(payee, weiAmount)` 编码数据 `erc20TransferTx` 以及 B402 `accepts` 载荷。
  3. **执行链上结算**：`POST /api/v1/billing/pay/settle`
     - 当 `MEMO_VAULT_ENABLE_B402=0`：浏览器钱包通过 `eth_sendTransaction` 发出 BSC `USDC` 转账，后端通过 `eth_getTransactionReceipt` 核验回执；
     - 当 `MEMO_VAULT_ENABLE_B402=1`：浏览器钱包仅做离线签名，后端调用 **Binance Web3 B402 API** 的 `/build/papi/v2/b402/verify` 与 `/build/papi/v2/b402/settle` 完成免 Gas 代扣。

---

#### 环节 4：签发 `mv_...` MCP 授权凭证 & 写入预付账单
- **涉及代码**：`src/everos/entrypoints/memo_vault/routes/grants.py`（`create_grant`）、`src/everos/infra/memo_vault_gateway.py`（`record_prepaid_grant_billing`）
- **调用的内部接口**：
  - `POST /api/v1/grants`（请求体包含授权表单、`draft_id` 与已结算的 `payment_order_id`）
- **安全与事务逻辑**：
  1. 校验 `payment_order_id` 对应的订单必须属于同一 `draft_id` 且状态为 `settled`；否则返回 `402 PAYMENT_REQUIRED` / `PAYMENT_NOT_SETTLED`。
  2. 签发 `mv_...` 凭证（AES-GCM 加密保存以便有效期内查看），销毁一次性 `draft_id`。
  3. 将订单状态由 `settled` 置为 `bound`（永久绑定该 `grant_id`，不可二次使用），并立即在 `mcp_export_billing` 表插入一条 **`payment_status = 'paid'`（已预付 · 待拉取）** 的账单记录。

---

#### 环节 5 & 6：外部 MCP 拉取交付 &「调用计费」页面展示
- **涉及代码**：
  - 交付网关：`src/everos/service/memo_vault_gateway.py`、`entrypoints/memo_vault/external_app.py`
  - 计费展示：`apps/memo-vault-ui/src/BillingPage.tsx`、`routes/billing.py`（`list_mcp_export_billing`）
- **调用的接口**：
  1. **外部网关拉取**：MCP 客户端携带 `Authorization: Bearer mv_...` 调用 `POST /api/v1/external/packs/{pack_id}/deliver`。网关在同一事务内将 `mcp_export_billing` 中对应的 `paid` 记录更新为 **`delivered`（已交付）**，补齐实际交付字节数 `byte_size` 与交付时间 `delivered_at`，不会重复扣费或新增重复账单。
  2. **计费列表查询**：`GET /api/v1/billing/mcp-exports`（支持 `project_id` + `include_subprojects` 层级空间筛选、`start_date`/`end_date` 日期筛选、`q` 授权对象搜索及分页），前端展示汇总指标及跳转 `https://bscscan.com/tx/{tx_hash}` 的链上回执外链。

---

## 四、数据库表与状态流转速查

SQLite 数据库路径默认位于 `/root/EverOS/.memo-vault/vault.sqlite3`（定义于 `src/everos/infra/memo_vault_gateway.py`）：

### 4.1 支付订单表 `pack_payment_orders`
- **关键字段**：`id` (`ord_...`)、`draft_id`、`payer_wallet`、`agent_id_name`、`estimated_tokens`、`amount_usdc`、`is_sandbox`、`status`、`tx_hash`、`grant_id`、`start_block`、`created_at`、`settled_at`。
- **状态机**：
  - `pending`（待支付：刚生成收款码或待钱包签名）
  - $\rightarrow$ `settled`（已核销：链上检测到精确到账或验签成功，等待生成授权凭证）
  - $\rightarrow$ `bound`（已绑定消费：已签发 `mv_...` 凭证，不可重用）

### 4.2 调用计费账单表 `mcp_export_billing`
- **关键字段**：`id`、`grant_id`、`grant_subject`、`project_ids_json`、`project_names_json`、`estimated_tokens`、`unit_price_per_1k`、`cost_amount`、`currency`、`payment_status`、`payer_wallet`、`agent_id_name`、`tx_hash`、`is_sandbox`、`delivered_at`、`created_at`。
- **状态机**：
  - `paid`（已预付 · 待拉取：网页端刚付款并生成凭证，外部 MCP 客户端尚未拉取）
  - $\rightarrow$ `delivered`（已交付：外部 MCP 客户端已成功拉取该 Memory Pack）

---

## 五、核心代码文件索引与配置参数说明

### 5.1 代码文件地图

| 模块职责 | 文件路径 |
| :--- | :--- |
| Binance Web3 API、BSC 查账、Agent ID 查询客户端 | `src/everos/entrypoints/memo_vault/binance_web3_client.py` |
| 零依赖 ISO QR 二维码 SVG 生成器 | `src/everos/entrypoints/memo_vault/qr_svg.py` |
| 支付准备/查账/结算与计费分页路由 | `src/everos/entrypoints/memo_vault/routes/billing.py` |
| 授权草稿计价与发证前支付强制拦截 | `src/everos/entrypoints/memo_vault/routes/grants.py` |
| SQLite 订单表、计费表与事务状态流转 | `src/everos/infra/memo_vault_gateway.py` |
| 外部 MCP 交付时更新账单为 `delivered` | `src/everos/service/memo_vault_gateway.py` |
| 前端新建授权弹窗（收款码 + 3 秒自动查账 + 插件钱包） | `apps/memo-vault-ui/src/AuthorizationMcpPage.tsx` |
| 前端支付与计费 API 封装 | `apps/memo-vault-ui/src/billingApi.ts` |
| 前端「调用计费」页面 | `apps/memo-vault-ui/src/BillingPage.tsx` |
| 支付、防撞单、防重放与层级计费单元测试 | `tests/unit/test_entrypoints/test_memo_vault_billing.py` |

### 5.2 `.env` 环境变量速查（`/root/EverOS/.env`）

| 环境变量名 | 默认值 / 示例 | 作用说明 |
| :--- | :--- | :--- |
| `MEMO_VAULT_REQUIRE_PACK_PAYMENT` | `1` | 是否在创建固定 Memory Pack 授权前强制要求支付（`1` 开启，`0` 关闭） |
| `MEMO_VAULT_PAYMENT_SANDBOX` | `0`（真链）/ `1`（沙盒） | `1` 为本地免扣真币沙盒模式；`0` 为连接真实 BNB Smart Chain 查账收款 |
| `MEMO_VAULT_PAYEE_ADDRESS` | `0x5aea...` | 平台接收 `USDC` 的 BNB Smart Chain 钱包地址（二维码编码该地址） |
| `MEMO_VAULT_BINANCE_API_KEY` | `BX-...` | 币安 Web3 开发者平台申请的 API Key（用于 Wallet API 与后续 B402） |
| `MEMO_VAULT_BINANCE_SECRET_KEY` | `<保密>` | 对应的 API 私钥（仅服务端签名使用，切勿提交 Git） |
| `MEMO_VAULT_ENABLE_B402` | `0` | B402 商户权限未获批前保持 `0`；获批后改为 `1` 即可启用 B402 免 Gas 结算 |
| `MEMO_VAULT_BSC_RPC_URL` | `https://bsc-dataseed.binance.org` | BNB Smart Chain 主 RPC 节点地址（客户端已内置多公共节点自动故障转移） |
| `MEMO_VAULT_MCP_PRICE_PER_1K_TOKENS` | `0.002` | 每 1,000 Tokens 收取的 `USDC` 单价 |
| `MEMO_VAULT_MCP_MIN_FEE_USDC` | `0.001` | 单次 Memory Pack 导出的最低起付金额（`USDC`） |
| `MEMO_VAULT_BILLING_CURRENCY` | `USDC` | 计费显示币种标识 |

---

## 六、常见后续修改指引

1. **想切回本地免扣费调试**：将 `/root/EverOS/.env` 中的 `MEMO_VAULT_PAYMENT_SANDBOX=1` 保存并重启 `vault-serve`，弹窗即可一键点击「模拟手机扫码付款成功（沙盒）」。
2. **想调整收费单价或最低金额**：直接修改 `.env` 中的 `MEMO_VAULT_MCP_PRICE_PER_1K_TOKENS`（如改为 `0.005`）和 `MEMO_VAULT_MCP_MIN_FEE_USDC`，无需重新编译前端。
3. **B402 支付权限审核通过后如何启用**：将 `.env` 中的 `MEMO_VAULT_ENABLE_B402=1` 开启，浏览器插件连接钱包支付即自动切换为 `/build/papi/v2/b402/verify` + `/settle` 零 Gas 签名代扣。
4. **若后续冲刺黑客松「自有开源合约交互数」指标**：当前转账交互的是 BSC 官方 `USDC` 合约；后续如需统计自有合约交互地址数，可部署极简开源收款转发合约 `MemoVaultPackPay.sol`，并将 `binance_web3_client.py` 中插件交易目标或事件监听地址指向该合约即可平滑升级。
