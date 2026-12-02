# MEMO Vault 原型迭代开发方案：邮箱登录注册与 MCP 调用计费

> **文档版本**：v1.0（2026-11-30）  
> **适用仓库**：`/root/EverOS`（后端 `src/everos/entrypoints/memo_vault/`、`src/everos/service/`、`src/everos/infra/`；前端 `apps/memo-vault-ui/`）  
> **定位目标**：在现有 MEMO Vault 本地/服务版架构上，以最小侵入、高内聚的方式快速落地两个原型核心能力：  
> 1. **极简邮箱登录与注册**（仅需邮箱 + 密码，无验证码，完全替代原有 Token 登录）；  
> 2. **「调用计费」管理页面**（位于「对话 Agent」之后，精准记录并分页汇总每次通过 MCP 导出 Memory Pack 的时间、授权名称、项目空间、Token 消耗与费用明细，支持按项目空间、时间范围、授权名称组合检索，为后续接入链上微支付/Agent ID 结算奠定计量底座）。

---

## 1. 背景与原型边界约定

### 1.1 为什么先做这两个原型功能？
在向链上 Agent ID 记忆授权市场演进之前，MEMO Vault 必须先补齐商业化闭环中最基础的两个环节：
1. **标准账号入口**：当前 `OwnerSessionGate.tsx` 仅支持粘贴本机 `owner-bootstrap.token`（`mvo_...`），普通体验用户无法自助注册和登录。先落地「邮箱 + 密码」极简注册登录，可立即具备独立的用户会话体系。
2. **可审计的用量计量与计费视图**：当前外部网关（`GatewayService`）在通过 MCP 交付 `Memory Pack` 时已经精确计算了 `estimated_tokens` 和 `content_sha256`，但尚未持久化为可查询、可汇总、可翻页的计费账单。新增「调用计费」模块后，能够清晰呈现每一次 MCP Memory Pack 导出的资源消耗与费用汇总。

### 1.2 原型范围与非目标（保持轻量可快速交付）
- **本期实现**：
  - 邮箱 + 密码注册、登录、登出与会话保持（SQLite 持久化用户与会话），彻底下线原有 Token 登录入口；
  - 原子记录每次 MCP（及外部 API）成功导出 Memory Pack 的计费明细；
  - 新增「调用计费」前端页面，包含顶部汇总卡片、基础筛选与完整分页表格。
- **本期暂不做（明确延后）**：
  - 邮箱验证码、找回密码邮件发送、第三方 OAuth；
  - 历史业务表（`import_batches` / `candidates` / `memories`）的全量多租户数据隔离改造（本期先在会话与计费表中预留 `user_id` 字段，平滑兼容后续多租户拆分）；
  - 真实在线支付扣款与链上结算（本期按可配置的单位 Token 费率自动核算预估费用）。

---

## 2. 功能一：邮箱登录注册功能设计

### 2.1 数据库表设计（`src/everos/entrypoints/memo_vault/storage.py`）
在 `VaultStore` 的 `_SCHEMA` 中新增两张表（启动时自动 `CREATE TABLE IF NOT EXISTS`）：

```sql
CREATE TABLE IF NOT EXISTS vault_email_users (
    id TEXT PRIMARY KEY,                      -- 用户唯一 ID，格式 usr_<16位hex>
    email TEXT NOT NULL UNIQUE,               -- 规范化小写邮箱地址
    password_hash TEXT NOT NULL,              -- scrypt 加盐哈希：scrypt$16384$8$1$<salt_hex>$<dk_hex>
    display_name TEXT NOT NULL DEFAULT '',    -- 默认取邮箱 @ 前缀
    created_at TEXT NOT NULL,
    last_login_at TEXT
);

CREATE TABLE IF NOT EXISTS vault_auth_sessions (
    token_hash TEXT PRIMARY KEY,              -- Cookie 明文令牌的 SHA-256 哈希
    user_id TEXT NOT NULL,                    -- 关联 vault_email_users.id
    email TEXT NOT NULL,                      -- 冗余邮箱便于快速返回会话信息
    created_at TEXT NOT NULL,
    expires_at REAL NOT NULL                  -- UTC Unix 时间戳
);
CREATE INDEX IF NOT EXISTS ix_vault_auth_sessions_expires
    ON vault_auth_sessions(expires_at);
```

### 2.2 密码安全与会话机制（零新增第三方依赖）
- **密码哈希**：直接使用 Python 标准库 `hashlib.scrypt`（参数 `n=16384, r=8, p=1, dklen=32`）+ `secrets.token_bytes(16)` 随机盐，校验时使用 `hmac.compare_digest` 防止时序攻击，**无需引入 `bcrypt`/`passlib` 等额外依赖**。
- **会话与 CSRF 保护**：完全沿用现有 `auth.py` 的 `HttpOnly` Cookie（`memo_vault_owner`，`SameSite=Strict`，有效期默认 24 小时）与 `X-Vault-CSRF` 校验机制。会话持久化到 `vault_auth_sessions` 后，Vault 服务重启不会导致用户强制掉线。
- **防爆破限流**：沿用 `OwnerSecurity.attempts` 滑动窗口限流（同一客户端 IP 每 60 秒最多 10 次认证尝试）。

### 2.3 后端 API 接口契约（`src/everos/entrypoints/memo_vault/auth.py`）
在 `OwnerMiddleware` 中将以下 4 个认证路径加入免会话白名单（仍校验 `origin_allowed`）：
- `/api/v1/auth/session`
- `/api/v1/auth/register`
- `/api/v1/auth/login`
- `/api/v1/auth/logout`

#### 1. `POST /api/v1/auth/register`（邮箱注册并自动登录）
- **请求体**：
  ```json
  {
    "email": "alice@example.com",
    "password": "MyPassword123"
  }
  ```
- **校验规则**：
  - 邮箱去除首尾空格并转小写，校验基础格式（包含 `@` 与合法域名，长度 `≤ 254`）；
  - 密码长度 `8 ~ 128` 字符；
  - 若邮箱已存在，返回 `409 Conflict`：`{ "detail": { "code": "EMAIL_ALREADY_REGISTERED", "message": "该邮箱已注册，请直接登录。" } }`。
- **成功响应（`201 Created`）**：写入 `Set-Cookie: memo_vault_owner=...`，返回：
  ```json
  {
    "authenticated": true,
    "csrf_token": "<hex>",
    "user": {
      "id": "usr_a1b2c3d4e5f60708",
      "email": "alice@example.com",
      "display_name": "alice"
    }
  }
  ```

#### 2. `POST /api/v1/auth/login`（邮箱密码登录）
- **请求体**：`{ "email": "alice@example.com", "password": "MyPassword123" }`
- **校验规则**：邮箱不存在或密码不匹配时，统一返回 `401 Unauthorized`：`{ "detail": { "code": "INVALID_CREDENTIALS", "message": "邮箱或密码错误。" } }`。
- **成功响应（`200 OK`）**：更新 `last_login_at`，下发 Cookie，返回与注册一致的 JSON 结构。

#### 3. `POST /api/v1/auth/logout`（退出登录）
- **行为**：删除 `vault_auth_sessions` 中当前 Cookie 对应记录，并通过 `response.delete_cookie(COOKIE)` 清除浏览器 Cookie，返回 `{ "authenticated": false }`。

#### 4. `GET /api/v1/auth/session`（查询当前登录态，替代原有 Token 登录）
- **响应**：
  ```json
  {
    "authenticated": true,
    "csrf_token": "<hex>",
    "user": {
      "id": "usr_a1b2c3d4e5f60708",
      "email": "alice@example.com",
      "display_name": "alice"
    }
  }
  ```
  *(下线原 `POST /api/v1/auth/session` 的 Token 登录接口，统一由 `/api/v1/auth/login` 与 `/api/v1/auth/register` 签发会话；未登录请求直接返回 `401`。)*

### 2.4 前端交互改造（`apps/memo-vault-ui/src/OwnerSessionGate.tsx` & `App.tsx`）
1. **登录门禁页（`OwnerSessionGate.tsx`）**：
   - 仅保留邮箱认证界面，顶部提供简洁的双 Tab 切换：**「邮箱登录」** / **「邮箱注册」**；
   - **邮箱登录 Tab**：邮箱输入框（`type="email"`）+ 密码输入框（`type="password"`）+「登录」主按钮；
   - **邮箱注册 Tab**：邮箱输入框 + 密码输入框（提示至少 8 位）+ 确认密码输入框（前端校验两次一致）+「注册并登录」主按钮；
   - **移除旧版 Token 入口**：删除原有的 `mvo_...` 凭证输入框与本地开发环境自动填充请求。
2. **已登录状态栏（`App.tsx` 顶栏）**：
   - 在侧栏或页眉右上角展示当前登录邮箱（如 `alice@example.com`）及 **「退出登录」** 按钮，点击后调用 `POST /api/v1/auth/logout` 并触发 `vault-session-expired` 事件回到登录页。

---

## 3. 功能二：「调用计费」功能页面设计（MCP Memory Pack 计费）

### 3.1 数据采集架构：跨进程共享 SQLite 原子记账
MEMO Vault 存在两个独立服务进程：
- **外部网关服务（默认端口 `8766`）**：处理来自 MCP 适配器（`X-Vault-Client: mcp`）或外部 HTTP 客户端的 `POST /api/v1/external/packs/{pack_id}/deliver`（对应操作 `read_memory_pack`）。
- **Vault 管理 API 服务（默认端口 `8765`）**：为 Web 前端（`apps/memo-vault-ui`）提供「调用计费」查询接口。

由 [gateway_runtime.py](file:///root/EverOS/src/everos/entrypoints/memo_vault/gateway_runtime.py) 可知，**两个服务共用同一个 `store.database_path` SQLite 数据库**。因此，将计费明细表建在 `GatewayRepository`（`src/everos/infra/memo_vault_gateway.py`）中，并在 `GatewayRepository.admit()` 的同一事务内写入，即可实现：
- **零丢单、零误扣**：仅当授权校验通过、快照未过期、内容完整渲染并放行时才写入计费记录；失败/被拒/限流请求绝不计费。
- **实时可见**：外部 MCP 导出完成瞬间，管理端「调用计费」页面刷新即可看到最新明细与汇总。

### 3.2 计费数据库表设计（`src/everos/infra/memo_vault_gateway.py`）
在 `GatewayRepository` 的 `_SCHEMA` 中新增 `mcp_export_billing` 表：

```sql
CREATE TABLE IF NOT EXISTS mcp_export_billing (
    id TEXT PRIMARY KEY,                          -- 记录唯一 ID（与 gateway_audit.id / request_id 对齐）
    grant_id TEXT NOT NULL,                       -- 关联 export_grants.id
    grant_subject TEXT NOT NULL DEFAULT '',       -- 授权名称快照（即使后续删除授权，账单仍保留名称）
    project_ids_json TEXT NOT NULL DEFAULT '[]',  -- 本次导出关联的项目空间 ID 列表（JSON 数组）
    project_names_json TEXT NOT NULL DEFAULT '[]',-- 项目空间名称快照（JSON 数组，便于展示与历史留痕）
    operation TEXT NOT NULL,                      -- 主统计 'read_memory_pack'（预留兼容 'build_context'）
    transport TEXT NOT NULL,                      -- 调用通道：'mcp' | 'api'
    pack_id TEXT NOT NULL DEFAULT '',             -- 导出的 Memory Pack ID
    pack_format TEXT NOT NULL DEFAULT '',         -- 'vault-memory/1' | 'markdown'
    item_count INTEGER NOT NULL DEFAULT 0,        -- 本次导出的正式记忆条数
    estimated_tokens INTEGER NOT NULL DEFAULT 0,  -- 本次导出估算 Token 数
    byte_size INTEGER NOT NULL DEFAULT 0,         -- 导出内容 UTF-8 字节数
    unit_price_per_1k REAL NOT NULL DEFAULT 0.0,  -- 记录发生时的计费单价快照（每 1K Tokens）
    cost_amount REAL NOT NULL DEFAULT 0.0,        -- 本次费用 = round(estimated_tokens / 1000 * unit_price_per_1k, 6)
    currency TEXT NOT NULL DEFAULT 'USDC',        -- 计价币种，默认 USDC（可配 USD / CNY）
    content_sha256 TEXT NOT NULL DEFAULT '',      -- 导出内容 SHA-256 指纹
    created_at TEXT NOT NULL                      -- UTC ISO-8601 时间戳
);
CREATE INDEX IF NOT EXISTS ix_mcp_export_billing_created
    ON mcp_export_billing(created_at DESC);
CREATE INDEX IF NOT EXISTS ix_mcp_export_billing_grant
    ON mcp_export_billing(grant_id, created_at DESC);
CREATE INDEX IF NOT EXISTS ix_mcp_export_billing_transport
    ON mcp_export_billing(transport, created_at DESC);
```

### 3.3 计费规则与环境变量配置（简洁可配）
在 `GatewayService` / 配置读取处支持通过环境变量灵活调整单价（修改单价不影响历史已入账记录）：
- `MEMO_VAULT_MCP_PRICE_PER_1K_TOKENS`：每 1,000 Tokens 单价，默认值 **`0.002`**（即 1,000 Tokens = `0.002 USDC`）；
- `MEMO_VAULT_BILLING_CURRENCY`：计价单位，默认值 **`USDC`**；
- **计算公式**：
  $$\text{cost\_amount} = \text{round}\left(\frac{\text{estimated\_tokens}}{1000} \times \text{unit\_price\_per\_1k},\ 6\right)$$

### 3.4 计费写入埋点位置（`src/everos/service/memo_vault_gateway.py`）
在 `GatewayService.call()`（第 157–168 行附近）：
- 当 `operation == "read_memory_pack"`（后续如需扩展也可通过配置把 `build_context` 纳入）执行成功后，`result` 中已包含 `pack_id`、`format`、`estimated_tokens`，`used` 包含导出的记忆列表，`raw_content` 包含最终渲染正文；
- 构造 `billing_record` 字典传给 `self.repository.admit(..., billing_record=billing_record)`：
  - `grant_subject = grant.get("subject", "")`（即用户在「授权与 MCP」页面填写的**授权名称**）；
  - `project_ids = sorted({s.namespace for s in used}) or list(grant.get("project_ids", []))`（精确记录本次导出涉及的项目空间 ID，并由 `gateway_runtime.py` 注入的项目名称映射函数解析对应 `project_names` 快照）；
  - `item_count = len(used)`；
  - `estimated_tokens = int(result.get("estimated_tokens", 0))`；
  - `byte_size = len((raw_content or "").encode("utf-8"))`；
  - `transport = transport`（`'mcp'` 或 `'api'`）；
- `GatewayRepository.admit()` 在同一事务内插入 `mcp_export_billing`。

### 3.5 后端查询与汇总接口（新增 `src/everos/entrypoints/memo_vault/routes/billing.py`）
挂载至 `/api/v1`（受 `require_owner` 会话保护），并在 `app.py` 中注册 `app.include_router(billing.router, prefix="/api/v1")`：

#### `GET /api/v1/billing/mcp-exports`
- **Query 参数**：
  - `page`: `int = 1`（`>= 1`，页码）
  - `page_size`: `int = 10`（允许 `10 / 20 / 50`，最大 `100`）
  - `transport`: `Literal["all", "mcp", "api"] = "mcp"`（默认优先展示 `mcp`，用户也可切换到 `all` 查看含 API 的全部导出）
  - `project_id`: `str | None = None`（按指定项目空间筛选，精确匹配 `project_ids_json` 中包含该 `project_id` 的记录）
  - `start_date`: `str | None = None`（起始日期/时间，如 `2026-11-01` 或 ISO-8601，闭区间 `>=` 过滤 `created_at`）
  - `end_date`: `str | None = None`（截止日期/时间，如 `2026-11-30`，闭区间包含当日 23:59:59 过滤 `created_at`）
  - `grant_id`: `str | None = None`（按指定授权 ID 精确筛选）
  - `q`: `str | None = None`（按授权名称 `grant_subject` 模糊搜索）
- **响应体结构**：
  ```json
  {
    "data": {
      "pricing": {
        "unit_price_per_1k": 0.002,
        "currency": "USDC"
      },
      "summary": {
        "total_calls": 42,
        "total_tokens": 158400,
        "total_items": 316,
        "total_cost": 0.3168,
        "distinct_grants": 5,
        "currency": "USDC"
      },
      "pagination": {
        "page": 1,
        "page_size": 10,
        "total": 42,
        "total_pages": 5
      },
      "items": [
        {
          "id": "req_9a8b7c6d...",
          "created_at": "2026-11-30T08:15:22+00:00",
          "grant_id": "g_123456...",
          "grant_subject": "Claude Desktop 个人知识库",
          "project_ids": ["personal"],
          "project_names": ["个人空间"],
          "transport": "mcp",
          "operation": "read_memory_pack",
          "pack_id": "p_abcdef...",
          "pack_format": "vault-memory/1",
          "item_count": 12,
          "estimated_tokens": 3840,
          "unit_price_per_1k": 0.002,
          "cost_amount": 0.00768,
          "currency": "USDC",
          "content_sha256": "8f3c...a91b"
        }
      ]
    }
  }
  ```

### 3.6 前端「调用计费」页面设计（`apps/memo-vault-ui`）

#### 1. 导航菜单位置（`apps/memo-vault-ui/src/App.tsx`）
在 `pages` 数组中，**紧跟在 `agent-chat`（对话 Agent）之后**新增：
```ts
{ id: "agent-chat", title: "对话 Agent", description: "在项目空间中与本地模型对话。" },
{ id: "billing", title: "调用计费", description: "查看 MCP 导出 Memory Pack 的调用记录、项目空间、Token 消耗与费用汇总。" },
```

#### 2. 页面布局结构（新增 `apps/memo-vault-ui/src/BillingPage.tsx`）
整体视觉复用现有 `styles.css` 卡片与表格风格，支持从 `App.tsx` 传入 `projects: ProjectSpace[]` 供项目空间下拉筛选与名称映射：

1. **顶部汇总栏（4 张 KPI 汇总卡片，随当前筛选条件实时更新）**：
   - **累计导出次数**：`42 次`
   - **累计消耗 Tokens**：`158,400`
   - **累计费用汇总**：`0.3168 USDC`（副标题注明当前费率：`0.002 USDC / 1K Tokens`）
   - **涉及授权数量**：`5 个`
2. **搜索与筛选管理栏（组合检索，变更条件自动回到第 1 页）**：
   - **项目空间筛选**：下拉选择框（`全部项目空间` + 现有项目列表 `projects`）；
   - **时间范围筛选**：起始日期（`type="date"`）~ 截止日期（`type="date"`），附带快捷时间按钮（`全部` / `近 7 天` / `近 30 天`）；
   - **授权名称搜索**：关键词输入框（支持按授权名称模糊检索，回车或点击查询触发）；
   - **调用通道筛选**：胶囊切换（`仅 MCP（默认）` / `全部（含 API）` / `仅 API`）；
   - **操作按钮**：「搜索」「重置筛选」「刷新」。
3. **调用明细表格（简洁 8 列，保留核心计费与归属信息）**：

| 导出时间 | 授权名称 | 项目空间 | 通道 | 导出格式 | 记忆条数 | Token 消耗 | 费用（USDC） |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| 2026-11-30 16:15:22 | Claude Desktop 个人知识库 | 个人空间 | MCP | JSON | 12 条 | 3,840 | 0.007680 |
| 2026-11-30 15:40:09 | Cursor 项目助手 | EverOS 研发 | MCP | Markdown | 8 条 | 2,150 | 0.004300 |

   *(表格行尾或时间下方以浅色小字展示 `Pack ID` 缩略值与 `SHA-256` 前 8 位，支持悬停查看完整值；无记录时展示清晰空状态引导，提示前往「授权与 MCP」创建 Memory Pack 授权后触发 MCP 导出。)*

4. **底部翻页控件（标准分页器）**：
   - 左侧：显示 `共 42 条记录，当前第 1 / 5 页` + 每页条数下拉框（`10 / 20 / 50 条/页`）；
   - 右侧：`首页`、`上一页`、页码指示、`下一页`、`末页` 按钮（第一页时禁用首页/上一页，末页时禁用下一页/末页；切换页码时自动保留当前筛选条件）。

---

## 4. 涉及文件修改清单

| 模块 | 文件路径 | 变更类型 | 变更摘要 |
| :--- | :--- | :--- | :--- |
| **后端存储** | `src/everos/entrypoints/memo_vault/storage.py` | 修改 | 新增 `vault_email_users` 与 `vault_auth_sessions` 表及增删查方法 |
| **后端认证** | `src/everos/entrypoints/memo_vault/auth.py` | 修改 | 实现 `scrypt` 密码哈希、`/auth/register`、`/auth/login`、`/auth/logout`、扩展 `GET /auth/session`，移除旧 Token 登录接口 |
| **网关存储** | `src/everos/infra/memo_vault_gateway.py` | 修改 | 新增 `mcp_export_billing` 表、`admit()` 事务内写入计费记录、新增 `list_billing_page()` 分页与聚合查询方法 |
| **网关服务** | `src/everos/service/memo_vault_gateway.py` | 修改 | 在 `call()` 中针对 `read_memory_pack` 计算费用并构造 `billing_record` 传入 `admit()` |
| **计费路由** | `src/everos/entrypoints/memo_vault/routes/billing.py` | 新增 | 实现 `GET /api/v1/billing/mcp-exports` 分页与汇总查询接口 |
| **路由挂载** | `src/everos/entrypoints/memo_vault/app.py` | 修改 | 注册 `billing.router` 并将 `store` 传入 `OwnerSecurity` 以支持持久化用户与会话 |
| **前端登录** | `apps/memo-vault-ui/src/OwnerSessionGate.tsx` | 修改 | 改造为纯邮箱登录/注册双 Tab 界面，移除原有 Token 登录表单与自动填充逻辑，向外透出当前用户信息 |
| **前端 API** | `apps/memo-vault-ui/src/api.ts`（或新增 `billingApi.ts`） | 修改/新增 | 封装认证登出接口与 `getMcpExportBilling(params)` 分页查询函数及 TypeScript 类型 |
| **前端页面** | `apps/memo-vault-ui/src/BillingPage.tsx` | 新增 | 实现「调用计费」汇总卡片、多条件搜索栏（项目空间/时间/授权名称/通道）、明细表格与标准翻页组件 |
| **前端导航** | `apps/memo-vault-ui/src/App.tsx` | 修改 | 在「对话 Agent」后注册 `billing` 页面导航并传入 `projects`，并在顶栏展示当前登录邮箱与退出按钮 |
| **自动化测试** | `tests/test_memo_vault_email_auth.py`、`tests/test_memo_vault_billing.py` | 新增 | 覆盖注册/重名拦截/登录/登出/CSRF 校验、MCP 导出自动记账（含项目空间）、失败不计费、多条件搜索过滤、分页边界与金额汇总精度测试 |

---

## 5. 分步实施计划与验收标准

### 5.1 推荐实施顺序（预计总工期：1.5 ~ 2 天）
1. **Step 1（后端认证）**：完成 `storage.py` 用户/会话表与 `auth.py` 注册/登录/登出接口，编写单元测试验证通过。
2. **Step 2（后端计费）**：完成 `memo_vault_gateway.py`（infra & service）的原子计费落库（含项目空间记录）与 `routes/billing.py` 多条件搜索+分页汇总接口，编写单元测试验证「成功导出记账、失败不计账、筛选与汇总精确、分页准确」。
3. **Step 3（前端登录与顶栏）**：改造 `OwnerSessionGate.tsx` 与 `App.tsx` 登出状态栏，验证注册 → 自动进入系统 → 刷新保持登录 → 退出 → 重新登录完整闭环。
4. **Step 4（前端「调用计费」页）**：实现 `BillingPage.tsx` 并挂载到「对话 Agent」之后，模拟多条不同项目空间与时间的 MCP Memory Pack 导出记录，验证汇总卡片、多条件组合搜索与翻页交互。

### 5.2 最终验收清单
- [ ] 使用新邮箱 + 密码（≥ 8 位）可一键注册并自动登录，重复邮箱注册返回清晰中文提示；
- [ ] 退出登录后无法访问受保护接口，使用正确邮箱密码可再次登录，错误密码返回 `401`；
- [ ] 旧版 Token 登录页面及接口已移除，仅保留邮箱登录与注册入口；
- [ ] 导航菜单中，「调用计费」紧排在「对话 Agent」之后；
- [ ] 通过 MCP 触发一次 Memory Pack 导出（`read_memory_pack`）后，「调用计费」页实时新增一条包含**导出时间、授权名称、项目空间、Token 消耗、费用**的记录，且顶部汇总同步累加；
- [ ] 支持按**项目空间、时间范围（含近 7 天/近 30 天快捷项）、授权名称、调用通道**组合搜索与一键重置；
- [ ] 记录数超过单页上限（如 > 10 条）时，翻页器（上一页 / 下一页 / 首页 / 末页 / 每页条数切换）工作正常，且顶部汇总始终反映当前搜索筛选条件下的**全量统计结果**而非仅当前页。
