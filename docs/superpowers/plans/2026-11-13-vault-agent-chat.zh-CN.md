# 对话 Agent 页面与本地 Adapter 推理开发计划

> 本文供审核；审核通过前不实施功能代码。执行以项目实际环境为准，不改写现有模型权重。

**目标：**在 MEMO Vault 的“ADP / ATIF 导出 Beta”后增加“对话 Agent”，支持项目空间内的持久会话、聊天，以及 Qwen3.5-0.8B 基座和三个已训练 Adapter 的实际推理。

**现有基础（2026-11-13 实查）：**前端为 React 19 + Vite + TypeScript，导航和项目状态在 `apps/memo-vault-ui/src/App.tsx`，样式在 `styles.css`；已有 `getProjects()` 和 owner 会话认证。后端是 `src/everos/entrypoints/memo_vault/app.py` 中的本地 FastAPI，`VaultStore` 使用 SQLite。当前 `.venv` 的 PyTorch 为 CPU 版本，没有 PEFT、bitsandbytes 或 LLaMA-Factory；机器 GPU 为 RTX 3050 4 GiB，检查时约 2.8 GiB 空闲。以下路径均存在：

- 基座：`.memo-vault/model-weights-20261113/qwen35-08b/`（含约 1.7 GB 权重）。
- Adapter：`.memo-vault/model-weights-20261113/openhands/`、`sweagent/`、`agentlab/`。
- 基座版本：`Qwen/Qwen3.5-0.8B`，revision `2fc06364715b967f1860aea9cf38778875588b17`；不能从服务端 Adapter 配置内的 `/data/...` 路径推断本机位置。

## 范围与关键决定

1. 页面借鉴参考图的“项目空间 + 会话列表 + 对话区 + 底部输入框”，同时沿用项目现有浅灰背景、白色卡片、蓝色强调、圆角和文字层次；不添加参考图中暂不适用的 MemoryLake、用户身份、虚构记忆比较按钮。保留附件图标，禁用并提示“附件功能即将支持”，第一阶段不接受或存储附件。
2. 项目选择直接复用 `/api/v1/projects` 返回的真实项目。项目仅决定会话归属和筛选，不默认读取该项目的记忆、文件或自动提供 RAG；空项目时给出明确提示。
3. 左侧 Sessions 是**本功能新建的聊天会话**，展示所有项目的聊天，可切换当前项目筛选、按标题搜索、新建及选择会话；不将历史导入的第三方归档会话误当成本功能对话。消息和会话存于 Vault 当前数据目录的 SQLite，刷新和服务重启后保留。会话绑定创建时项目，切项目后打开该项目的会话或新建，禁止无提示地改写已有会话归属。
4. 模型和 Agent 为一一映射的四个可见选项，两个下拉框双向同步；后端也验证匹配，只接收可信白名单，不由浏览器指定文件系统路径：

| 模型显示 | Agent 显示 | 实际调用 |
|---|---|---|
| Qwen3.5-0.8B | Default Agent | 原始基座 |
| Qwen3.5-0.8B-1 | OpenHands | 基座 + openhands Adapter |
| Qwen3.5-0.8B-2 | SWE | 基座 + sweagent Adapter |
| Qwen3.5-0.8B-3 | AgentLab | 基座 + agentlab Adapter |

名称 `-1/-2/-3` 为 UI 别名，非三个不同基座模型。允许在同一会话切换模型；每条助手消息记录实际选择的模型/Agent、运行状态和版本，历史消息不回填成当前选择。为避免旧消息显示混乱，请求时以该次选择固定路由。
5. 这期只实现文本模型与 Adapter 的真实加载、对话推理及切换；OpenHands/SWE/AgentLab 是 Adapter 路由，不表示框架或工具已运行。模型生成的 `<function>`、浏览器动作等按文本展示，绝不自动执行。三套训练数据/模板与真实框架兼容性尚未验证；不能把可回复或低 loss 描述成框架能力通过。
6. 候选架构 A（推荐）：FastAPI 主服务负责权限、会话和统一调用；单独启动本地模型 worker，利用 Transformers + PEFT 显式加载本机基座、按需启用一个 Adapter，以本地接口或受控子进程连接。四个选项共用基座，单请求串行、逐个切换 Adapter，避免多个模型常驻 4 GiB 显卡；进行 CPU 加载/推理兜底与显存实测。候选 B：每个选项独立模型服务，隔离较好但显存与进程开销更大，不作为本机默认。最终实现前先做小规模 GPU/CPU 可行性验证；若本机无法加载，保留错误信息和配置说明，不能用其他模型或假回复冒充成功。
7. 完整会话保存在本地；请求使用受控的历史消息窗口，提供剩余上下文不足提示或明确截断最老消息，保留当前用户输入，不静默抹掉；配置默认生成长度、超时和历史 token 预算并可测试。流式优先（SSE 或现有项目可维护方案），但 worker 若不支持则先以单次回复实现，仍须明确显示加载、生成、失败和重试。用户实际体验不依赖声称模型已实现工具能力。

## 建议文件与职责

- 修改 `apps/memo-vault-ui/src/App.tsx`：导航项紧跟 ADP、挂载 `AgentChatPage` 并传入项目状态；避免对原页面做无关重构。
- 新建 `apps/memo-vault-ui/src/AgentChatPage.tsx`、`agentChatApi.ts`、`agentChat.css`：页面、API 类型和界面样式；复用 `ownerFetch` 及认证。
- 修改 `src/everos/entrypoints/memo_vault/app.py`：挂载 owner 保护的聊天路由、生命周期内安全启动/关闭模型服务；不阻塞事件循环。
- 修改 `src/everos/entrypoints/memo_vault/storage.py`：兼容现有数据的增量建表/迁移，新增 session、message 持久化；项目外键/查询范围与已有 identity 对齐。
- 新建 `src/everos/entrypoints/memo_vault/routes/agent_chat.py`、`agent_chat_service.py`、`agent_chat_contracts.py`：参数验证、会话操作、消息状态、推理编排。
- 新建独立 worker 模块/启动脚本及单独依赖说明，放入 `src/everos/entrypoints/memo_vault/agent_inference_worker.py`、`scripts/run_vault_agent_worker.sh`。是否使用独立虚拟环境、实际安装版本和启动命令以兼容性探针结果确定并固定；不盲目替换主 `.venv` 的 torch。
- 新建后端测试 `tests/unit/test_entrypoints/test_agent_chat.py`、独立 worker 测试 `tests/unit/test_entrypoints/test_agent_inference_worker.py`；前端测试采用项目当前可行的最小测试设施或浏览器交互验收。

## API 和数据草案

- `GET /api/v1/agent-chat/models`：返回四个固定 ID、显示名称、配对 Agent、就绪/不可用状态及可展示原因，不返回敏感绝对路径。
- `GET /api/v1/agent-chat/sessions?project_id=&q=`：项目可选、标题搜索及最近时间倒序；查询均属于当前 owner。
- `POST /api/v1/agent-chat/sessions`：`{project_id}`，后端确认项目存在；生成稳定 session ID 和标题。
- `GET /api/v1/agent-chat/sessions/{id}`：返回会话元信息和有序消息；不存在返回 404。
- `POST /api/v1/agent-chat/sessions/{id}/messages`：`{content, model_id, agent_id, request_id}`；服务端检查模型配对、项目、非空/长度及单会话并发，按 request_id 幂等；只传文本。返回已保存的 user、assistant 状态与回复；具体 streaming 若启用，采用可恢复的消息 ID 和事件状态。
- 会话标题默认由第一条用户消息生成安全短标题；空会话显示“新对话”。消息状态 `pending/completed/failed`，失败记录错误并支持用户重试，不伪装成模型回答。单会话一次只允许一个运行中请求，所有生成使用全局单 worker 锁；服务重启将未完成消息标为中断。
- 本期最小会话字段：`id, app_id, user_id, project_id, title, created_at, updated_at`；消息字段：`id, session_id, role, content, model_id, agent_id, status, request_id, created_at`。数据库迁移需可重复执行并保留原表；删除/重命名和跨项目移动不列为首期必需功能。

## 执行任务与验收

### 任务 1：模型环境可行性与权重核验

- [ ] 只读校验三份 Adapter、基座路径、配置及 SHA-256；检查训练模板与 tokenizer、推理依赖版本，明确是否可本机加载。权重损坏或版本不匹配时报告实际原因。
- [ ] 在独立环境/子进程做低资源真实探针：先基座，再分别加载并启用三个 Adapter，分别记录设备、依赖、耗时、峰值显存与错误；验证 `disable_adapter` 后确为基座，并检查选择的 Adapter 身份。避免改变运行中的 Vault 服务。
- [ ] 验证 GPU OOM、不可用时 CPU 可行性；GPU 与 CPU 均失败则明确阻塞，不输出虚假成功。不能只用 mock 证明模型可用。将可复现安装、启动、环境变量和资源要求写进文档。

### 任务 2：会话持久化与路由

- [ ] 新建 SQLite 表和幂等迁移，复用 `VaultStore`、现有 owner/CSRF 保护；校验项目存在、隔离用户/项目、持久化消息及每条模型信息。
- [ ] 实现会话列表、新建、详情、发消息、搜索和错误状态 API；使用测试用推理器，覆盖不存在项目/会话、错误模型配对、重复 request_id、并发、重启中断、消息顺序和失败重试。
- [ ] 执行相应 pytest，验证旧库升级、应用重启和既有路由不回归；防止把导入的第三方会话与本功能会话混淆。

### 任务 3：实际推理和 Adapter 管理

- [ ] 基座固定本地路径，Adapter 名称由后端白名单映射到本机绝对路径；基座与 Adapter 依次切换，不能发生前次 Adapter 残留、跨请求串用。默认基座运行需明确关闭全部 Adapter。
- [ ] worker 加载和推理放后台进程/线程，不阻塞 FastAPI；串行/超时/取消处理，记录就绪状态，错误返回给页面。长上下文和 max_new_tokens 明确受限，原始模型、Adapter、Tokenizer 的路径与模板使用任务 1 已验证的设置。
- [ ] 单测覆盖错配、路径注入、Adapter 加载失败和并发竞争；真实 smoke 用相同简短提示分别调用四种模式并保存加载信息和结果，检查每次实际启用的 Adapter 身份。模型输出只展示，不执行。

### 任务 4：聊天页面和交互

- [ ] 先阅读并复用项目现有样式与组件，侧导航在 ADP 后增加“对话 Agent”；新页面顶部为项目选择；内部左侧 Sessions、右侧消息与底部输入框。宽屏保持列表与聊天并列，窄屏列表折叠或切换，保留键盘可访问名称与焦点。
- [ ] 模型与 Agent 下拉按表双向绑定；项目变更不篡改已存会话。实现新建、搜索、选择、发送、消息加载、错误及重试，Enter 发送、Shift+Enter 换行。聊天无记录时显示简洁欢迎态；附件图标禁用并说明。
- [ ] 使用真实 API 校验刷新后会话仍在、项目筛选和四种绑定；模型状态不可用时不伪装成功。Vite 构建、浏览器桌面/窄屏实测、已有页面导航回归。

### 任务 5：整体验证与交付

- [ ] 在不破坏用户现有服务和数据前提下，按项目启动方式完成端到端：选择项目 → 新建聊天 → 四种模型各实际推理 → 切回基座核实 Adapter 关闭 → 刷新恢复会话 → 模拟模型不可用。
- [ ] 记录真实硬件/依赖、完整启动命令、模型下载及路径覆盖方法、实际可用选项和已知性能问题；报告哪些真实探针通过、哪些因显存或依赖未通过。附件上传、外部工具执行和框架接入明确留待后续。

## 审核点

请重点审核：①两个下拉双向联动；②Sessions 只包含本功能创建的会话、按项目归属；③附件本期只显示禁用入口；④先实现文本推理和 Adapter 调用，不执行 Agent 工具；⑤本机 4 GiB 显存下优先单 worker、必要时 CPU 兜底。
