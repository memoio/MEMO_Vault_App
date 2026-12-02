# 对话 Agent 接入真实框架实施计划

> 状态：待审核；本文件是设计和实施计划，不代表框架、接口或工具已经接入。
> 面向实施者：按 `superpowers:executing-plans` 分阶段执行，先完成兼容性探针；本计划不授权自动提交、部署或替换现有环境。

**目标：**不要求用户提供 GitHub 仓库或网页，选择 OpenHands、SWE-agent 或 AgentLab 后，每一轮对话均由所选真实框架运行并严格调用前端选定的 Qwen3.5-0.8B 基座或任一 Adapter；页面可核对框架参与情况与可用工具，失败明确展示。

**架构：**保留 FastAPI + SQLite + React 和现有模型子进程；将框架和模型解耦，FastAPI 后台任务把消息发送给各自独立 Python 环境的框架 worker。框架 worker 调用仅本机可访问的模型桥接层，由现有单模型 worker 在锁内按请求中的 model_id 选择基座或指定 Adapter，再返回真实模型输出。框架事件持久化并向页面增量展示；不提供仓库或网页时，不声称已经访问项目或网站。

**技术：**Python 3.12、FastAPI、SQLite、React、Transformers、PEFT；隔离环境中的 OpenHands SDK、SWE-agent、AgentLab/BrowserGym；按实际需要配置 Docker 与 Playwright Chromium。所有版本先做候选安装与探针，兼容后记录版本锁；当前并未证明任一框架与现有 Adapter 的提示、动作或多轮对话兼容。

**关联文档：**`docs/vault-agent-chat.zh-CN.md`；历史 GitHub 任务计划 `docs/superpowers/plans/2026-11-16-vault-github-agent-tasks.zh-CN.md` 不属于此次实施范围。本文自包含设计规格与实施步骤。

## 一、目标、非目标与现状

### 用户可见目标

1. Default 保持无框架直接文本聊天，并使用前端选定的模型；OpenHands、SWE、AgentLab 选择时，所选真实框架负责调度前端选定的模型，不能偷偷退回直接聊天。
2. “框架”和“模型”两个下拉框由用户独立选择：四个框架选项均可搭配四个模型选项，共 16 种组合。无论先选择哪个下拉框，另一个下拉框都不自动切换。前端提交两个独立 ID，后端和框架严格使用收到的 model_id，不根据框架名称改写；不支持的协议必须如实报错，不自动更换模型。跨框架 Adapter 的效果和兼容性需要实测，不预先保证。
3. 无仓库、无 URL、无外部工具环境时，普通消息仍通过框架处理。是否使用无工具的框架原生接口、最小中性环境或自定义接入层，需要由探针确认；不在未经验证时保证 SWE-agent / AgentLab 的普通对话一定可用。当前实现不可直接展示为已启用。
4. 框架未安装、初始化失败、模型桥不可用或解析失败时展示明确错误、保留日志和失败状态；禁止 fallback 为直接模型或静默以手写代理冒充该框架。
5. 任意一次普通对话无需强制调用工具；页面标明实际工具调用次数。第一版默认不授予主机文件、shell、网络或浏览器操作能力；框架若强制需要环境，使用隔离的空环境，仅开放实现正常对话所必需的接口。需要真实工具的演示/评测在后续以单独授权与沙箱实现，本次不处理用户仓库、网页或 GitHub 授权。
6. 保持现有后台执行、会话搜索/改名/删除、owner 认证和项目隔离；正在运行的会话不能删除；可在等待中切换会话或页面。
7. 多轮对话保留用户、助手及框架所需历史；切换框架或模型不得复用不兼容的框架内部状态，不丢失或悄悄改写用户历史。

### 当前代码事实

- `src/everos/entrypoints/memo_vault/agent_chat_service.py` 的 `MODELS` 与 `resolve_model` 强制 model_id/agent_id 一一绑定；现有会话消息记录模型/Agent、状态、request_id。
- `routes/agent_chat.py` 的 `send` 创建消息并在后台调用 `AgentRuntime.generate(agent, history)`；其实际运行逻辑未调用任何 Agent 框架。
- `agent_chat_runtime.py` 使用单进程与 `asyncio.Lock` 串行推理；`agent_inference_worker.py` 加载基座和三个 PEFT Adapter，根据 agent 切换后调用 `model.generate`。现有输入上限 2048 token、默认输出 256 token；对 Agent 工具/系统提示可能不够，需实测并明确长上下文处理。
- 训练报告表明 OpenHands 训练来源为 CodeAct 轨迹转换数据；SWE 的上游工具/版本尚需核实；AgentLab 历史源码为 `8488c564eea0525aaff5dea189bb03a9b529546e`，BrowserGym 为 `27a90ce815098f43414e93491e06907af468e45b`，只验证过预设回复短测，不能视为 Adapter + 框架已兼容。详见 `reports/2026-11-13-openhands-sweagent-training-analysis.zh-CN.md` 与训练计划。

### 不在本期

GitHub、仓库克隆、外部网页访问、真实项目/附件、对外多用户服务、公开 OpenAI 兼容 API、自动安装系统依赖、任意宿主命令执行、真实任务成功率承诺。后续可在框架确实运行的基础上另行扩展。先前临时测试文件与模型效果比较不作为本期产品功能；只用最小隔离探针验证本期链路。

## 二、页面交互方案

```text
┌───────────────────────────────────────────────────────────────────────┐
│ 对话空间  Chat in [个人空间 ▾]                                       │
├────────────────┬──────────────────────────────────────────────────────┤
│ Sessions       │ 会话名称                              框架：已就绪 │
│ ＋ 新建对话    │                                                      │
│ 搜索会话       │ 用户：你好，请介绍一下你的作用。                    │
│                │                                                      │
│ 研究记录       │ OpenHands：……                                       │
│ 问答记录 ●     │                                                      │
│                │ ▸ 本轮运行详情                                      │
│                │   框架：OpenHands SDK · 版本 ...                    │
│                │   模型：Qwen3.5-0.8B + OpenHands Adapter            │
│                │   模型调用：1 次   工具调用：0 次                    │
│                │   ▸ 查看模型输出/框架事件                           │
│                ├──────────────────────────────────────────────────────┤
│                │ 输入消息……                                          │
│                │ [OpenHands ▾] [Qwen3.5-0.8B-1 ▾]             [发送]   │
└────────────────┴──────────────────────────────────────────────────────┘
```

- 可选框架：Default、OpenHands、SWE-agent、AgentLab；模型下拉始终显示 `Qwen3.5-0.8B`、`Qwen3.5-0.8B-1`、`Qwen3.5-0.8B-2`、`Qwen3.5-0.8B-3`。选择其中一个控件不改变另一个控件；首次进入默认 Default + 基座。所有组合均可提交，若实际协议不兼容则显示该组合的错误，不自动改选模型。
- 框架可用状态：`待检测 / 可用 / 不可用`。不可用时仍可看原因，不能声称已启用；正在后台处理时显示排队/运行。
- 事件面板显示真实 `framework_started`、`model_requested`、`model_output`、`framework_completed` 和错误；绝不推断 SDK 是否运行。工具次数来自真实事件，零次时显示“本轮未调用工具”。日志按容量和敏感性限制，不将配置、私有环境变量或凭据输出。
- 多轮固定每条消息真实运行时 `framework_id`、`model_id` 和版本；当前页面切换只影响新一轮。框架变更时新建独立框架实例并发送经验证的对话历史，明确区分上下文续接与不兼容框架状态续接。

## 三、可提前执行的下载和安装

以下是 **WSL 本机**的候选安装命令，只安装框架软件，不修改 `/root/EverOS/.venv`、现有 `qwen35-training` 推理环境、模型或 Adapter。它们不会接入 EverOS，也没有经过本机兼容性验证；后续会根据探针决定固定版本。下载可能较大，尤其 AgentLab 及其 PyTorch 依赖；请先检查剩余磁盘和网络。Python 3.12 已在当前环境检查为 `3.12.3`。如某步失败，保留错误，不要继续假设安装成功。

### 3.1 预检查

```bash
cd /root/EverOS
python3.12 --version
python3.12 -m venv --help >/dev/null && echo 'venv 可用'
df -h /root/EverOS
git --version
command -v docker && docker version
```

Docker 检查失败不影响先下载 Python 包，但后续若某框架实际需要容器环境会阻塞该路径；不建议直接在宿主机运行不受控的模型生成命令。AgentLab 的浏览器只用于之后的兼容性探针，此期不开放用户网页。

### 3.2 创建三个互不干扰的候选环境

请逐行运行；如果某个环境已存在，命令会报错并停止本行，不覆盖已有环境。重复运行时跳过已成功创建的环境，不要手动删除已有目录。

```bash
mkdir -p /root/EverOS/.memo-vault/agent-frameworks/envs

test ! -e /root/EverOS/.memo-vault/agent-frameworks/envs/openhands-py312 && python3.12 -m venv /root/EverOS/.memo-vault/agent-frameworks/envs/openhands-py312

test ! -e /root/EverOS/.memo-vault/agent-frameworks/envs/sweagent-py312 && python3.12 -m venv /root/EverOS/.memo-vault/agent-frameworks/envs/sweagent-py312

test ! -e /root/EverOS/.memo-vault/agent-frameworks/envs/agentlab-py312 && python3.12 -m venv /root/EverOS/.memo-vault/agent-frameworks/envs/agentlab-py312
```

### 3.3 OpenHands SDK

官方说明要求 SDK 和 tools 一起安装以保持版本匹配；这是当前 SDK 候选，不等同于训练数据实际生成时的旧 CodeAct 版本。

```bash
/root/EverOS/.memo-vault/agent-frameworks/envs/openhands-py312/bin/python -m pip install --upgrade pip
/root/EverOS/.memo-vault/agent-frameworks/envs/openhands-py312/bin/python -m pip install --upgrade openhands-sdk openhands-tools
/root/EverOS/.memo-vault/agent-frameworks/envs/openhands-py312/bin/python -m pip check
/root/EverOS/.memo-vault/agent-frameworks/envs/openhands-py312/bin/python -c 'from openhands.sdk import LLM, Agent, Conversation; from openhands.tools.terminal import TerminalTool; print("OpenHands SDK 导入成功")'
/root/EverOS/.memo-vault/agent-frameworks/envs/openhands-py312/bin/python -m pip freeze > /root/EverOS/.memo-vault/agent-frameworks/openhands-candidate-freeze.txt
```

可选的沙箱 workspace/server 包不在这里提前安装：确认该 SDK 版本的运行方式后，按官方版本匹配要求再共同安装。当前只导入、未运行工具，也未连接本地模型。

来源：[OpenHands SDK 安装说明](https://github.com/OpenHands/docs/blob/main/sdk/getting-started.mdx)。

### 3.4 SWE-agent

官方推荐源码安装；在独立目录克隆，仅当目标不存在时执行。不能从这里推断其版本与 SWE-smith 训练轨迹一致。

```bash
mkdir -p /root/EverOS/.memo-vault/agent-frameworks/src

test ! -e /root/EverOS/.memo-vault/agent-frameworks/src/SWE-agent && git clone https://github.com/SWE-agent/SWE-agent.git /root/EverOS/.memo-vault/agent-frameworks/src/SWE-agent

/root/EverOS/.memo-vault/agent-frameworks/envs/sweagent-py312/bin/python -m pip install --upgrade pip
/root/EverOS/.memo-vault/agent-frameworks/envs/sweagent-py312/bin/python -m pip install --editable /root/EverOS/.memo-vault/agent-frameworks/src/SWE-agent
/root/EverOS/.memo-vault/agent-frameworks/envs/sweagent-py312/bin/python -m pip check
/root/EverOS/.memo-vault/agent-frameworks/envs/sweagent-py312/bin/sweagent --help

git -C /root/EverOS/.memo-vault/agent-frameworks/src/SWE-agent rev-parse HEAD
/root/EverOS/.memo-vault/agent-frameworks/envs/sweagent-py312/bin/python -m pip freeze > /root/EverOS/.memo-vault/agent-frameworks/sweagent-candidate-freeze.txt
```

若目标仓库已存在，先用 `git -C ... status --short` 和 `git -C ... rev-parse HEAD` 检查，不要覆盖或自动更新。探针通过后记录 commit、安装的包版本以及若用 Docker 的镜像 digest；`pip freeze` 是候选快照，并非已经验证的锁文件。暂不拉取 SWE Docker 镜像，避免在尚未确定兼容版本时下载错误镜像。

来源：[SWE-agent 源码安装](https://github.com/SWE-agent/SWE-agent/blob/main/docs/installation/source.md)。

### 3.5 AgentLab 和 Chromium

历史训练方案引用固定 AgentLab commit `8488c564eea0525aaff5dea189bb03a9b529546e`；实际 AgentLab 动作短测使用继承系统包的环境，固定了下列关键依赖，但 `pip check` 有冲突，且没有完整可复刻的锁文件。独立 BrowserGym 0.14.4 短测是另一套环境；本节 AgentLab 使用 `browsergym==0.14.2`，不要混用。详见 `2026-11-09-vault-agentlab-qwen35.zh-CN.md` 第 10.4 节。以下是隔离环境中的候选安装，尚未验证成功，不保证重现历史环境或 Adapter 兼容性。

若先前的 pip 安装仍在运行，先按 Ctrl+C 并等进程退出。按顺序逐条执行，任何一步失败时停止。新服务器先准备 Python 3.12（包含 `venv` 和 `ensurepip`）和 Git，并按实际部署位置替换下方绝对路径。

**新服务器准备源码和环境：**下面仅在目标不存在时创建；目标已存在时先检查，不覆盖。克隆命令成功后才切换固定提交：

```bash
mkdir -p /root/EverOS/.memo-vault/agent-training/agentlab/upstream /root/EverOS/.memo-vault/agent-frameworks/envs

test ! -e /root/EverOS/.memo-vault/agent-training/agentlab/upstream/AgentLab && git clone https://github.com/ServiceNow/AgentLab.git /root/EverOS/.memo-vault/agent-training/agentlab/upstream/AgentLab && git -C /root/EverOS/.memo-vault/agent-training/agentlab/upstream/AgentLab checkout --detach 8488c564eea0525aaff5dea189bb03a9b529546e

test ! -e /root/EverOS/.memo-vault/agent-frameworks/envs/agentlab-py312 && python3.12 -m venv /root/EverOS/.memo-vault/agent-frameworks/envs/agentlab-py312

/root/EverOS/.memo-vault/agent-frameworks/envs/agentlab-py312/bin/python -m pip --version
```

如果环境已存在而 `pip --version` 报 `No module named pip`，先检查环境内容，再运行 `/root/EverOS/.memo-vault/agent-frameworks/envs/agentlab-py312/bin/python -m ensurepip --upgrade`。若目标已存在，上述 `test` 返回非零并跳过创建；检查其内容后继续，不要直接删除。历史源码使用可编辑安装，运行期间须保留该源码目录。

**核对源码：**已有源码先只读核查，不覆盖或切换；当前本机可直接从这里继续：

```bash
git -C /root/EverOS/.memo-vault/agent-training/agentlab/upstream/AgentLab rev-parse HEAD

git -C /root/EverOS/.memo-vault/agent-training/agentlab/upstream/AgentLab status --short
```

确认第一条输出为 `8488c564eea0525aaff5dea189bb03a9b529546e` 且第二条没有输出后，执行以下命令。现有 `agentlab-py312` 已补装 pip；安装使用 pip 默认缓存，以便重试时复用已完成的下载，缓存和安装本身均会占用磁盘空间。固定历史关键版本可以减少 litellm 和 transformers 回溯；`transformers==4.55.0` 来自固定 AgentLab 源码的 `uv.lock`，并非已确认的历史实际安装版本。此命令不使用完整锁文件，不保证其他依赖不会回溯，也不保证安装成功。

```bash
/root/EverOS/.memo-vault/agent-frameworks/envs/agentlab-py312/bin/python -m pip install --prefer-binary -e /root/EverOS/.memo-vault/agent-training/agentlab/upstream/AgentLab \
  'browsergym==0.14.2' 'playwright==1.44.0' 'anthropic==0.62.0' \
  'litellm==1.75.3' 'transformers==4.55.0' 'gradio==5.41.1' 'mcp==1.10.1' \
  'pydantic==2.11.7' 'browsergym-workarena==0.4.3' 'weblinx-browsergym==0.0.3'

/root/EverOS/.memo-vault/agent-frameworks/envs/agentlab-py312/bin/python -m pip check

/root/EverOS/.memo-vault/agent-frameworks/envs/agentlab-py312/bin/python -c 'import agentlab, browsergym.core; print("AgentLab 和 BrowserGym core 导入成功")'
```

依赖检查和导入成功后再下载 Chromium。将浏览器放在框架目录内，后续运行也要设置相同的 `PLAYWRIGHT_BROWSERS_PATH`；下载会额外占用磁盘空间。

```bash
export PLAYWRIGHT_BROWSERS_PATH=/root/EverOS/.memo-vault/agent-frameworks/playwright-browsers

/root/EverOS/.memo-vault/agent-frameworks/envs/agentlab-py312/bin/python -m playwright install chromium

/root/EverOS/.memo-vault/agent-frameworks/envs/agentlab-py312/bin/python -m pip freeze > /root/EverOS/.memo-vault/agent-frameworks/agentlab-candidate-freeze.txt
```

`pip freeze` 是候选快照，只有命令成功后才能用于记录安装结果；浏览器系统共享库还可能需要另行处理。旧 pip 缓存可能由多个项目共用，先用 `python -m pip cache info` 查看，不自动清除。

### 3.6 镜像和离线说明

命令使用用户当前 pip 配置的索引；如果清华镜像缺包，可对失败的对应安装命令临时附加 `-i https://pypi.org/simple` 重试，不修改全局 pip 配置。网络限制时可保留错误信息。以上命令均需访问包源或 GitHub，Chromium 使用 Playwright 的下载源；没有访问能力时不视为安装成功。安装命令是预备步骤，不负责下载 Qwen/Adapter，也不会启动训练。

## 四、目标架构与数据流

```text
React：框架 + 模型 + 消息
   │
   ▼
FastAPI owner/CSRF → SQLite pending 消息 + run
   │
   ├─ default → 前端选定模型（无框架纯聊天）
   └─ selected framework → 框架独立子进程 / 统一事件协议
        │ OpenHands / SWE / AgentLab 真正执行自己的对话入口
        │
        ├─ 输入：用户消息 + 可兼容的完整对话历史
        ├─ 工具：本期默认无宿主文件、shell、外网、网页权限
        └─ 框架调用本地模型桥 → 原单模型 worker 串行
                                  ├─ base：禁用 Adapter
                                  └─ adapter：显式选择所选权重
        ↓
   原始输出 + 框架事件 + 最终消息持久化 → 前端轮询
```

框架与模型独立选择映射：

| framework_id | 可选 model_id | 说明 |
|---|---|---|
| default | qwen / qwen-1 / qwen-2 / qwen-3 | 无框架，调用所选模型 |
| openhands | qwen / qwen-1 / qwen-2 / qwen-3 | OpenHands 框架 + 前端选定模型 |
| swe | qwen / qwen-1 / qwen-2 / qwen-3 | SWE-agent 框架 + 前端选定模型 |
| agentlab | qwen / qwen-1 / qwen-2 / qwen-3 | AgentLab 框架 + 前端选定模型 |

模型 ID 映射固定：`qwen` = 基座，`qwen-1` = OpenHands Adapter，`qwen-2` = SWE Adapter，`qwen-3` = AgentLab Adapter。框架不得覆写 model_id。

模型服务建议使用仅 `127.0.0.1` 绑定的桥接进程，或受控进程内 RPC；框架 Python 版本隔离，禁止暴露公开端口。API 表面若采用 OpenAI 风格，仅实现并测试实际需要的请求/响应字段；必须明确 `tools`、tool_calls、streaming、stop、错误返回是否支持，不得声称完整兼容。模型桥只能接受白名单模型和长度，携带内部随机认证；每次生成请求单次锁内选择 Adapter、推理和返回。未适配的消息类型报错，禁止把结构化工具调用无依据包装成成功结果。

连续多轮：SQLite 按消息和运行事件记录真实框架、model_id、版本、会话/轮次、真实原始输出、终态。每次构建框架输入明确传入 system/user/assistant/tool 对应历史；不受支持的跨框架历史需明确提示并要求新会话，不能传错或静默忽略。需要框架原生持久态时，应将状态按 `(session_id, framework_id, model_id, version)` 隔离；重启恢复以验证支持为准，不支持时从保存的对话消息显式重建并给出限制。禁止多个任务串用相同框架内存状态。

无环境策略：优先探针框架支持不带外部工具的对话入口。SWE-agent 如要求 shell/repository，评估使用隔离的空临时目录和最小环境，以及安全的原生退出工具；AgentLab 如要求 BrowserGym observation，可使用隔离空白浏览器环境及明确的对话出口。必须确认仍由原生框架控制并能返回用户文本；无法完成则该框架标不可用、展示缺失点，不用模拟框架，也不把 `model.generate()` 当完成。浏览器仅访问其隔离空白内容，无外网/主机权限；无用户仓库和网页。

## 五、实现边界与文件规划

- `src/everos/entrypoints/memo_vault/agent_chat_service.py`：模型/框架有效组合，增加增量 schema 迁移与实际运行记录；保证旧数据可读取，旧消息默认只标“历史模型调用”，不能伪称真实框架参与。
- `src/everos/entrypoints/memo_vault/routes/agent_chat.py`：接收并校验框架与模型、创建异步运行记录、状态与事件查询；保留旧请求行为和权限。明确旧客户端语义，避免一声不响变成真实工具执行。
- `src/everos/entrypoints/memo_vault/agent_chat_runtime.py`、`agent_inference_worker.py`：将模型 ID 和框架解耦；设置长度及生成参数，单次锁内原子切换 Adapter；保留 Default 文本路径。
- 新建 `src/everos/entrypoints/memo_vault/agent_frameworks/`：`protocol.py` 定义请求/事件，`manager.py` 管理子进程和生命周期，`model_bridge.py` 模型桥，`openhands_worker.py`、`swe_worker.py`、`agentlab_worker.py` 分别在独立解释器中启动框架。
- `src/everos/entrypoints/memo_vault/app.py`：初始化与关闭框架管理器，服务重启将未完成运行标记中断并清理受控子进程。
- `apps/memo-vault-ui/src/AgentChatPage.tsx`、`ChatSelect.tsx`、`agentChat.css`：框架/模型选择、能力提示、运行详情和失败展示。
- 新增 `tests/unit/test_entrypoints/test_agent_framework_chat.py` 与框架探针/集成测试，扩展 `test_agent_chat.py`；文档 `docs/vault-agent-chat.zh-CN.md` 增补已验证的版本、安装、启动、日志和限制。

## 六、分阶段实施与验收

### 任务 0：版本与能力探针（阻塞后续真实接入）

- [ ] 使用第 3 节环境读取已安装包版本、`pip check`、Python、Docker/Chromium 状态，输出框架候选清单和日志，不覆盖已有推理环境。
- [ ] 检查每个框架实际 API、自然结束条件、对话历史、事件捕获、无仓库/网页运行要求、模型 provider 接口；OpenHands SDK 与历史 CodeAct 协议分开标注。
- [ ] 取各训练集真实样本核对系统提示、动作/停止格式与候选框架；AgentLab 重点逐项核对 DOM 观察、bid、动作与生成标签；输出差异、无法还原的版本及可行性。
- [ ] 使用确定性假模型做框架入口探针，确认框架真实实例、一次模型请求、可观测事件和正常终止；假模型仅用于检查框架接口，不是产品或真实模型验收。
- [ ] 在隔离沙箱使用真实基座及对应 Adapter 单轮探针，记录模型请求、实际输出、框架解析结果与资源；存在无法解决的协议不兼容时该框架单独阻塞，不以降级冒充。
- [ ] 将通过探针的版本、源码 commit、安装包快照、运行镜像 digest 和启动命令固定；如果与用户提前安装的候选不兼容，在新隔离环境中另选版本，不覆盖现有环境。

### 任务 1：独立框架/模型路由与模型桥

**接口约定：**`FrameworkSelection(framework_id, model_id)`，`ModelBridge.generate(model_id, messages, options) -> ModelOutput`；选择规则遵循第四节。`ModelOutput` 应包含实际文本、finish reason、错误和配置指纹。

- [ ] 测试四种框架和四种模型的全部 16 种选择均按前端原值路由，未知 framework_id 或 model_id 拒绝；旧消息和旧客户端仍可读取/对话。
- [ ] 测试基座→Adapter→基座切换、并发锁、超时和取消时不串用权重；输入超长、输出被截断、未支持结构化工具消息均返回明确错误或明确配置，不默默截断 system/tool。
- [ ] 修改模型运行协议；桥接口本机私有认证、请求体限制，禁止任意模型路径；验证模型输出与使用的 model_id 匹配。
- [ ] 运行 `.venv/bin/python -m pytest tests/unit/test_entrypoints/test_agent_chat.py tests/unit/test_entrypoints/test_agent_framework_chat.py -q`；真实本机模型 smoke：default、基座+框架桥、三 Adapter，记录可复现结果。模型不可用时明确阻塞真实验收。

### 任务 2：后台运行、事件和生命周期

**接口约定：**`FrameworkManager.run(run_id, framework_id, model_id, messages, emit)`；事件包含 `run_id`、单调 `seq`、`type`、payload；运行持久化绑定 session_id 和项目。

- [ ] 测试消息幂等、提交立即返回、两会话排队、重复请求、框架崩溃、取消、用户切换页面、服务重启、进行中删除保护及已完成会话级联删除。
- [ ] 在现有 SQLite 数据上增量迁移，旧历史可查询；记录实际事件与失败，不记录虚构的工具调用，避免输出无限增长。
- [ ] 子进程退出码、stderr 限额、超时和关闭处理；取消处理时确保不将后续任务或其他会话状态错误中止，锁和孤儿进程均可恢复。
- [ ] 完成 owner/CSRF 和所属会话校验，验证事件不能跨会话读取。单 worker 假设写明，不宣称多进程/多用户支持。

### 任务 3：OpenHands 真正接管对话

- [ ] 使用任务 0 固定的 OpenHands 版本，创建真实 Agent/Conversation 并配置本期可用工具为空或仅框架必要组件；记录真实调用事件。
- [ ] 普通消息“你好，请用一句话介绍自己”分别使用基座与 OpenHands Adapter，真实模型通过框架和模型桥返回；框架或模型失败明确标记。
- [ ] 连续两轮提问验证历史；框架未启动、缺包、模型桥错误时不能回退普通聊天；验证工具次数与实际事件一致。
- [ ] 按实际框架结果记录版本、请求、输出和日志。若无工具配置无法正常终止，则先解决框架配置或标为不可用。

### 任务 4：SWE-agent 真正接管对话

- [ ] 用固定 SWE-agent 验证无用户仓库的对话入口及自然结束；必要时在隔离空目录中运行，默认不提供宿主 shell、网络和文件写入。
- [ ] 如果框架必须通过环境的命令协议完成对话，先证明最小安全沙箱和终止动作可行，再接入；不能在主机无隔离执行生成的命令。
- [ ] 使用基座、SWE Adapter 做单轮与两轮真实模型调用；记录真实框架事件和模型输出；回答与训练协议不符、解析错误要明确失败。
- [ ] 如果经验证框架无法以该模式工作，标记 SWE 不可用并说明阻塞，不承诺此阶段已达成三框架全通。

### 任务 5：AgentLab 真正接管对话

- [ ] 检查 AgentLab agent/BrowserGym 是否允许无目标网页的消息、空白受限浏览器和模型 provider；验证有原生对话输出路径。
- [ ] 只用受控空白环境和真实框架实例；模型桥接观察和动作协议，禁止访问用户网站或主机网络。若框架无法不依赖观察工作，页面如实标注需要的最小运行环境。
- [ ] 基座和 AgentLab Adapter 各做一轮和连续两轮真实探针；将元素编号或动作协议不兼容记为失败，不以猜测动作执行。
- [ ] 不可用时记录原因及可复现日志；不得把自写的循环标为 AgentLab。

### 任务 6：前端与真实端到端

- [ ] 实现互不联动的框架/模型下拉（初始 Default + 基座）、可用性及运行详情；维持现有会话管理和后台行为。
- [ ] 测试每个选择发送相应组合；显示实际框架版本、模型、工具次数和失败；历史消息不误标；错误/加载/空状态、窄屏、键盘可用。
- [ ] 运行 `cd apps/memo-vault-ui && npm run build`；执行后端聊天和框架测试。真实 E2E 不允许仅用 mock：逐一测试全部 16 种框架与模型组合并记录真实成功或不兼容结果，三个真实框架各做一组多轮，以及切会话与重启中断。
- [ ] 更新 `docs/vault-agent-chat.zh-CN.md`，给出实际验证通过的版本、启动/重启命令、资源、已知限制与失败处理。未真实通过的框架展示不可用并列出原因。

## 七、通过标准

1. 选择 OpenHands、SWE-agent 或 AgentLab 发送消息后，有真实框架初始化和模型调用证据；框架失败时无静默直接模型回退。
2. 四种框架与四种模型可独立选择；后端和各框架严格按选中的 model_id 加载基座或对应 Adapter，运行记录一致；16 种组合逐一测试，实际不兼容的组合明确报错，绝不自动切换模型。
3. 无需提供 GitHub、仓库或网页；框架确需的最小安全空环境由系统准备。不能在该模式运行的框架明确阻塞，不算验收通过。
4. 单轮及多轮、隔离会话、后台切换、取消/超时、错误和重启得到验证；每条消息可追溯框架版本、模型、实际调用和工具次数。
5. 安装成功只代表软件可导入；本地模型兼容、动作协议、框架能力须通过真实探针单独验证。本期不以普通对话成功宣称微调效果提升。
