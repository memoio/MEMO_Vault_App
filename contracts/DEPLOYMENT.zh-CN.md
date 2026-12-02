# MEMO Vault 双合约部署交接

## 任务

在公共 BNB Smart Chain 主网（Chain ID 56）分别部署 MemoVaultPayment 和 MemoVaultRegistration，分别在 BscScan 验证源码，并公开源码及权限说明。

MemoVaultPayment 用于已授权 Memory Pack 的按次付款。MemoVaultRegistration 用于 Agent ID 首次创建 Vault 账户的注册费。钱包经用户确认直接调用 pay / register，Vault 依据对应 MEMO 事件核销。记忆、密码、用户资料和 MCP Token 留在链下。

## 源码和编译

入口为 src/MemoVaultPayment.sol 和 src/MemoVaultRegistration.sol，共用 src/SignedFee.sol。请随附 package.json、package-lock.json，以及 README.md、REVIEW.zh-CN.md 和本说明。

- Solidity 固定为 0.8.28，commit 7893614a。
- OpenZeppelin Contracts 固定为 5.4.0。
- 优化器开启，runs=200。
- EVM version 为 paris。
- viaIR 为 false，使用编译器默认元数据配置。
- 源码许可证 MIT。
- npm ci 安装锁定依赖，npx hardhat compile 编译 src 目录的两份合约，npm test 运行本地合约测试。Hardhat 使用 package-lock.json 锁定的本地 solc。
- 请按上述参数使用部署工具编译，并保存完整 Standard JSON Input、ABI、部署字节码及构造参数。npx hardhat compile 将构建输入保存在 artifacts/build-info，并输出 ABI 和字节码；npm test 独立执行本地测试，npm run local 启动临时测试链。
- 本地测试使用公开测试账户。主网订单签名地址应对应后端部署负责人安全配置的正式 EOA 密钥。

## 构造参数，严格按顺序

两个合约均为 constructor(address asset, address identity, address recipient, address signer, uint256 price)。

| 参数 | Memory Pack 合约 | 注册合约 |
| --- | --- | --- |
| asset | 0x55d398326f99059fF775485246999027B3197955 | 同左 |
| identity | 0x60b9262456de011f7d15a54cdd8c48baaa8b022f | 同左 |
| recipient | 待公司确认的 USDT 收款公开地址 | 待公司确认，可共用 |
| signer | 待后端负责人确认的订单签名 EOA 公开地址 | 待后端负责人确认，可共用 |
| price | 当前小额测试价 100000000000000 | 100000000000000 |

以上 price 按当前小额测试要求，两个合约均为 0.0001 USDT。BSC 此 USDT decimals=18。Memory Pack 原参赛方案为 0.001 USDT，对应 1000000000000000；若决定采用原方案价格，必须在部署前更改构造参数并同步 Vault 的按次价格。上述费用属于部署前确认项。

2026-12-02 通过公共 RPC 只读核对 chainId=56、所列 USDT decimals=18、所列 Agent ID 地址存在代码。Agent ID 地址及 balanceOf 持有判断来源于赛事公告，部署负责人广播前再次核对目标网络和地址。

recipient 不能作为测试付款地址，当前合约会拒绝自己给自己付款。部署钱包可与 recipient 相同。部署钱包需要 BNB 支付部署网络费。订单签名 EOA 由后端签发订单使用，私钥在后端安全配置，与构造参数 signer 对应。

## 权限披露

两份合约均不可升级，无 owner 管理接口、暂停、调价或提币功能。token、agentID、treasury、orderSigner、fee 为 immutable。部署者没有额外管理权限。

orderSigner 可以签发绑定付款人、固定价格、随机订单号和截止时间的订单，付款人须持有 Agent ID 并主动调用合约。EIP-712 域绑定 chainId、合约地址、业务名称和版本 1。服务合约域名称 MemoVaultPayment，注册合约域名称 MemoVaultRegistration。

USDT 直接从付款人转到 treasury。固定参数变更需重新部署。注册合约按钱包限一次，支付合约按订单限一次。退款需要收款方后续处理。

## 部署前需填写

- 部署钱包公开地址及负责人
- recipient 公开地址
- signer EOA 公开地址及后端保管负责人
- 确认两个合约各自的 price 整数
- BSC 主网 RPC
- 部署前网络费估算及确认

## 部署后交回

请分别提供两份合约的主网地址、部署交易哈希、BscScan 已验证源码链接、完整构造参数、ABI、编译输入及设置、部署源码版本或包 SHA256。说明部署钱包、收款地址、订单签名地址及权限。

在 BscScan 或 RPC 读取并核对两份合约的 token、agentID、treasury、orderSigner、fee，保存核对结果。

随后由 Vault 侧配置如下字段，后端价格与实际合约 fee 一致。

MEMO_VAULT_PAYMENT_MODE=contract
MEMO_VAULT_CONTRACT_CHAIN_ID=56
MEMO_VAULT_CONTRACT_RPC_URL=<公司提供的主网 RPC>
MEMO_VAULT_PAYMENT_CONTRACT=<Memory Pack 合约地址>
MEMO_VAULT_REGISTRATION_CONTRACT=<注册合约地址>
MEMO_VAULT_ORDER_SIGNER_KEY=<后端安全配置，与 signer 公开地址对应>
MEMO_VAULT_CONTRACT_CONFIRMATIONS=<确认数，由上线负责人确定>
MEMO_VAULT_PRICING_MODE=per_call
MEMO_VAULT_MCP_PRICE_PER_CALL=0.0001
MEMO_VAULT_BILLING_CURRENCY=USDT
MEMO_VAULT_REQUIRE_MCP_DELIVERY_PAYMENT=1

部署完成后再使用真实 Agentic Wallet 逐笔确认，验证注册激活和两次独立 Memory Pack 导出。链上支付成功后须由对应 MEMO 合约产生 RegistrationPaid 或 PaymentCompleted 事件，再由 Vault 核销。

官方赛事及 Agent ID 地址参考 https://www.binance.com/zh-CN/support/announcement/detail/95f5dbe0ea674a48a739b59e046648bf 。

## 交接包复核修正

本次复核补齐 hardhat.config.cjs 的 src 源码目录、Solidity 0.8.28、优化器 200、Paris 和 viaIR=false，并锁定本地 solc 构建。原本 npm test 使用独立编译逻辑，原 Hardhat 配置仅含本地网络。请使用本次复核后的交接包。两份业务合约 Solidity 源码及构造参数保持与原交接包一致。
