# MEMO Plugins 开发执行计划

> 版本：v1.1（2026-11-20）。供后续新会话直接据此推进开发。
> 依据：《MEMO Plugins 需求说明书》1.0；技术讨论初稿见同目录《MEMO Plugins 技术方案与开发计划.zh-CN.md》（2026-11-18）。
> 本文是**执行计划与任务清单**，接口名称为建议，以代码与联调结果为准。

## 0. 范围界定（两条工作线）

| 工作线 | 代码位置 | 交付物 |
| --- | --- | --- |
| A. MEMO Plugins 插件 | **新仓库 `/root/memo-plugins`**（与 EverOS 同级） | Chrome 扩展，打包为 `.crx`（CRX3） |
| B. MEMO Vault 服务端改造 | `/root/EverOS`（既有仓库） | 账户体系、Data/Agent Vault 写入、Agent Chat 扩展 |

关键前提：

- 插件**不建设本机资料库、不建模型推理服务**；长期资料以 Vault 入库回执为准。
- `web_page → Data Vault`、`agent_conversation → Agent Vault`；目标由记录类型决定，失败时不得改投另一域。
- 登录与内容授权是两个步骤；入库与模型分析分别授权。
- 按次授权，绑定当前账号、用途、目标与已确认内容快照；快照或账号变化后需重新确认。
- 插件存储与日志不记录密码、令牌、网页正文、完整对话与模型提示。

```mermaid
flowchart LR
    A[普通网页 / ChatGPT 当前对话] -->|用户主动采集| B[插件侧栏]
    B -->|授权入库 web_page| C[Data Vault]
    B -->|授权入库 agent_conversation| D[Agent Vault]
    B -->|发送给模型| E[Vault 对话 Agent]
    E -->|回答/追问| B
    B -.单独确认.-> D
    C & D --> F[归档 → EverOS 抽取 → 候选审核 → 正式记忆]
```

## 1. 插件端技术选型

- **平台**：Chrome Manifest V3
- **语言/框架**：TypeScript 5.9 + React 19 + Vite 8
- **构建方案**：WXT 0.21（`wxt`）——MV3 扩展专用框架，原生支持 sidepanel / content script / background service worker、自动生成 manifest、HMR；已选定（与备选方案对比见 §5）。
- **组件**：
  - `sidepanel`：侧栏 UI（采集预览、账号、授权、问答）
  - `content script`：按用户操作读取活动标签页 DOM（普通网页结构化提取 + ChatGPT 会话提取）
  - `background service worker`：协调注入、代理 API 请求、重试与幂等
  - `storage`：只存会话/状态，不存密码与模型长期密钥
- **权限（按需申请、最小化）**：`activeTab`、`scripting`、`sidePanel`、`storage` + 身份/Vault/模型服务的精确域名
- **测试**：Vitest（单测）+ Playwright 扩展 E2E（真实 Chrome）

## 2. 新仓库目录结构（规划）

```
/root/memo-plugins/
├── entrypoints/
│   ├── background.ts         # service worker：API 代理、幂等重试、状态协调
│   ├── content.ts            # content script：网页采集器 + ChatGPT 适配器
│   └── sidepanel/
│       ├── index.html        # 侧栏入口
│       ├── main.tsx          # React 启动
│       ├── App.tsx           # 页面流程
│       └── style.css
├── src/（或与 entrypoints 内组件共存）
│   ├── core/
│   │   ├── capture/          # 普通网页解析（文章/列表/卡片/表格）
│   │   ├── chatgpt/          # ChatGPT 会话/分支提取
│   │   ├── api/              # Vault/身份/模型接口客户端
│   │   ├── store/            # 状态管理与存储封装
│   │   └── models/           # 类型定义（schema_version/request_id/...）
│   └── ui/                   # 通用 UI 组件
├── public/                   # 图标、manifest 静态资源
├── tests/                    # 单测 + E2E
├── scripts/                  # 打包 CRX、签名、发布脚本
├── wxt.config.ts
├── tsconfig.json
├── package.json
└── README.md
```

## 3. 里程碑与任务拆解

> 开发顺序（2026-11-20 确认）：M0 → **ChatGPT 对话抓取** → **浏览器普通网页抓取** → **对话 Agent + 用户登录**。
> 每个功能实现时同步考虑并推进 Vault 侧对应接口（见 §4）。

### M0 — 仓库初始化与骨架（已完成）
- [x] 初始化 WXT + TypeScript + React + Vite 工程
- [x] 打通 MV3 侧栏 + background service worker + 页面按需注入最小链路
- [x] "采集当前页"用户手势入口与 activeTab + scripting 权限申请
- [x] 生成图标、校验 manifest、初始 Git 提交
- 产出：可 `Load unpacked` 运行的空壳扩展（详见 §6 进展）

### M1 — ChatGPT 对话抓取（CAP-01/03/04 的对话部分，纯前端优先）
- content script 识别 ChatGPT 当前会话 + 当前分支 + 已加载用户/助手消息
- 保留角色、顺序、代码块、表格、引用；未完成回复默认不选，可刷新
- 仅加载部分历史时明确标记范围；无法识别时允许手动选择片段并确认类型
- 预览页：逐条消息显示角色、已读数量；按消息勾选与删选
- 来源处理：标题、模型、时间（可取得时）；URL 去查询参数
- 产出：ChatGPT 对话可完整走通"采集 → 预览 → 选择"，无需服务端在线

### M2 — 浏览器普通网页抓取（CAP-01/02/04 的网页部分，纯前端优先）
- 文章/文档：标题、章节、段落、阅读顺序、代码换行、正文链接；过滤导航/广告/隐藏节点/草稿
- 列表/卡片：页面顺序、标题、链接、可见字段；表格：表名、列名、行序、单元格原值，支持整表/逐行选择
- 仅覆盖已加载内容并显示条数；加载更多后重新采集
- 预览页：按段/条目/行勾选与删选；结构化失败提供原文预览
- 产出：模型离线也能走通普通网页"采集 → 预览 → 选择"

### M3 — 入库与投递（VLT-01～06，依赖 Vault 写入接口，随功能推进）
- `web_page → Data Vault`、`agent_conversation → Agent Vault` 两路投递
- 请求编号/幂等重试/快照哈希；状态机：待授权→发送中→已受理→已入库/失败
- 部分成功逐项展示、仅重试失败项；凭证过期/无权限/超限分类提示
- 回执记录编号展示；已入库网页可附引用标识
- 依赖：Data/Agent Vault 写入与回执/查询接口

### M4 — 插件内对话 Agent（LLM-01～05，依赖 Agent Chat 接口扩展）
- 侧栏实际对话界面：选项目/模型/Agent、提问、追问、复制、停止
- 用勾选材料提问（材料可不先入库）；发送前展示问题+材料+目标并确认
- 流式/普通响应自适应、状态区分（生成中/完成/停止/失败）
- 来源编号校验后跳转原始片段；上下文超限引导删减
- 保存部分问答到 Agent Vault（独立授权）

### M5 — 用户登录（ACC-01～05，最基础版本，账户体系最后做）
- 最基础版：邮箱+密码注册/登录、会话恢复/刷新、退出/切换账号
- 防重复提交、错误分类（密码错/超时/限流）、过期重认证引导
- 退出清空本地凭证/预览/问答缓存；完整账户+项目数据隔离在 Vault 侧实现（§4）
- 依赖：Vault 账户接口（契约最后冻结）

### M6 — 端到端联调与验收（对齐需求书第 8 节）
- 逐项过验收场景：注册登录退出、采集普通网页（8 条会议+表格）、采集 ChatGPT 两轮、用途授权分离、连续提问并保存、不确定结果处理
- 额外链路验收：真实 ChatGPT 内容 → 归档 → EverOS 抽取 → 候选审核 → 正式记忆可见
- 网络断言：预览/取消不外发；模拟超时/重复点击/部分成功/服务重启

### M7 — 打包 CRX 与发布（Web Store 公开上架）
- 生产构建、生成 **CRX3**（`chrome --pack-extension` 或 `crx` 工具）
- 私钥 `.pem` 托管与轮换（不进仓库）
- **Chrome Web Store 公开上架**

## 4. MEMO Vault 侧改造（B 线，需并行排期）

| 模块 | 内容 | 优先级 |
| --- | --- | --- |
| 账户/认证 | 注册/登录/刷新/退出、限流、密码哈希；本期先做**最基础账户能力**，完整账户+项目全链路数据隔离最后再考虑（当前仅本地 owner 会话，非多用户） | P0，阻塞所有入库 |
| Data/Agent Vault 接收 | `web_page`/`agent_conversation` 写入契约、鉴权、幂等、回执与状态查询；与 UMIF/Knowledge 的映射 | P0 |
| 插件来源适配 | 网页消息 → UMIF 投影；复用抽取/候选/正式记忆链路；跳转 Vault 审核页 | P1 |
| Agent Chat 扩展 | 支持材料快照/引用、来源编号、上下文预算；流式与停止能力实测 | P1 |
| 服务独立性 | 评估"Vault 故障时模型问答仍可用"（需独立 Agent 入口，否则列为阻塞项） | P1 风险项 |

## 5. 关键决策点（2026-11-20 已确认）

1. 新仓库名与位置：`/root/memo-plugins`（已建，与 EverOS 同级）
2. 扩展构建框架：**WXT**（已选定，M0 已采用；与备选方案对比见下表）
3. 身份服务：**Vault 内新建最基础账户体系**；完整账户隔离与权限最后再考虑，本期登录注册只做最基础版本
4. CRX 分发方式：**Chrome Web Store 公开上架**
5. 开发顺序：M0 已完成 → **ChatGPT 对话抓取 → 浏览器普通网页抓取 → 对话 Agent + 用户登录**；每步同步考虑 Vault 端接口实现

### 构建框架对比：WXT vs Vite + vite-plugin-web-extension

| 维度 | WXT | Vite + vite-plugin-web-extension |
| --- | --- | --- |
| 定位 | 专为浏览器扩展的一体化框架 | Vite 插件，需手工拼装更多配置 |
| manifest 生成 | 自动生成并校验（权限、入口、action） | 需在配置中手工维护 |
| 多入口开发 | 自动识别 background/content/sidepanel/popup | 需分别配置每个入口 |
| HMR / 开发体验 | 内置热更新、自动拉起浏览器 | 依赖 Vite HMR，扩展热重载需额外处理 |
| 跨浏览器 | 原生支持 Chrome/Firefox 等 | 需自行处理差异 |
| 生态 / 维护 | 活跃、文档完善、约定优于配置 | 成熟但更底层、更灵活 |
| 结论 | **已选**：起步快，适合快速产出可演示物 | 备选：更可控，但初期成本高 |

> 两者底层都基于 Vite；WXT 本质是"Vite + 扩展专用约定与工具链"的封装。

## 6. 开发进展

### 2026-11-20 — M0 骨架完成

- 新仓库已建立：`/root/memo-plugins`（与 EverOS 同级，独立 Git 仓库）
- 技术栈落地：WXT 0.21.5 + TypeScript 5.9.3 + React 19.3.1 + Vite 8.3.8（MV3）
- 已实现最小链路：**侧栏(sidepanel) ⇄ 后台(service worker) ⇄ 页面按需注入**
  - `entrypoints/background.ts`：消息中枢；`chrome.sidePanel.setPanelBehavior({ openPanelOnActionClick: true })`；点击图标触发 `activeTab + scripting.executeScript` 注入 `snapshotPage`
  - `entrypoints/sidepanel/`：React 应用（`App.tsx` 演示"采集当前页"按钮与结果展示）
  - `src/core/messages.ts`：侧栏 ⇄ 后台消息契约（`CAPTURE_ACTIVE_TAB`）
- 权限（最小化）：`activeTab`、`scripting`、`sidePanel`、`storage`；未声明 broad `host_permissions`
- 图标：`public/icon/icon-{16,32,48,128}.png` 已生成
- 验证通过：`npm install` + `wxt prepare` 类型生成 ✅；`npm run compile`（tsc）✅；`npm run build` ✅（产物 `.output/chrome-mv3/`，约 228 KB）
- 生成的 `manifest.json` 正确：MV3、`side_panel.default_path`、`action` 工具栏按钮、4 项最小权限
- Git：初始提交 `dd6e878`（master）

**本地加载测试**：`npm run dev` 后，在 `chrome://extensions` 开启开发者模式 →「加载已解压的扩展程序」→ 选择 `.output/chrome-mv3`；点击工具栏图标打开侧栏，点「采集当前页（演示）」验证链路。

**下一步（M1）**：ChatGPT 对话抓取（content script + 分支识别 + 预览删选，纯前端优先）。

## 7. 相关文档

- 需求说明书：`docs/MEMO Plugins 需求说明书.md`
- 技术方案初稿：`docs/MEMO Plugins 技术方案与开发计划.zh-CN.md`
- Vault 授权/API/MCP：`docs/memo-vault-authorization.md`
- 项目结构指南：`MEMO_Vault_Guide.README.md`
- 用户全局配置与背景索引：`/root/我的笔记/全局配置.md`
- Agent Chat 现有接口：`src/everos/entrypoints/memo_vault/routes/agent_chat.py`、`agent_chat_service.py`
- Vault OpenAPI：`docs/memo-vault-openapi.json`
