# 对话 Agent（本地模型）

在 MEMO Vault 侧边栏的“ADP / ATIF 导出 Beta”后选择“对话 Agent”。顶部选择项目空间，左边新建或选择会话，底部选择模型或 Agent 并输入消息；Enter 发送，Shift+Enter 换行。左侧会话右边的删除图标可删除会话；确认后会同时从数据库删除该会话的全部消息，正在生成的会话需等待完成。模型与 Agent 下拉框独立选择：基座、`-o` OpenHands Adapter、`-s` SWE Adapter、`-a` AgentLab Adapter；当前支持 Default、OpenHands、SWE 和 AgentLab 文本对话。附件图标暂不可用。

会话和消息写入当前 Vault 数据目录的 `vault.sqlite3`，按真实项目关联；列表只展示当前顶部所选项目中由此功能创建的对话；新会话归属于创建时选择的项目空间。默认不把项目文件或记忆送给模型，也不会执行模型生成的代码或浏览器动作。选择 OpenHands 会运行真实 OpenHands SDK；目前不提供文件、终端或网页工具，运行详情显示真实框架事件和模型输出。选择 Default 则直接运行所选模型。SWE-agent 使用真实的 DefaultAgent.run 文本对话适配，不启用文件、终端或浏览器工具；模型回复由适配层作为文本结果，并触发 SWE-agent 的退出动作，该动作不是模型生成的工具调用。AgentLab 使用 MostBasicAgent.get_action；无网页对话模式由适配器构造结束动作，该动作不是模型生成，不启动浏览器、不执行网页动作。因为 AgentLab 原生提示面向网页动作，文本模式会在模型桥将其转换为普通问答提示；因此不能将该模式视作网页动作或训练协议兼容性测试。旧消息的 Agent 名称仅表示当时选择的 Adapter。普通对话超过 token 预算时移除较早消息并提示；OpenHands / SWE / AgentLab 的框架消息超过预算时直接报错，避免静默丢失系统指令。

AgentLab 使用 `/root/EverOS/.memo-vault/agent-frameworks/envs/agentlab-py312/bin/python`（可用 `MEMO_AGENTLAB_PYTHON` 覆盖）。SWE 使用 `/root/EverOS/.memo-vault/agent-frameworks/envs/sweagent-py312/bin/python`（可用 `MEMO_SWE_PYTHON` 覆盖）。OpenHands 使用 `/root/EverOS/.memo-vault/agent-frameworks/envs/openhands-py312/bin/python`（可用 `MEMO_OPENHANDS_PYTHON` 覆盖），每轮启动一个 SDK 子进程，结束后释放；对话历史从数据库重建。模型 worker 首次发送时启动，默认使用 CUDA + NF4 4-bit，GPU 加载时显存不足或缺少量化库则尝试 CPU。首次加载及 CPU 推理可能较慢。当前配置：

- 模型目录：`/root/EverOS/.memo-vault/model-weights-20261113/`，包含 `qwen35-08b`、`openhands`、`sweagent`、`agentlab`；可通过 `MEMO_AGENT_WEIGHTS` 覆盖。
- 推理 Python：`/root/EverOS/.memo-vault/agent-training/envs/qwen35-inference-py312/bin/python`；可通过 `MEMO_AGENT_PYTHON` 覆盖。该环境应能导入 PyTorch、Transformers、PEFT 和 bitsandbytes。
- `MEMO_AGENT_DEVICE=cpu` 可强制 CPU；`MEMO_AGENT_CPU_THREADS` 可调整 CPU 线程；`MEMO_AGENT_MAX_NEW_TOKENS` 可调整输出上限（默认 256）。这些变量需在启动 Vault 后端前设置。
- 接口和会话使用原有本地 owner 认证及 CSRF；单模型 worker 串行处理请求。错误会保存在消息中，不会替换为虚假回答。

后端代码变更后需重启 Vault API；Vite 开发前端会自动更新。不要移动或覆盖权重文件。模型用固定路径映射，不接受页面提交的任意本地路径。


### 后台生成

发送消息后，服务端在后台生成回复，页面可以切换会话、项目或其他功能；回到会话时会自动刷新状态和结果。会话列表会标记后台生成中的会话。不同会话可分别提交任务，当前模型运行进程一次处理一个任务，其余任务等待排队。同一会话的回复完成前不能再次发送或删除该会话。

生成任务依赖本机 Vault 后端持续运行；关闭或重启后端会中断尚未完成的任务，消息会标记为失败，可重新编辑发送。关闭浏览器页面不会中断后端任务。
