# MEMO Vault 本地收费合约

在 contracts 目录运行 `npm ci` 和 `npm test`。测试使用锁定的 solc 0.8.28、本地内存链（31337）、模拟的 18 位 USDT 和 Agent ID。编译目标为 Paris，优化器 runs=200。整个测试使用临时账户。测试结束后内存链释放。

| 业务 | 签名域名称 | 方法 | 匹配事件 | 本地测试金额 | 计划主网金额 |
| --- | --- | --- | --- | --- | --- |
| Memory Pack | MemoVaultPayment | pay | PaymentCompleted | 0.0001 USDT | 0.001 USDT |
| 首次注册 | MemoVaultRegistration | register | RegistrationPaid | 0.0001 USDT | 0.0001 USDT |

两份合约各自固定代币、Agent ID 合约、收款人、订单签名地址和正整数价格。部署者没有管理权限。合约没有升级、暂停、调价或提币入口。订单签名人可为持有 Agent ID 的付款钱包签发固定价格订单。更新配置或更换签名密钥需要新合约。

订单使用 EIP-712（域版本 1），包含随机的 bytes32 orderId、payer、amount 和秒级 deadline。钱包确认精确额度的 USDT 授权后调用对应合约。合约在一次交易中检查实际付款地址、Agent ID 持有量、订单及额度，将 USDT 直接转至收款人并发出对应事件。注册按钱包限一次，Pack 按订单限一次。记忆、密码和访问令牌留在链下。

服务端使用 verify-receipt.mjs 的 verifyReceipt(provider, txHash, expected) 可通过可信 RPC 验单。expected 取自服务端订单，字段见 test/payments.test.mjs。核验返回链、交易哈希、区块哈希、日志索引和订单号。重复读取同一回执返回同一凭据。接入业务时，须在数据库事务中按订单和事件唯一核销，再按授权交付或激活注册。注册订单的付款地址须与已验证的名称所属钱包绑定。

合约回执现已接入本地 Vault 的注册付款及 MCP 交付流程，集成测试见下文。Binance x402 对自定义合约的真实调用需要进一步验证。

## Vault 本地接线

已接入 Python Vault。启用 MEMO_VAULT_PAYMENT_MODE=contract 后，MCP 先检查授权，再保存绑定钱包的合约订单。收据核验使用保存的报价，成功后复用现有数据库事务核销和交付。付款后的暂时失败保留原订单，权限撤销时转为 settled_undelivered。过期未付报价可对同一链上订单重新签发有效期。

注册申请的付款接口需要申请编号、申请密码及付款地址。服务端核对 SPACE ID 名称所属地址，保存独立注册报价，核验 RegistrationPaid 后在事务中创建账户及绑定名称、钱包和唯一收据。重复提交同一收据可恢复会话。登录可填写邮箱或 Agent ID，已激活账户再次登录免费。Vault 现按账户隔离数据库、文件和运行时。原历史数据归最早创建账户，其他账户进入独立空间，见 docs/memo-vault-user-isolation.zh-CN.md。

本地启动步骤如下。

1. 在 contracts 目录运行 npm ci 和 npm run local，保留这个终端。脚本启动临时链并部署两个合约，生成被 Git 忽略的 artifacts/local.env。链只监听 127.0.0.1，使用公开的 Hardhat 测试账户。
2. 在另一个终端进入仓库根目录，运行 source contracts/artifacts/local.env，然后用已有启动命令启动或重启 Vault 后端。环境变量必须加载到后端进程。已有前端开发服务会自动加载页面改动。
3. Agent 请求导出收到付款要求后，带 payer_address 再次请求以获取 payment_requirements.memoContract。钱包依次确认 approval 中的精确代币额度，以及 transaction 中的合约调用。付款后将 order_id 和 tx_hash 传回原 MCP 工具。
4. 注册页面支持获取账单、复制给钱包 Agent、提交付款交易哈希。SPACE ID 查询仍使用公开名称服务，模拟 Agent ID 仅用于自动化测试。自动化测试模拟 amber123.ai 所属地址，运行中的页面不会采用该模拟。
5. 停止本地链会清空链上状态。重新启动会生成新配置，后端应随之重新加载。请使用独立的本地测试数据目录，旧链账单和收据只属于旧测试运行。

在仓库根目录运行以下命令可自动启动独立链、部署、调用 Vault 并清理链进程。

```sh
.venv/bin/pytest -q tests/integration/test_memo_contract_flow.py
```

测试覆盖同一 MCP 授权两笔独立导出、拒绝授权或最终付款时仍待付款、已付款交付失败后原单重试且收款余额只增加一次、付款核验期间撤销授权拒绝交付，以及注册报价、错误密码、错误类型事件、激活、重复确认恢复和免费登录。余额和 MEMO 事件来自实际本地 EVM。名称解析、钱包拒绝动作和记忆后端由测试夹具模拟。

币安标准 x402 是否执行自定义合约，仍需真实钱包和结算通道验证。本模式的账单明确标记为 memo_contract，并提供直接调用参数。
