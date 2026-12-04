# MEMO Vault GPU 服务器增量更新与 BSC 主网双合约配置说明

> **适用环境**：GPU 测试服务器（参考账户 `memo-vault`，参考代码目录 `/srv/memo-vault/app`，参考环境文件 `/etc/memo-vault/runtime.env`；实际路径与服务名以服务器现状为准）  
> **本次更新内容**：接入 BNB Smart Chain 主网（Chain ID 56）注册合约与 Memory Pack 按次支付合约、新增本地一键启动脚本 `scripts/start-memo-vault-local.sh`。  
> **安全说明**：本文档不包含任何真实私钥；订单签名私钥 `MEMO_VAULT_ORDER_SIGNER_KEY` 请通过私密渠道单独交接并写入服务器环境文件。

---

## 一、GPU 服务器更新与部署操作（管理员执行）

### 1. 拉取最新代码、安装合约 Node 依赖并构建前端

> **重点注意**：本次更新包含 Node 合约签名桥 `contracts/bridge.mjs`，服务器**必须首次在 `contracts/` 目录执行 `npm ci`**（安装 `ethers`），否则后端签发和核验合约订单时会报错。

```bash
sudo -iu memo-vault
cd /srv/memo-vault/app

# 1) 拉取最新代码并记录版本
git pull origin main
git rev-parse --short HEAD

# 2) 同步 Python 依赖（如有变动）
uv sync --locked --python 3.12 --extra local-rerank --extra mcp

# 3) 【新增必做】安装 contracts 的 Node 依赖 (ethers)
cd /srv/memo-vault/app/contracts
npm ci

# 4) 重新构建前端静态产物
cd /srv/memo-vault/app/apps/memo-vault-ui
npm ci
npm run build
```

---

### 2. 更新 `/etc/memo-vault/runtime.env` 环境变量

保留服务器原有的 `MEMO_VAULT_DATA_DIR`、`MEMO_VAULT_EVEROS_URL`、`MEMO_VAULT_UI_ORIGINS`、`MEMO_VAULT_MCP_ALLOWED_HOSTS` 等配置，**仅在文件末尾追加以下 BSC 主网合约配置**。

> 注意：systemd 的 `EnvironmentFile` 格式**不要加 `export ` 前缀**，文件权限保持 `chmod 600` 且仅允许服务运行用户读取。

```ini
# === BSC 主网 (Chain ID 56) 双合约付费配置 ===
MEMO_VAULT_PAYMENT_MODE=contract
MEMO_VAULT_CONTRACT_CHAIN_ID=56
MEMO_VAULT_CONTRACT_RPC_URL=https://bsc-dataseed.bnbchain.org
MEMO_VAULT_PAYMENT_CONTRACT=0x8Bda7551a340AC5c8922CE82d904F71CeD5E20Ba
MEMO_VAULT_REGISTRATION_CONTRACT=0x79E906d171879518Dfb7dF8f2bc3Bb73844e0BCe
MEMO_VAULT_CONTRACT_CONFIRMATIONS=3
MEMO_VAULT_PAYEE_ADDRESS=0x4E68a5FBa65Ca722682e173cDD800842f06f1F72
MEMO_VAULT_PRICING_MODE=per_call
MEMO_VAULT_MCP_PRICE_PER_CALL=0.001
MEMO_VAULT_BILLING_CURRENCY=USDT
MEMO_VAULT_REQUIRE_PACK_PAYMENT=0
MEMO_VAULT_REQUIRE_MCP_DELIVERY_PAYMENT=1
MEMO_VAULT_REQUIRE_AGENT_ID=1
MEMO_VAULT_PAID_MCP_OPERATIONS=build_context,read_memory_pack
MEMO_VAULT_PAYMENT_SANDBOX=0
MEMO_VAULT_ENABLE_B402=0

# 订单签名私钥（对应主网合约固化的 orderSigner 地址 0x4Eb8e86126A63C095AdBc77c2E26b667777275bB）
# 请通过私密渠道获取后填入，切勿提交到仓库或打印到日志
MEMO_VAULT_ORDER_SIGNER_KEY=<通过私密渠道单独提供>
```

**本次主网双合约核对信息**：

| 用途 | BSC 主网合约地址（Chain ID 56） | 费率 | 共用收款钱包 |
| :--- | :--- | ---: | :--- |
| Vault 注册合约 | `0x79E906d171879518Dfb7dF8f2bc3Bb73844e0BCe` | `0.0001 USDT` | `0x4E68a5FBa65Ca722682e173cDD800842f06f1F72` |
| Memory Pack 支付合约 | `0x8Bda7551a340AC5c8922CE82d904F71CeD5E20Ba` | `0.001 USDT / 次` | `0x4E68a5FBa65Ca722682e173cDD800842f06f1F72` |

---

### 3. 按顺序重启 systemd 服务并验收

`memo-vault`、`memo-gateway`、`memo-mcp` 均通过 `EnvironmentFile=/etc/memo-vault/runtime.env` 自动加载上述环境变量（本次无需修改 systemd 单元文件，也无需重启共享 Ollama）。

```bash
# 1) 重启 EverOS 核心并确认健康检查通过
sudo systemctl restart memo-everos
curl --retry 10 --retry-connrefused --retry-delay 2 --max-time 5 --fail http://127.0.0.1:8000/health

# 2) 按顺序重启 Vault 管理 API、外部网关与远程 MCP
sudo systemctl restart memo-vault
sudo systemctl restart memo-gateway
sudo systemctl restart memo-mcp

# 3) 检查各服务运行状态
systemctl status memo-everos memo-vault memo-gateway memo-mcp --no-pager

# 4) 验证本机端口响应
curl --fail --max-time 10 http://127.0.0.1:8765/api/v1/auth/session
curl --fail --max-time 10 http://127.0.0.1:8766/health
curl --noproxy '*' -sS -o /dev/null -w 'MCP HTTP %{http_code}\n' http://127.0.0.1:8767/mcp
# 预期：8767 /mcp 无凭据请求返回 HTTP 401
```

如某项服务异常，可查看对应日志排查（分享日志前请确保已脱敏）：

```bash
journalctl -u memo-vault -n 100 --no-pager
journalctl -u memo-gateway -n 100 --no-pager
journalctl -u memo-mcp -n 100 --no-pager
```

---

## 二、开发机 / 非 systemd 环境一键启动脚本用法

仓库已新增可执行脚本 `scripts/start-memo-vault-local.sh`，用于本地或临时测试环境一键管理全部 5 个进程（EverOS `8000` $\rightarrow$ Vault API `8765` $\rightarrow$ 外部网关 `8766` $\rightarrow$ 远程 MCP `8767` $\rightarrow$ 前端 UI `5173`）。脚本会自动加载仓库根目录下的 `.env` 文件，日志统一输出至 `.memo-vault/logs/`：

```bash
cd /srv/memo-vault/app   # 本地开发机为 cd /root/EverOS

# 一键启动全部服务（按依赖顺序启动并自动等待健康检查）
./scripts/start-memo-vault-local.sh start

# 查看所有进程状态与健康检查结果
./scripts/start-memo-vault-local.sh status

# 修改 .env 或更新代码后一键重启
./scripts/start-memo-vault-local.sh restart

# 一键停止全部服务
./scripts/start-memo-vault-local.sh stop
```

> **提示**：GPU 生产/测试服务器若已使用 `systemd` 托管（`memo-everos` / `memo-vault` / `memo-gateway` / `memo-mcp`），请继续按第一节的 `systemctl` 命令管理服务，避免与本地一键脚本同时占用相同端口。
