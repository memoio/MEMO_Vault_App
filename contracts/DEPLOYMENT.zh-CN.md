# MEMO Vault 双合约部署交接

## 任务

在公共 BNB Smart Chain 主网（Chain ID 56）分别部署 MemoVaultPayment 和 MemoVaultRegistration，发布可公开核对的源码及权限说明。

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
- 本地测试使用公开测试账户。本轮部署使用临时订单签名账户。

## BSC 主网部署结果

| 用途 | 合约地址 | 费用 | 部署交易与源码 |
| --- | --- | --- | --- |
| Vault 注册 | `0x79E906d171879518Dfb7dF8f2bc3Bb73844e0BCe` | 0.0001 USDT | [部署交易](https://bscscan.com/tx/0x1ffe79f7a47c1ee3325abb2bac3a46a8459cf03873c1d6e994c38f9f378bb230) · [Sourcify](https://repo.sourcify.dev/56/0x79E906d171879518Dfb7dF8f2bc3Bb73844e0BCe) |
| Memory Pack | `0x8Bda7551a340AC5c8922CE82d904F71CeD5E20Ba` | 0.001 USDT/次 | [部署交易](https://bscscan.com/tx/0x251f9d07b95e31d4c2e2d9d690cd78c25df4f535225419945b4670289c58926a) · [Sourcify](https://repo.sourcify.dev/56/0x8Bda7551a340AC5c8922CE82d904F71CeD5E20Ba) |

两个合约均使用构造参数 `(asset, identity, recipient, signer, price)`，前四项共用。

| 参数 | 部署值 |
| --- | --- |
| USDT（18 位） | `0x55d398326f99059fF775485246999027B3197955` |
| Agent ID | `0x60B9262456dE011F7d15a54CdD8c48bAaa8B022F` |
| 收款地址 | `0x4E68a5FBa65Ca722682e173cDD800842f06f1F72` |
| 临时订单签名公开地址 | `0x4Eb8e86126A63C095AdBc77c2E26b667777275bB` |
| 价格（最小单位） | 注册 `100000000000000`，Memory Pack `1000000000000000` |

## 权限披露

两份合约均不可升级，无 owner 管理接口、暂停、调价或提币功能。token、agentID、treasury、orderSigner、fee 为 immutable。部署者没有额外管理权限。

orderSigner 可以签发绑定付款人、固定价格、随机订单号和截止时间的订单，付款人须持有 Agent ID 并主动调用合约。EIP-712 域绑定 chainId、合约地址、业务名称和版本 1。服务合约域名称 MemoVaultPayment，注册合约域名称 MemoVaultRegistration。

USDT 直接从付款人转到 treasury。固定参数变更需重新部署。注册合约按钱包限一次，支付合约按订单限一次。退款需要收款方后续处理。

## Vault 后端接入与验收

从仓库根目录运行 `source contracts/vault-bsc56.env.example`，再从同一终端启动 Vault 测试后端。由进程管理器启动时，将模板中的公开变量填入该实例的环境配置。配置使用 BSC 主网 56、公开 RPC 和 3 个确认。

在 Vault 后端的密钥配置中注入 `MEMO_VAULT_ORDER_SIGNER_KEY`，对应上面的临时订单签名地址。通过受控渠道在测试后端配置对应密钥。两个合约共用此签名账户，换签名地址需要重新部署。

用持有 Agent ID 且地址与收款地址不同的 BSC 钱包进行实付。至少准备 0.0011 USDT 和少量 BNB。先在 Vault 完成一笔注册，再完成一笔 Memory Pack 付款。每笔分别核对精确额度授权、收款到账、Vault 核销及 `RegistrationPaid` 或 `PaymentCompleted` 事件。

## 交接包复核修正

本次复核补齐 hardhat.config.cjs 的 src 源码目录、Solidity 0.8.28、优化器 200、Paris 和 viaIR=false，并锁定本地 solc 构建。原本 npm test 使用独立编译逻辑，原 Hardhat 配置仅含本地网络。请使用本次复核后的交接包。实际构造参数以上面的主网部署结果为准。
