# Vault 生产部署交接

Vault 使用 `release/vault-production`。交接后端与插件使用各自仓库的 `feat/vault-login-handoff`。发布前由运维比对现行部署提交，集成相应改动并保留各环境已有修复。先在测试环境联调，再发布正式环境。

## EverOS 候选抽取

将下面的配置合并到 **EverOS 实际加载的 everos.toml**。配置只作用于候选记忆抽取。

```toml
[memo_vault_candidates]
protocol = "deepseek"
base_url = "https://api.deepseek.com"
model = "deepseek-flash"
api_key_env = "MEMO_VAULT_COMPANY_API_KEY"
timeout_seconds = 120.0
max_retries = 2
context_tokens = 32768
max_output_tokens = 4096
```

通过 EverOS 进程的受控环境文件或 Secret Manager 注入 `MEMO_VAULT_COMPANY_API_KEY`，并移除运行时配置中的旧 `memo_vault_candidates.api_key` 覆盖项（若有）。密钥使用新签发的生产凭据。目标服务器需能通过 HTTPS 访问 API。确认允许发送给 DeepSeek 的对话范围后，再用获准样本运行网页登录导入与插件采集，验证抽取、原文证据及审核入库。抽取故障时批次保留原文，可重试。

## 发布顺序与回滚

1. Data-Be 发布 [登录交接分支](https://github.com/memoio/Data-Be/tree/feat/vault-login-handoff)，按环境既有流程应用 `vault_handoff_codes` 迁移。配置 `VAULT_HANDOFF_SHARED_SECRET`、`VAULT_HANDOFF_ALLOWED_ORIGINS` 和 `VAULT_HANDOFF_AUTH_ENV`。最后一项与安装包实际请求的 Data-Be 环境标识一致。
2. Vault API 设置 `MEMO_VAULT_DATABE_HANDOFF_EXCHANGE_URL`、`MEMO_VAULT_DATABE_HANDOFF_SECRET`（与对应 Data-Be 环境同值）和 `MEMO_VAULT_HANDOFF_ORIGIN`。记录现行版本和配置，按运维流程准备可恢复的 Vault 备份。安装锁定的 `contracts/` Node 依赖，发布 EverOS、Vault API 及同版前端。按实际 unit 和代理拓扑验收。
3. [Plugins 登录交接分支](https://github.com/memoio/MEMO_Plugins/tree/feat/vault-login-handoff) 在后端验证后分发。同一浏览器验证钱包与邮箱插件账号免登录、同钱包直接签名回到同一空间、A 退出后 B 无旧数据。
4. 若仅需暂缓 DeepSeek 抽取切换，使用 [Vault P0 分支](https://github.com/memoio/MEMO_Vault_App/tree/feat/vault-login-handoff) 的 `0d3b794` 作为配套版本。若登录发布需要回滚，恢复上一组插件、Vault 前端与 API，在完成数据兼容核对后停用交接入口或回退 Data-Be。保留新增账号映射及已开通空间。

接口依据见 [DeepSeek JSON Output](https://api-docs.deepseek.com/guides/json_mode/) 和 [官方模型列表](https://api-docs.deepseek.com/quick_start/pricing/)。
