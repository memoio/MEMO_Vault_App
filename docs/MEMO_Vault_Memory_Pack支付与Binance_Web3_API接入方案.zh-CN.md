# MEMO Vault Memory Pack「按 Token 预付授权」与 Binance Web3 API 开发方案

> **文档版本**：v2.0（2026-12-01，按产品反馈收敛定稿）  
> **参考赛事背景**：[Binance Wallet × BNB Chain Agent ID 黑客松公告](https://www.binance.com/zh-CN/support/announcement/detail/95f5dbe0ea674a48a739b59e046648bf)  
> **核心业务原则**：**记忆存入与管理免费，对外导出 Memory Pack 按 Token 收费。**  
> **支付拦截位置**：**在 MEMO Vault 网页端「导出中心 → 通过 MCP 授权（生成 `mv_...` 凭证前）」直接完成平台内支付**；支付成功后再签发 `mv_...` 凭证，后续外部 MCP 客户端（Cursor / Claude Desktop 等）凭 Token 直接无感拉取，无需二次连接钱包。  
> **本期计费模式**：聚焦单一模式 —— **按 Token 数量计费（Pay-per-Token）**（按次与包月留待后续迭代扩展）。

---

## 1. 为什么「在建立 MCP 授权前于平台内支付」是最优解？

结合 MEMO Vault「存入免费、导出收费」的产品定位，把支付卡口放在 **网页端生成 MCP 授权凭证（`POST /api/v1/grants`）之前**，具有四个显著优势：

1. **Token 数量在此时已 100% 精确锁定**：用户在「导出中心」选定项目空间与记忆条目后，服务端预览接口（`POST /api/v1/packs/preview`）已经算出了本次固定 Pack 的精确 `estimated_tokens`（如 `10,212 Tokens`）与 `content_sha256` 指纹，不存在估算偏差。
2. **用户此刻就在我们的网页里，支付链路最短**：无需让外部命令行或桌面客户端去弹钱包，直接在当前「新建授权」弹窗内连接币安 Web3 钱包完成一次签名付款即可。
3. **100% 兼容所有现有 MCP 客户端**：支付完成后签发的 `mv_...` 凭证自带“已付清”标记。用户把凭证贴进 Claude Desktop、Cursor 或任何标准 MCP 客户端时，直接秒级拉取 Memory Pack，**不会多出任何打断对话的额外支付步骤**。
4. **防白嫖与防漏单**：未完成链上支付前，系统不生成 `mv_...` 外部访问凭证；一旦支付成功，账单与链上交易哈希（`tx_hash`）立即记入「调用计费」页面，全程可追溯。

---

## 2. 技术选型：如何使用 Binance Web3 API 与链上身份？

围绕币安 Web3 开发者平台（`https://web3.binance.com/zh-CN/dev-docs`，接口网关 `https://web3.binance.com/build`）与黑客松要求，我们在平台支付环节组合使用以下三项官方能力：

### 2.1 Binance Web3 Wallet API（资产余额预检）
- **作用**：用户在网页连接币安 Web3 钱包（浏览器插件或手机币安 App 扫码 WalletConnect）后，后端调用币安 **Wallet API（`Get Token Balances by Address`）** 查询该地址在 **BNB Smart Chain（`chainId: 56`）** 上的实时 `USDC` / `USDT` / `BNB` 余额。
- **前端体验**：在支付按钮上方直接展示 `当前钱包余额：12.50 USDC`，若余额不足则提前友好提示（可选调用币安 **Trading Quote API** 提示将 BNB 闪兑为 USDC）。

### 2.2 Binance Web3 B402 Payments V2 API（免 Gas 费按 Token 精确收款）
币安官方的 **B402 API**（`/papi/v2/b402/*`）允许用户在网页钱包里只做一次 **EIP-712 离线授权签名（0 Gas 费，无需消耗 BNB）**，由币安官方中继器在 BNB Chain 上把精确数量的 `USDC` 直接转入我们的平台收款钱包：

| 官方接口路径（Base: `https://web3.binance.com/build`） | 方法 | 在本流程中的具体用途 |
| :--- | :--- | :--- |
| `/papi/v2/b402/supported` | `POST` | 获取项目在 BNB Chain（`eip155:56`）上支持的稳定币合约地址（`USDC`）、转账协议（`eip3009` / `permit2-exact`）与中继器配置，返回给前端组装钱包签名参数。 |
| `/papi/v2/b402/verify` | `POST` | 用户在钱包点确认签名后，后端先调此接口毫秒级核验签名有效性、付款金额是否等于本次 Token 费用、收款人是否为平台钱包地址。 |
| `/papi/v2/b402/settle` | `POST` | 验签通过后立即调用，触发链上免 Gas 真实转账结算，返回 BNB Chain 交易哈希 `{ "success": true, "transaction": "0x..." }`。 |

> **商户接口鉴权头**：服务端调用上述接口时，通过商户密钥生成标准请求头 `X-OC-APIKEY`、`X-OC-TIMESTAMP`（UTC 毫秒 ISO 时间）、`X-OC-SIGN`（请求签名）与 `X-OC-RECV-WINDOW`。

### 2.3 Agent ID 链上验证 + 黑客松参赛合约协同
为了同时满足黑客松公告中 **「必须部署开源自有 BNB Chain 智能合约，且有 ≥ 30 个持有 Agent ID（`.ai`）的钱包地址与参赛合约交互」** 的硬性评奖条件，我们在支付层提供两个无缝衔接的细节：
1. **Agent ID 持仓核验**：读取 BNB Chain 官方 Agent ID 合约（`0x60b9262456de011f7d15a54cdd8c48baaa8b022f`）的 `balanceOf(wallet_address)`。持有 `.ai` 身份的用户点亮认证标识（可配置享 **Agent ID 专属折扣，如 8 折**）。
2. **参赛合约记账通道（`MemoVaultPackPay.sol`）**：除 B402 免 Gas 签名外，同时部署一个极简开源的 BNB Chain 收款存证合约 `MemoVaultPackPay.sol`（内置 `onlyAgentID` 校验，接收按 Token 折算的 `USDC/BNB` 并当场转入平台收款地址、在链上刻下 `PackPaid(payer, draftId, tokens, amount, packSha256)` 事件）。参赛期间引导持有 Agent ID 的用户走合约支付（或 B402 结算后一键登记链上收据），即可 **100% 稳拿 30+ 独立 Agent ID 链上合约交互指标**！

---

## 3. 按 Token 收费计算规则与端到端交互流程

### 3.1 计费公式（单一定价模型）
延续当前已上线的「调用计费」参数配置：
- **计费单价**：环境变量 `MEMO_VAULT_MCP_PRICE_PER_1K_TOKENS`（默认 **`0.002 USDC / 1,000 Tokens`**）；
- **最低起付门槛**：为避免链上出现 `0.000001 USDC` 极端粉尘金额，设置单笔最低收费 **`0.001 USDC`**（可配置）；
- **计算公式**：
  $$\text{应付金额 (USDC)} = \max\left(0.001,\ \text{round}\left(\frac{\text{estimated\_tokens}}{1000} \times \text{unit\_price\_per\_1k},\ 6\right)\right)$$
  *(示例：导出 18 条记忆，共 `10,212 Tokens`，单价 `0.002 USDC / 1K`，应付金额 = **`0.020424 USDC`**。)*

### 3.2 用户完整操作时序图（全流程在 MEMO Vault 网页内闭环）

```mermaid
sequenceDiagram
    participant U as 用户 + 币安 Web3 钱包
    participant UI as MEMO Vault 前端 (导出中心 / 授权与MCP)
    participant BE as Vault 管理后端 (8765)
    participant BAPI as Binance Web3 API (Wallet + B402)
    participant GW as Vault 外部网关 (8766)
    participant MCP as 外部 MCP 客户端 (Cursor / Claude)

    U->>UI: 1. 在「导出中心」勾选记忆 -> 点击「通过 MCP 授权」
    UI->>BE: 2. POST /api/v1/grants/pack-drafts (锁定快照，算出如 10,212 Tokens)
    BE-->>UI: 3. 返回 draft_id + estimated_tokens + 应付金额 0.020424 USDC
    UI->>U: 4. 弹出「新建授权 & 按 Token 支付」窗口，展示费用明细
    U->>UI: 5. 点击「连接币安钱包并支付」
    UI->>BE: 6. POST /api/v1/billing/pay/prepare { draft_id, payer_address }
    BE->>BAPI: 7. 查 Wallet USDC 余额 + 查 Agent ID + 获取 B402 签名挑战参数
    BE-->>UI: 8. 返回待签名结构 (EIP-712 / 合约交易参数)
    U->>UI: 9. 在币安钱包弹窗确认签名支付 0.020424 USDC
    UI->>BE: 10. POST /api/v1/grants (携带表单信息 + draft_id + payment_payload)
    BE->>BAPI: 11. 调 /papi/v2/b402/verify & /settle 完成链上扣款，拿到 tx_hash
    BE->>BE: 12. 原子落库：① 生成 mv_... 授权凭证；② 在 mcp_export_billing 记入已付账单 (含 tx_hash)
    BE-->>UI: 13. 展示生成的 mv_... 凭证与链上交易回执链接
    MCP->>GW: 14. 外部 MCP 客户端携带 mv_... 调用 read_memory_pack
    GW->>GW: 15. 校验凭证有效且已付款 -> 直接放行交付，更新账单导出时间与状态为「已导出」
    GW-->>MCP: 16. 秒级返回 Memory Pack 内容
```

---

## 4. 在现有 EverOS 代码库上的具体改造清单

我们在刚刚完成的「邮箱登录 + 调用计费」代码基础上做增量扩展，改动边界非常清晰：

### 4.1 数据库表扩展（`src/everos/infra/memo_vault_gateway.py`）
1. **在 `gateway_pack_drafts` 草稿表补充金额锁定字段**：
   - `estimated_tokens INTEGER NOT NULL DEFAULT 0`
   - `amount_usdc REAL NOT NULL DEFAULT 0.0`
2. **在现有 `mcp_export_billing` 表补充链上支付凭证字段**（通过 `ALTER TABLE ... ADD COLUMN` 平滑迁移）：
   - `payment_status TEXT NOT NULL DEFAULT 'paid'`（`paid` 已支付待拉取 | `delivered` 已支付且已通过 MCP 导出）
   - `payer_wallet TEXT NOT NULL DEFAULT ''`（付款钱包 `0x...` 地址）
   - `agent_id_name TEXT NOT NULL DEFAULT ''`（若持有 `.ai` Agent ID 则记录展示）
   - `tx_hash TEXT NOT NULL DEFAULT ''`（BNB Chain 真实交易哈希）
   - `paid_at TEXT`、`delivered_at TEXT`

> **体验亮点**：用户在网页付完款创建授权的那一秒，「调用计费」页面**立刻就能看到这笔账单**（状态显示 `已支付 · 待导出`，附带 `TxHash` 链接）；等他在 Cursor/Claude 里用 MCP 真正拉取数据后，该条记录状态自动变为 `已导出`（不会重复扣费、也不会重复生成两条账单！）。

### 4.2 后端接口开发（`/root/EverOS`）
1. **新增 `src/everos/entrypoints/memo_vault/binance_web3_client.py`**：
   - 封装 `X-OC-APIKEY` / `X-OC-TIMESTAMP` / `X-OC-SIGN` 签名逻辑；
   - 对接 Binance Web3 `Wallet Balance API` 与 `B402 supported / verify / settle` 接口；
   - 对接 BNB Chain Agent ID 合约（`0x60b9262456de011f7d15a54cdd8c48baaa8b022f`）持仓查询；
   - **内置本地开发沙盒开关（`MEMO_VAULT_PAYMENT_SANDBOX=1`）**：在还没有填入正式币安商户密钥时，支持模拟钱包签名结算流程，方便前后端随时独立开发与自动化测试。
2. **新增支付准备接口（`src/everos/entrypoints/memo_vault/routes/billing.py`）**：
   - `GET /api/v1/billing/wallet-Check?address=0x...`：返回该地址在 BSC 上的 `USDC` 余额与 `.ai` Agent ID 持仓状态；
   - `POST /api/v1/billing/pay/prepare`：传入 `draft_id` 与 `payer_address`，返回精确应付金额（`estimated_tokens`、`unit_price_per_1k`、`amount_usdc`）及前端钱包待签名的 EIP-712 / 合约交易载荷。
3. **改造授权创建接口（`src/everos/entrypoints/memo_vault/routes/grants.py`）**：
   - 当 `mode == "approved_pack"`（即导出固定 Memory Pack）且开启收费开关时，要求请求体附带 `payment_payload`（或链上 `tx_hash`）；
   - 先调用 `binance_web3_client` 完成链上结算验真（幂等防重放），确认收款成功后再调用 `grant_service.create_grant(...)` 签发 `mv_...` 凭证，并同步在 `mcp_export_billing` 插入一条 `paid` 记录；
   - 当后续 `8766` 网关执行 `admit()` 交付该 `grant_id` 时，直接将该笔账单更新为 `delivered` 并记录导出完成时间。

### 4.3 前端界面改造（`apps/memo-vault-ui`）
1. **「授权与 MCP」新建授权弹窗（`AuthorizationMcpPage.tsx`）**：
   - 当载入固定 Pack 草稿（`form.mode === 'approved_pack'`）时，在弹窗中部新增一块简洁清爽的 **「按 Token 计费结算卡」**：
     - 展示：`计费明细：10,212 Tokens × 0.002 USDC / 1K = 0.020424 USDC`；
     - 展示钱包连接状态：未连接时显示「连接币安 Web3 钱包」，连接后显示缩略地址、`USDC` 余额及 `.ai` 徽章；
     - 底部主按钮变为 **「支付 0.020424 USDC 并创建授权」**（钱包签名确认 $\rightarrow$ 后端结算成功 $\rightarrow$ 直接弹出生成的 `mv_...` 凭证！）。
2. **「调用计费」页面（`BillingPage.tsx`）**：
   - 在表格中展示支付状态徽章（`已支付 · 待导出` / `已导出`）以及可点击跳转 `BscScan` 的缩略链上交易哈希 `0x...`。

---

## 5. 开发实施步骤与验收标准

### 5.1 分步开发计划（预计 1.5 ~ 2 天完成）
- **Step 1（半天）**：编写 `binance_web3_client.py`（含正式 Binance Web3 API 签名调用与 `SANDBOX` 本地联调模式）及可选轻量收款存证合约 `MemoVaultPackPay.sol`。
- **Step 2（半天）**：升级 `memo_vault_gateway.py` 数据库字段、`billing.py` 算价与准备接口、`grants.py` 付款核验后发证逻辑，补齐后端单元测试。
- **Step 3（半天）**：在 `AuthorizationMcpPage.tsx` 的新建授权弹窗接入钱包连接与「支付并创建授权」交互，在 `BillingPage.tsx` 增加交易哈希与导出状态展示。
- **Step 4（半天）**：填入真实收款地址与 Binance Web3 API Key（或部署主网合约），使用真实币安 Web3 钱包走通 1 笔小额 `USDC` 支付并验证 MCP 导出。

### 5.2 验收标准
- [ ] 在「导出中心」选择记忆点击「通过 MCP 授权」后，新建授权弹窗准确显示本次 Token 数量与应付 `USDC` 金额；
- [ ] 未完成钱包支付签名时，无法绕过后端直接调用 `POST /api/v1/grants` 获取 `mv_...` 凭证；
- [ ] 币安钱包确认支付后，自动签发 `mv_...` 凭证，「调用计费」页立即出现含 `TxHash` 的付费记录；
- [ ] 使用该 `mv_...` 凭证通过 MCP 导出 Memory Pack 时无需任何二次付款操作，直接拉取成功并将账单状态更新为「已导出」。
