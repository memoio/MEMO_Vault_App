# OpenHands 与 SWE-agent 数据、训练及结果核查

核查对象：GPU-5090 `218.22.75.181`，服务器路径均为绝对路径；核查日期 2026-11-13。训练结果来自服务器实际配置和日志，源数据版本依据数据报告和开发计划。示例中的输入与标准答案来自实际训练样本，因篇幅使用省略；不是模型当时生成的输出。

## 共同训练方式与判断边界

两次训练都用 `/data/openhands/model/qwen35-08b`（Qwen3.5-0.8B，revision `2fc06364715b967f1860aea9cf38778875588b17`）和 LLaMA-Factory 进行监督微调，4 bit NF4 双重量化、LoRA rank 8、alpha 16、目标 q_proj/v_proj、BF16，batch size 1、梯度累积 1、学习率 0.0002、1 epoch，模板 `qwen3_5_nothink`。这是离线轨迹模仿：不在训练时执行命令、编辑文件或与环境交互。`mask_history=true`、`train_on_prompt=false`：系统提示和历史作为上下文，只对当前助手目标计算 loss。模型在训练中采用 teacher forcing，输出是 token 概率；这里给出的“标准答案”是数据标签，不是模型生成结果。

两次 `run-report.json` 都为 `status=complete`，但数据 `training_ready=false`、源 loss mask 未知，训练记录明确接受未经完全审核的数据。验证 loss 可观察监督目标拟合，不能直接说明真实任务成功率；不同数据集的 loss 不可直接排名。服务器检查未找到与这些最终 Adapter 配套、可核验的完整基座/Adapter 真实任务对照。

## 一、OpenHands / CodeAct

### 1. 数据从哪里来、怎么处理

来源是 ADP 发布的 `neulab/agent-data-collection` 固定 revision `31a76bfb0124d77ae7322eabbb0171bf11ee2c67` 中 `codeactinstruct/full_sft/full_sft_openhands.jsonl`（上游源为 CodeAct），不是原生 OpenHands 在线交互产生的新训练日志。开发计划记录发布文件生成所用转换代码提交未知。最初也盘点了 AgentInstruct OS，但本次训练明确只选 `codeactinstruct`。

处理流程：上游已转换的 OpenHands 对话 → 以轨迹/任务组为单位划分 → `openhands_llamafactory.py` 把每条非空助手消息拆成一条决策，保留原 system 和该消息之前的完整交替对话 → Qwen/LLaMA-Factory 编码并生成清单、排除报告 → 本次训练配置在加载时使用 8000 token 上限。来源文件的原监督标记未恢复，当前每条非空助手消息均被视作目标；空目标被记入排除。`full-codeact-untruncated-v1` 名称中的 untruncated 指导出阶段，**不代表实际训练无截断**。

- 数据准备代码：`/root/MEMO_Vault_App/src/everos/agent_training/openhands_inventory.py`、`openhands_split.py`、`openhands_llamafactory.py`、`openhands_truncation_audit.py`。
- 训练数据目录：`/data/openhands/data/full-codeact-untruncated-v1/`；包含 `train.jsonl`、`validation.jsonl`、`test.jsonl`、`manifest.jsonl`、`excluded.jsonl`、`report.json`、`dataset_info.json`。
- 导出报告：训练 5,734 条轨迹产生 22,722 个决策，其中 22,496 样本、226 个决策排除；验证 688 轨迹、2,748 样本；测试 2,776 样本。测试统计涉及原始测试分区中的 912 条来源轨迹，其中 195 条非 CodeAct 被排除，不应把 912 误说成 CodeAct 测试轨迹数量。
- 训练运行报告记录训练中 51/22,496 条超过实际 8,000 token 上限；原导出报告中 `truncation=false` 是导出阶段事实。截断可能影响上下文或目标，需按实际 loader/审计核验，不能只看目录名。验证最长 7,968 token。
- 任务组/精确重复检查不能证明语义近重复完全隔离；工具协议与原 loss mask 未完成核验。

### 2. 真实数据样本与输入/输出

示例：训练文件第 1 行，manifest 为 `trajectory_id=oct28_full6728/tabular/wiki_table_questions/nt-1710/claude-2/max5_p2+tool+cd`、`event_index=1`、编码长度 5,587 token。system 说明模型扮演 OpenHands，并提供包括命令执行等函数的描述；human 内容给出可用环境函数、表格问题和执行约束。以下节选保持原意：

```text
输入（节选）：
The SQLite3 database is preloaded for you and can be accessed within
<execute> block via the variable `conn`. The table name is `data_table`.
Write a SQL query ... how long did tigerair fly into chiang mai?
```

```text
标准目标（节选；原文还有思路说明）：
<execute>
import sqlite3
conn = sqlite3.connect(':memory:')
conn.execute('''CREATE TABLE data_table
        (City text, Country text, IATA text, ICAO text, Airport text, Commenced text, Ended text)''')
conn.execute("INSERT INTO data_table VALUES ('Chiang Mai', 'Thailand', 'CNX', 'VTCC', 'Chiang Mai International Airport', '2012', '2015')")
... 查询并打印 ...
</execute>
The duration is
<solution> 2015 - 2012 = 3 years </solution>
```

这个样本值得人工审查：输入称 `conn` 已预载，但目标自行创建内存数据库并插入数据，且把执行代码和最终解答放在同一个助手输出中。它可能不符合期望的真实工具交互流程；这里仅指出该样本的可观察现象，不据此推断整套数据质量或是否作弊。训练会模仿目标的文本内容，不会执行这段 SQL/代码。

### 3. 训练与结果

- 脚本：`/root/MEMO_Vault_App/scripts/train_openhands_qlora_full.sh`，调用 `/root/MEMO_Vault_App/src/everos/agent_training/openhands_qlora.py`。
- 完成运行：`/data/openhands/runs/full-codeact-22k-8k-eval2000-v1/`。
- 配置和完整日志：目录下 `training.yaml`、`training.log`；`run-report.json` 含状态及审计哈希；`adapter/trainer_log.jsonl` 和 `adapter/trainer_state.json` 是指标及状态；最终权重 `adapter/adapter_model.safetensors`。
- 已完成 22,496/22,496 步；训练平均 loss 0.2176。验证 loss：第 2,000 步 0.3186、第 10,000 步 0.2700、第 20,000 步 0.2485、最终 0.2465。第 22,000 步 0.24646 与最终基本持平。该运行从 checkpoint-5000 恢复；报告中的 elapsed 是恢复调用计时，不应解释为从第 0 步开始的总墙钟。
- 有限 loss、最终权重与验证下降支持“训练完成且监督目标拟合改善”；不能单凭这些指标声称自主执行或任务成功率改善。

## 二、SWE-agent / SWE-smith

### 1. 数据从哪里来、怎么处理

来源是 `SWE-bench/SWE-smith-trajectories` 的固定 revision `08e109b4a59eaeebf80e4675cd125d42e7ac99a4`。服务器来源元数据 `/data/sweagent-data/full-08e109b4/metadata/source.json`，原始 parquet 位于 `/data/sweagent-data/full-08e109b4/raw/data/`；原始轨迹包含任务实例、对话和动作等，并不等同于最终训练样本。该路径所存文件的具体完整性仍应以目录和哈希为准。

项目处理链：原始轨迹清点 → 根据源任务/仓库信息分组划分并保存清单 → 转成对话/工具调用候选 → 从每条轨迹构造“此前上下文 + 一个助手动作”决策 → 用 Qwen/LLaMA-Factory tokenizer 测长 → 从可用决策中按长度筛选并以 seed 20261112 随机选训练 25,000、验证 1,000 条。本次数据报告标记 `unreviewed_exploratory_subset`，不是所有原始轨迹的全量训练。

- 处理代码：`/root/MEMO_Vault_App/src/everos/agent_training/swe_full_split.py`、`swe_materialize_split.py`、`swe_source_candidate.py`、`swe_lora_pipeline.py`、`swe_llamafactory.py`；实际所选数据和选择依据以最终 `report.json` 和 `manifest.jsonl` 为准。
- 实际数据：`/data/sweagent-data/full-08e109b4/lf-selected-25k-train16k-eval8k-v1/`；`train.jsonl`、`validation.jsonl`、`manifest.jsonl`、`report.json`、`dataset_info.json`。
- 报告记录是未截断的随机决策样本：训练上限 16,384，最大 16,382 token；验证上限 8,000，最大 7,997 token。这是先筛掉超过预算的候选，并不证明完整源数据不会超长；长度筛选会改变数据分布。
- 划分依据中的仓库分组由实例 ID 推断，语义近重复、跨来源泄漏和原始监督标记/工具语义仍需审核。

### 2. 真实数据样本与输入/输出

示例是训练文件第 1 行，manifest 标记轨迹 `mozilla__bleach.73871d76.func_pm_ctrl_shuffle__cczu6cy6.grr4a8az`，`event_index=17`，源引用 `data/tool-00001-of-00008.parquet` 第 727 行（按该清单约定），动作 `str_replace_editor`，编码 5,701 token。

```text
输入（节选）：
系统：你是能与计算机交互的助手，提供 bash、submit、str_replace_editor 工具。
用户：修复 bleach/_vendor/html5lib/_utils.py 中 MethodDispatcher 的初始化问题。
历史：查看源码、创建复现脚本、修改源码、执行测试等。
最近一次工具观察：
OBSERVATION:
Default value: None
Custom default value: default_value
```

```text
标准目标（节选）：
2. **Complex keys**: Let's test with more complex nested keys:
<function=str_replace_editor>
<parameter=command>create</parameter>
<parameter=path>/testbed/test_complex_keys.py</parameter>
<parameter=file_text>
from bleach._vendor.html5lib._utils import MethodDispatcher
... 创建包含 tuple、frozenset、set、list 的测试数据 ...
</parameter>
</function>
```

这是一条含 18 条交替消息的决策样本：系统、之前的用户/助手消息及工具观察是输入，最后一条助手消息是要预测的目标。工具调用以文本形式保存在目标里，训练时并不运行。事件编号是源轨迹里的索引，不是优化器 step。

### 3. 训练与结果

- 选样运行入口：`/root/MEMO_Vault_App/src/everos/agent_training/swe_selected_train.py`；相应启动脚本 `/data/sweagent-data/runs/start-selected-25k.sh`。已完成运行使用下述 `manual-v1` 目录，其配置和报告才是本次结果的依据。
- 完成运行：`/data/sweagent-data/runs/selected-25k-train16k-eval8k-manual-v1/`。`training.yaml`、`training.log`、`run-report.json`、`adapter/trainer_log.jsonl`、`adapter/trainer_state.json`；最终权重 `adapter/adapter_model.safetensors`。
- 已完成 25,000/25,000 步；训练平均 loss 0.2213。验证 loss：第 2,000 步 0.2244、第 10,000 步 0.1963、第 20,000 步 0.1806、最终 0.1777，中间第 8,000 步有小幅上升。这个趋势说明选中验证集上的目标预测改善，不能据此声称真实仓库修复成功。

## 三、如何观察训练中的模型文本输出

两次原运行都记录 loss 等指标，没有发现逐样本自由生成文本。下列配置从完成前最后一个 checkpoint 恢复，避免最终 checkpoint 已到训练终点而不产生新步数：

- OpenHands：checkpoint-20000 → 22496，剩余 2496 步。
- SWE-agent：checkpoint-24500 → 25000，剩余 500 步。

运行前先登录 GPU-5090；下列命令分别启动（两者占用同一张 GPU，建议前者结束后再执行后者）：

```bash
bash /data/training-output-logging-20261113/run.sh openhands
```

```bash
bash /data/training-output-logging-20261113/run.sh sweagent
```

脚本把配置写入独立运行目录，不覆盖原运行。训练超参数、数据、优化器和调度器来自原配置和 checkpoint；新增加的日志生成会增加运行时间和显存占用。`model-outputs.jsonl` 逐步记录实际输入前缀 `prompt`、标准答案 `target` 和参数更新前贪心生成的 `generated`，生成最多 128 token；到上限的内容可能不完整。它是额外推理得到的文本，不是 teacher-forcing 前向过程的 token 概率，也不代表工具已经被执行。日志包含完整任务、历史和可能的敏感数据，应按数据权限管理。

- OpenHands 新目录：`/data/training-output-logging-20261113/openhands-run/`
- SWE-agent 新目录：`/data/training-output-logging-20261113/sweagent-run/`
- 两个目录均包含 `training.yaml`、`training.log`、`model-outputs.jsonl` 和 `adapter/`。
- 若目录已存在，脚本拒绝覆盖；如需重跑，先检查并使用新的目录或修改脚本配置。

训练输出按随机采样顺序写入，单条记录可能因达到 128-token 上限而截断。插入生成改变了计算路径及耗时，即使保留随机状态，也不保证续训与历史训练逐位完全一致。检查记录可用：

```bash
python3 -c 'import json,sys; x=json.loads(sys.stdin.readline()); print("step:",x["step"],"\ntarget:",x["target"],"\ngenerated:",x["generated"])' < /data/training-output-logging-20261113/openhands-run/model-outputs.jsonl
```

## 四、记录器单样本 GPU 验证

两项验证分别加载对应 checkpoint 的 Adapter，在隔离的单样本临时数据上实际运行一次生成和一次训练更新；这验证了记录器的基本兼容性，不等于已完成完整 checkpoint 恢复续训。原运行和最终权重未被改写，完整续训命令尚未启动。

- OpenHands：短测 loss 0.5975，模型生成 116 token。它生成了 `<function=execute_ipython_cell>` 查询 `data_table` 中 Chiang Mai 的 `Ended` 字段；这段生成和前述标准答案不同。完整记录：`/data/training-output-logging-20261113/openhands-smoke-outputs.jsonl`。
- SWE-agent：短测 loss 0.4085，生成达到 128 token 的上限，输出开头为 `Multiple items with lists` 和 `str_replace_editor` 的 `create` 工具调用；由于达到上限，内容可能不完整。完整记录：`/data/training-output-logging-20261113/sweagent-smoke-outputs.jsonl`。

两条记录是现在用 checkpoint 对样本进行的额外推理，不能冒充原训练时保存的输出。正式续训可能因更长输入而遇到显存不足；如发生错误，训练会中止并保留已写入的日志。
