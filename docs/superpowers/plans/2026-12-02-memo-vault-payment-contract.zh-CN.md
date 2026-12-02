# MEMO Vault 支付合约实施方案

> 待产品和项目负责人审核。审核通过后进入实现，用 Superpowers 的 executing-plans 流程逐项验收。

**目标**：让真实 Agentic Wallet 在 BNB Smart Chain 主网为一份已授权的固定 Memory Pack 支付 0.001 USDT。MEMO 在 BscScan 公布可验证源码与权限说明，并保留合约地址、付款交易、支付事件及 MCP 交付证据。

**范围**：新增支付合约、MCP 合约付款账单、链上验单和端到端测试。Vault 继续在链下管理记忆、数据导入、访问授权及 MCP Token。本地测试报价保留 0.0001 USDT，主网参赛合约固定为 0.001 USDT。

**当前状态**：工作区有 MCP 402 报价、B402 验签与结算分支、普通 USDT 转账验单及可重复使用的固定 Pack 授权。仓库尚无 Solidity 合约。真实钱包 x402 预览由独立会话验证，结果回填到本方案的决策门。

**主网参数核验**：2026 年 12 月 2 日通过 BSC 公开 RPC 只读确认，链 ID 为 56，方案所列 Agent ID 地址有合约字节码，所列 USDT 合约的 `decimals()` 为 18。因此 0.001 USDT 对应 `1000000000000000` 个最小单位。

## B402 和 MEMO 合约如何衔接

x402 让 Agent 从 MCP 拿到付款要求。B402 是币安提供的签名验证与结算服务。MEMO 支付合约是我们要部署的收款与验单程序。即使还没有 MEMO 合约，也可以先问清币安结算是否支持自定义合约调用，或者是否有商户可用的结算回调。币安的配置查询可以提供当前商户支持的支付类型和结算参数。最终仍需用真实的链上调用记录验收。

把 `payTo` 填为 MEMO 合约地址，可以指定资产接收方。常规 ERC-20 转账只改变代币账本，本身不会执行接收地址上的 MEMO 付款函数。因此，只有交易实际执行 MEMO 的订单校验、身份校验和收款，并由 MEMO 合约产生对应事件，才通过技术验收。由代付方发起的交易是否计入赛事，需由主办方确认。

**实施决策**：以 x402 为首选。若币安给出支持的自定义调用方式，并通过真实交易和赛事计数验证，再接入该结算方式。若标准 B402 只支持转账，或者主办方无法确认计数，按产品给出的备选方案用同一个 MCP 付款提示引导 Agentic Wallet Developer Mode 直调。一个订单只开一条可执行的付款路线。切换路线前先查原订单是否已结算，防止付两次。Developer Mode 是钱包发起链上合约调用的设置，MEMO 的合约身份检查和 Vault 交付流程可复用。

Vault 首次注册费另见 [Agent ID 注册收费方案](2026-12-02-memo-vault-agent-id-registration.zh-CN.md)。两个合约分别部署和验证，分别验收付款事件。

## 1. 写合约，并在本地验证

**拟新增** `contracts/foundry.toml`、`contracts/src/MemoVaultPayment.sol`、`contracts/test/MemoVaultPayment.t.sol` 和 `contracts/script/DeployMemoVaultPayment.s.sol`。仓库当前没有 Solidity 工具链，实施时先检查 Foundry 可用性，固定编译器与依赖版本并记录构建参数。

- [ ] 定义 `pay(order, signature)`。订单包含不可预测的 `bytes32 orderId`、付款钱包、USDT 最小单位金额和过期时间。使用 EIP-712 签发订单，签名域绑定链 ID 和合约地址。订单签名密钥由 Vault 侧托管。
- [ ] 设计直接调用入口，由交易发起地址作为实际付款人，核对订单地址，再查币安官方 Agent ID 合约 `balanceOf(payer) > 0`。主网官方 Agent ID 地址为 `0x60b9262456de011f7d15a54cdd8c48baaa8b022f`，主网 USDT 地址为 `0x55d398326f99059fF775485246999027B3197955`。参赛价为 `1000000000000000` 个 USDT 最小单位。
- [ ] 在同一交易中标记订单、从付款钱包向公开的收款地址划转准确金额并发出 `PaymentCompleted(orderId, payer, token, amount)`。转账失败时整笔回滚。钱包如需代币授权，只申请对应金额并由用户确认。
- [ ] 首版建议使用不可升级合约。代币、Agent ID 合约、参赛价、收款人和订单签名人由构造时确定。部署说明披露权限以及变更这些参数需要重新部署的取舍。合约事件只放随机订单号与付款字段。
- [ ] 先写失败测试，再实现。使用模拟 Agent ID 与 USDT 测试成功付款、无 Agent ID、付款人与订单不符、过期、订单内容篡改、跨链或跨合约签名、金额不符、余额或授权不足及重复付款。测试每种失败的余额和订单状态。运行 `forge test --root contracts`。条件允许时在 BSC 主网分叉上验证 USDT 和 Agent ID 接口。

## 2. 接入现有 MCP 付款和交付

**拟复用** `src/everos/entrypoints/memo_vault/routes/external_gateway.py`、`src/everos/entrypoints/memo_vault_mcp/server.py`、`src/everos/infra/memo_vault_gateway.py` 的权限预检、订单和交付入口。**拟新增** `src/everos/entrypoints/memo_vault/contract_payment.py`，负责合约订单报价及支付回执核验。API 仍可用 `order_id` 和 `tx_hash` 提交收据。

- [ ] 在授权通过后生成付款要求，包含模式、链、币种、金额、合约地址、订单和签名。确定付款钱包后再签发。同一订单的报价保留签发时的配置。预览应显示金额、收款方与网络费，等待用户确认。
- [ ] 只接受指定链上成功交易中、由配置的 MEMO 合约发出的匹配事件。核对订单、付款地址、USDT、金额和交易确认状态。保留链 ID、交易哈希和事件索引，防止拿其他交易或订单的事件核销。普通 USDT Transfer 事件不能替代 MEMO 付款事件。
- [ ] 将核销与订单状态变更做成原子操作。Vault 交付前重新检查访问权限。若已经付款但交付失败，重试复用原收据，并保留失败原因及恢复路径。同一授权的新导出可以另开订单。
- [ ] 增加 MCP 集成测试。覆盖首次得到 402、正确事件后交付、错误合约或事件被拒、同一事件重复或并发提交、已付未交付恢复，以及同一授权完成两笔独立导出。测试付款后撤销权限时不交付。运行计费、MCP、网关和授权回归测试。

## 3. 本地通过后部署并验证源码

- [ ] 核对部署钱包和链 ID 56、USDT 与 Agent ID 合约地址、公开收款地址、订单签名地址和 0.001 USDT 参赛价。先做部署模拟并核对预计 BNB 网络费，确认后广播。
- [ ] 保存部署交易哈希与合约地址。用固定编译器版本、优化选项、构造参数和许可证在 BscScan 验证源码，公开合约源码及权限说明。访问区块浏览器核对源码可见、已部署字节码匹配以及构造参数正确。
- [ ] 留存 Solidity Standard JSON Input、编译器完整版本、优化配置、构造参数和部署交易。优先用 Foundry 向 Etherscan V2 提交 Chain ID 56 的验证并轮询结果。若当前 API 凭证无法验证 BSC，使用同一份构建输入从 BscScan 网页提交。最终以 BscScan 合约地址页可见的已验证源码为证据。
- [ ] 付款预览绑定付款钱包、链 ID、目标合约、调用参数、0.001 USDT 金额及预计网络费。采用 Developer Mode 时，若需要先授权代币，先展示并由用户确认有限额授权，再单独预览并确认付款。预览过期或参数变化后重新预览并确认。
- [ ] 将经过验证的合约地址只接入本地验收环境。使用测试 Pack 和持有 Agent ID 的真实 Agentic Wallet。Agent 请求导出并展示付款预览，用户确认后完成一笔 0.001 USDT 支付。用该交易回执交付 Pack。若有代付、代理或内部调用，留存完整调用链并核对赛事口径。
- [ ] 汇总四个验收证据：BscScan 已验证的合约链接、真实付款交易哈希、匹配订单的 MEMO 支付事件、隐去记忆正文和凭证的 MCP 交付结果。记录实际用的是 B402 还是 Developer Mode、付款方式验证结果及尚待主办方确认的事项。
- [ ] 参赛材料包括项目名称、官网、上述合约地址和 Agent ID 用法说明。官方提交截止为北京时间 2026 年 12 月 9 日 16:00。若竞争应用创新奖，另核对已上线及截止前至少 30 个不同 Agent ID 地址交互的条件。

## 审核时需要确认

1. 参赛价 0.001 USDT 固定，以及合约采用不可升级和构造时固定关键地址的方案。
2. 首版范围为固定 Memory Pack。x402 优先，B402 不具备所需合约调用能力或赛事计数无法确认时，按产品给出的 Developer Mode 路线完成主网验收。
3. 部署前明确部署、收款、订单签名三种角色。审核阶段只需要公开地址或负责人，私钥和 API Secret 由各自环境管理。

## 官方参考

- [币安 Agent ID 黑客松公告](https://www.binance.com/zh-CN/support/announcement/detail/95f5dbe0ea674a48a739b59e046648bf)
- [币安 B402 Payments API](https://web3.binance.com/en/dev-docs/catalog/web3-wallet/api/rest-api/b402-payments)
- [币安 Agentic Wallet x402 指引](https://github.com/binance/binance-skills-hub/blob/main/skills/binance-web3/binance-agentic-wallet/references/x402-payment.md)
- [币安 Agentic Wallet Developer Mode 调用合约指引](https://github.com/binance/binance-skills-hub/blob/main/skills/binance-web3/binance-agentic-wallet/references/external-sign.md)

- [Etherscan 的 Foundry 源码验证文档](https://docs.etherscan.io/contract-verification/verify-with-foundry)
