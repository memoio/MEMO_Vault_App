# MEMO Vault Agent ID 注册收费实施方案

> 待审核。正式认证和注册收费合约在审核后实现。关联方案见 [Memory Pack 支付合约](2026-12-02-memo-vault-payment-contract.zh-CN.md)。

## 范围和定价

- 新增独立的 `MemoVaultRegistration` 合约，向首次使用 Agent ID 创建 MEMO Vault 账户的钱包收取一次注册费。主网价按产品最新要求为 **0.0001 USDT**（BSC USDT 最小单位为 `100000000000000`）。本地临时价单独配置，默认同为 **0.0001 USDT**。生产值由合约构造参数固定。Memory Pack 服务费按其独立方案执行。
- 已注册用户再次进入 Vault 时，验证钱包签名和 Agent ID 后登录。按一次性注册费设计，后续登录不收费。Vault 的付费注册和币安 App 领取 Agent ID 是两项操作。
- 保留邮箱密码注册与登录。“邮箱登录”入口改为“登录”。“邮箱注册”保留。在同一界面提供 Agent ID 入口，按钱包校验结果展示首次注册或返回登录状态。
- 注册费只开通 Vault 账户。Memory Pack 服务费仍由 `MemoVaultPayment` 合约处理。两个合约分别部署到 BSC 主网 Chain ID 56，分别在 BscScan 验证和公开源码、披露管理员与订单签名权限。链上的注册事件只包含钱包、随机订单号、代币和金额。邮箱、密码、会话、记忆和 MCP Token 留在 Vault。

## 当前入口和免钱包路径

登录页接受名称和带 .ai 后缀的格式，经 `POST /api/v1/auth/agent-id/lookup` 查询 SPACE ID 的公开名称记录，再在 BSC 读取官方 Agent ID 合约持有量。接口只返回名称与存在状态，无需币安开发者密钥。查询结果用于注册预检。正式登录需要凭证，公开的 .ai 名称本身无法证明用户控制该名称或账户。现有 Vault 的 owner 会话可访问实例级数据，不能向只填名称的人签发会话。

当前本地注册入口已接通 `POST /api/v1/auth/agent-id/register`。服务端再次预检，将标准化 Agent ID、scrypt 密码哈希和 `pending_payment` 状态保存于 `vault_agent_id_registrations`，并返回申请编号。待付款申请不占用名称。接通付款时须由已证明控制该 Agent ID 的钱包明确绑定自己的申请，之后方可激活账户。

若需要免钱包验证的正式登录，待审核后可将 Agent ID 作为现有 Vault 账户的登录别名，由已登录用户绑定，登录时使用该账户的密码。这个别名只代表 Vault 内的账号标识，不能取得已验证的链上 Agent ID 身份或绕过注册付款。链上付费注册需要由实际付款钱包确认。

## 1. 钱包认证和 Vault 会话

- [ ] 核对现有 owner API 和数据存储的身份隔离。现有会话存储和邮箱账户模型见 `src/everos/entrypoints/memo_vault/auth.py`、`storage.py`。Agent ID 身份以 Chain ID 56 和规范化的钱包地址唯一绑定稳定的 Vault 用户 ID，并在会话返回可选邮箱和 Agent ID 展示信息。邮箱已存在的账户只能在其已登录且完成钱包签名后主动绑定。未绑定的新钱包进入独立账户，不能读取现有 Vault 数据。先用不同账号测试项目、记忆、授权和 MCP Token 的隔离，若当前实例是共享数据模型则先补齐隔离再开放注册。
- [ ] 在 `auth.py` 增加 `POST /api/v1/auth/agent-id/challenge` 和 `POST /api/v1/auth/agent-id/verify`。签名挑战绑定站点、用途、Chain ID 56、钱包地址、随机 nonce 和短有效期，服务端核验并原子消费。确认钱包实际支持的签名方式后采用 SIWE 或等价的 EIP-712 挑战。按地址类型核验 EOA 或 ERC-1271 签名。通过官方 Agent ID 合约的 `balanceOf(address)` 校验持有状态。RPC 或签名校验失败时拒绝建立会话。
- [ ] 在 `OwnerSessionGate.tsx` 接通官方钱包签名步骤，复用现有 Cookie、CSRF、Origin 校验和限流。用户已注册且通过挑战时签发会话。首次注册时返回短期注册上下文与付款报价，付款前展示金额、链、目标合约和预计网络费。按赛事红线，钱包登录和确认走币安官方界面及工具。Vault 页面不要求输入配对码，不收集钱包私钥或助记词，也不持有代用户下单的钱包会话。
- [ ] 回归测试覆盖邮箱注册、密码登录、退出与历史会话。新增挑战过期、重放、跨站或跨链、错误签名、无 Agent ID、现有账号登录及隔离测试。

## 2. 注册合约和注册验单

- [ ] 新增 `contracts/src/MemoVaultRegistration.sol`、`contracts/test/MemoVaultRegistration.t.sol` 和独立部署脚本 `contracts/script/DeployMemoVaultRegistration.s.sol`。首版使用不可升级合约，固定收款人、订单签名人、Agent ID 合约、USDT 合约及价格。公开说明能否暂停、升级、提取资产或变更费率，以及订单签名人可签发的范围。
- [ ] `register(order, signature)` 校验签名域、随机订单号、付款地址、金额及过期时间。检查实际付款钱包持有 Agent ID，同一钱包和同一订单都只能成功注册一次。原子划转限额 USDT 至收款地址，并发出 `RegistrationPaid(orderId, payer, token, amount)`。失败时注册状态和余额回滚。
- [ ] 增加 `POST /api/v1/auth/agent-id/registration/complete`，使用仍有效的已验签注册上下文和交易哈希。确认交易成功，事件由指定注册合约发出，事件订单、钱包、代币和金额一致，满足确认要求。用原子操作写入账户绑定与已核销记录，再签发会话。链上已付但页面关闭或服务短暂失败时允许该钱包重新签名恢复注册。服务费事件不能用于注册核销。
- [ ] 本地测试覆盖有效注册、无 Agent ID、冒用付款地址、错误签名或金额、过期、重复与并发注册、冒用另一个合约的回执、已付未完成恢复，以及完成注册后免费再次登录。使用本地链和模拟 USDT 验证余额、事件与会话状态。用户拒绝或付款失败时保持可恢复的未注册状态。

## 3. 两个合约独立部署、验证并验收

| 项目 | 注册收费合约 | Memory Pack 支付合约 |
| --- | --- | --- |
| 收费时点 | 首次开通 Vault Agent ID 账户 | 导出固定 Memory Pack 时 |
| 合约与事件 | `MemoVaultRegistration`、`RegistrationPaid` | `MemoVaultPayment`、`PaymentCompleted` |
| 验收结果 | 注册成功并建立会话，重新登录不产生付款 | 同一授权可重复发起导出，已付订单可重试交付 |

- [ ] 两份合约各自保存部署参数、部署哈希和已验证的 BscScan 链接。公开两份源码和权限说明，确认链 ID、费率、收款地址及部署代码都与预期一致。Vault 分别配置两个地址，分别校验各自事件。
- [ ] 真实验收从币安钱包预览开始。注册及 Memory Pack 付款各自展示金额、目标与费用并获确认后执行。注册优先使用钱包可明确预览的合约调用。若采用 x402，则先证明结算确实执行对应合约逻辑，再配置为该订单的唯一付款路线。
- [ ] 保留注册和服务费各自的 BscScan 链接、真实付款交易哈希与事件。保存注册会话验收结果、已注册用户免费登录结果、邮箱回归结果和 MCP 成功交付结果。公开材料隐藏凭证与记忆正文。

## 审核项

1. 注册费已确定为 0.0001 USDT。确认只在首次注册收取费用。
2. 是否同意独立的注册合约与 Memory Pack 支付合约，分别确定收款和订单签名角色。
3. 是否采用邮箱账户主动绑定钱包的规则，以及是否允许首次链上注册后自动登录。

## 参考

- [币安赛事公告与安全红线](https://www.binance.com/zh-CN/support/announcement/detail/95f5dbe0ea674a48a739b59e046648bf)
- [币安 Agentic Wallet 外部签名与合约调用](https://github.com/binance/binance-skills-hub/blob/main/skills/binance-web3/binance-agentic-wallet/references/external-sign.md)
- [Sign-In with Ethereum](https://eips.ethereum.org/EIPS/eip-4361)
