# LoopForge 选型笔记｜SkillRefiner 和 BudgetAPO 怎么用

2026-12-17 · 对照 LoopForge `b609c00` · 源码审阅和预算推演，尚未接入或运行真实模型

**建议先共用评测流程，分开试两个优化器。** Prompt 有便宜、可重复的单题评分时，试 BudgetAPO。Skill 已积累带结果的执行记录时，试 SkillRefiner。先保留原版、人工改版和 GEPA 作对照。即使两种新方法都接入，纯 API 与 Harness 的对比仍要单独做。

| 领导关心的问题 | 只改变什么 | 结果看什么 |
|---|---|---|
| 一段 Prompt 能否越改越好 | 同一模型直答，轮换原版、人工版、搜索选出的版本 | 留出题修复、退化、净变化和搜索成本 |
| 从历史任务里能否学出更好的 Skill | 同一 Harness、工具、模型与题目，只换 Skill 版本 | 最终任务成功率、误触发、漏触发、违规操作 |
| Harness 值不值得用 | 相同基础指令与可见资料，比较 API 直答和指定版本的 Harness | 成功率、实际请求数、Token、时间和费用 |

### 先看一个具体问题

沿用[第一轮评测题](prompts/evaluation-sprint-01.md)的支撑位与阻力位定义。以下是推演，未使用真实模型。假设同一个错误反复出现，模型把窗口最后一根 K 线的最高价也算进局部高点。题面已经要求左右各有一根邻居。

- **检查答案与输入。** 确认最后一根确实没有右邻居，执行端看到了完整题面，评分器没有时间错位。否则先修数据或执行流程。
- **Prompt 路径。** 给改写模型看原答和漏掉的约束。一个候选明确先去掉端点再计数，另一个要求先生成合法索引列表，再按价格汇总。两者都保留原来的业务定义和输出格式，在相同题上比较。
- **Skill 路径。** 复查成功与失败记录。如果失败集中在工具返回结果后直接计数，成功记录显示已检查邻居，可建议在计数前检查索引范围。若工具内部已返回错误的计数，另报工具缺陷。若根本没加载 Skill，先排查触发条件。
- **独立验收。** 用未参与改写的场景测试端点、相邻等高、有效的内部重复高点和空结果。假如修好 4 题又改坏 3 题，20 题的净变化是 +5 个百分点，还要列清楚那 3 题。涉及禁止操作的退化单独处理。

这里测的是按给定规则计算的能力。即使所有题都做对，也没有验证支撑位能预测行情。

## 1. SkillRefiner 怎样从历史记录生成一版 Skill

审阅了 [OpenHands/SkillRefiner 的固定版本](https://github.com/OpenHands/SkillRefiner/tree/5d595de4eca6451cece5251327cf23fb8c1de5be) 和[论文表 1、表 2](https://arxiv.org/html/2612.22969v1)。同在 SpreadsheetBench、使用 GPT-5.4-mini，模型起草的初版从 77.5% 到 84.0%，人工初版从 86.0% 到 86.5%。初版质量会影响可提升的空间。不能拿其中一组增幅当作 LoopForge 的预期收益。

### 从入口走到产物

| 环节 | 源码做了什么 | LoopForge 要保留什么 |
|---|---|---|
| 读入 | [RefineConfig](https://github.com/OpenHands/SkillRefiner/blob/5d595de4eca6451cece5251327cf23fb8c1de5be/skill_refiner/pipeline.py#L46-L70) 读 Skill 文件、名称、轨迹 JSONL、通过标签和输出目录，可另附评分参考 | 版本哈希、题目族、执行配置、真实加载状态、标签来源 |
| 按结果分组 | [refine](https://github.com/OpenHands/SkillRefiner/blob/5d595de4eca6451cece5251327cf23fb8c1de5be/skill_refiner/pipeline.py#L522-L564) 按轨迹 ID 关联结果，通过和失败分别总结。通过组重建有效步骤，失败组排查出错链条 | 只导出开发侧记录。缺失结果、标注争议、环境故障单独统计 |
| 找重复模式 | [分组检查](https://github.com/OpenHands/SkillRefiner/blob/5d595de4eca6451cece5251327cf23fb8c1de5be/skill_refiner/pipeline.py#L624-L637) 与[向量化及聚类](https://github.com/OpenHands/SkillRefiner/blob/5d595de4eca6451cece5251327cf23fb8c1de5be/skill_refiner/propose/clustered.py#L156-L179) 在每组内分别运行，默认用 UMAP 和 HDBSCAN | 记录同一问题覆盖多少独立场景。重复运行同一题不能算多份独立证据 |
| 提修改建议 | [按组生成建议](https://github.com/OpenHands/SkillRefiner/blob/5d595de4eca6451cece5251327cf23fb8c1de5be/skill_refiner/propose/polarity.py#L129-L220)，成功组提炼可重复的步骤，失败组尝试限定或纠正旧规则，并额外核查依据 | 每条改动保留来源、触发条件、旧规则与可能影响的正确案例 |
| 合并 | [合并指令](https://github.com/OpenHands/SkillRefiner/blob/5d595de4eca6451cece5251327cf23fb8c1de5be/skill_refiner/merge/synthesize.py#L20-L34) 处理正反证据冲突，[写出文件](https://github.com/OpenHands/SkillRefiner/blob/5d595de4eca6451cece5251327cf23fb8c1de5be/skill_refiner/pipeline.py#L663-L740) 生成 `combined/proposed_skill.md`、`combined/manifest.json` 和用量记录 | 保存完整候选与差异。限制可改文件，检查元数据、工具权限和脚本，原版保持可用 |

**一次调用的终点是候选文件。** 原方法在生成候选时复用已有轨迹，之后仍要另跑留出题才能得到论文中的效果。离线指无需重新执行历史任务，摘要、生成、合并仍需模型，聚类需要向量服务。[上游最小示例](https://github.com/OpenHands/SkillRefiner/blob/5d595de4eca6451cece5251327cf23fb8c1de5be/examples/minimal/run.py)估计约 20 次语言模型调用，另有向量化费用。新采集历史数据的成本应单列。

### 容易踩到的四个细节

1. **输入可能被静默丢掉。** [读入逻辑](https://github.com/OpenHands/SkillRefiner/blob/5d595de4eca6451cece5251327cf23fb8c1de5be/skill_refiner/pipeline.py#L174-L230) 跳过无 ID 或所有输出为空的记录。[原始 span 序列化](https://github.com/OpenHands/SkillRefiner/blob/5d595de4eca6451cece5251327cf23fb8c1de5be/skill_refiner/trace/serialization.py#L88-L100) 取输出文本。导出前把脱敏的任务、动作、必要参数、观察结果和最终回答按顺序写进可见文本。只有 `input_text` 的参数可能消失。标签必须严格是 JSON 布尔值，字符串 `"false"` 在 Python 里会被转成真。
2. **样本量门槛有两层。** 单侧少于 3 条有效摘要会跳过，两侧都不足会报错。默认最小簇大小为 2，噪声簇不进入合并。没有建议存活时可以返回 `None`。这些阈值只决定程序能否继续，不能证明证据已经充分。
3. **核查失败仍会留下建议。** [负例核查函数](https://github.com/OpenHands/SkillRefiner/blob/5d595de4eca6451cece5251327cf23fb8c1de5be/skill_refiner/propose/polarity.py#L190-L220) 在请求异常、无法解析或缺少结论时保留建议，且会做布尔转换。建议在 LoopForge 独立记录“支持、反对、未知”，仅允许明确支持且可回溯的失败建议自动进入合并。直接读上游最终文件无法保证这一点，需要在合并前拦截，或把整个结果当待审草稿。
4. **缓存含任务内容。** [流水线](https://github.com/OpenHands/SkillRefiner/blob/5d595de4eca6451cece5251327cf23fb8c1de5be/skill_refiner/pipeline.py#L577-L622) 会写入轨迹内容并复用摘要。先脱敏，再按数据版本、Skill、模型、摘要方法与配置隔离输出目录。不得导出密钥、私有推理或验收题答案。

最小输入示意如下。示例只说明字段如何关联，单条记录无法聚类。

```json
{"trace_id":"dev-07-r1","spans":[{"name":"event","input_text":"","output_text":"题面要求局部高点具备左右邻居。观察到最后一个索引被纳入计数。最终输出多报一个阻力位。"}]}
```

```json
{"dev-07-r1":false}
```

本次静态核对上游示例的 12 条轨迹，ID 唯一且全部能匹配标签，成功和失败各 6 条。没有执行上游模型流水线。[上游依赖](https://github.com/OpenHands/SkillRefiner/blob/5d595de4eca6451cece5251327cf23fb8c1de5be/pyproject.toml) 要求 Python 3.13 及以上，并锁定 OpenHands SDK、聚类栈等版本。仓库 [CI](../.github/workflows/ci.yml) 使用 Python 3.11。若按原版复现，建议使用独立环境和文件交换，不改主项目依赖。

## 2. BudgetAPO 怎样分配搜索次数

依据 [BudgetAPO v3 第 3 节、算法 1 与表 1](https://arxiv.org/html/2610.05671v3)。这次核对到了论文，未确认作者发布的官方实现。下文按论文推演。论文在 5 个被测模型、7 个任务、3 个随机种子、每次搜索上限 250 次被测调用的设置下，报告平均测试分 63.52%，对照 GEPA 为 59.93%。这组结果适用于该预算和实验配置，无法回答 DeepSeek Harness 加入 Skill 后的效果。

### 具体一轮

1. 准备同一任务的搜索题池 `V`，每题给出 0 到 1 的分数。按算法 1 的默认前提，至少准备 30 道题，搜索预算至少 46 次。这里的 `V` 会参与改写，不能拿它做最终验收。
2. 随机抽 16 道不同的题，用初版各答一次。计算这 16 个分数的总体标准差，分母为 16。这里测的是不同题的分数分散程度。若要估计同一题反复回答有多不稳定，须另做重复实验。
3. 计算 `s = clamp(round(σ² / 0.10²), 10, 30)`，恰好一半时取最近偶数。分数在 0 到 1 之间，方差最多 0.25，所以默认参数下实际最多取 25 题。论文仍以配置上限 30 规定题池前提。
4. 固定一组 `S`。若 `s ≤ 16`，取探测题中前 `s` 道，否则保留全部 16 道，再从剩余题里打乱补齐。**初版在 S 上重新答一次**，故已用 `16 + s` 次。
5. 按固定顺序取当前版本前 3 道未满分题，提供题面、漏掉的约束和回答开头，连同任务说明、现有指令和分数，要求改写模型产出两个候选，同时考虑解题步骤和输出格式。
6. 两个候选都跑同一组 `S`。按生成顺序比较，严格高于当前最佳均分才替换，平分保留当前版。下一轮从获胜版继续。剩余次数不够两个候选跑完一整轮时停止。

如果初版在探测题上全对或全错，方差都是零，固定题数都会取 10。前者可能没有改进空间，后者可能连任务接口都错了。LoopForge 可以在固定题上满分时提前停，全失败时先排查接口和评分器。这是产品规则，原样复现实验应另行标明有无启用。

### 预算实例

在一次直答对应一次被测调用、无重试时，每轮花 `2s` 次。完整轮数为 `floor((B - 16 - s) / (2s))`，至少完成一轮需要 `16 + 3s` 次。下表按预算耗尽条件推演，未增加提前停机。

| 16 题中答对几题（二元计分） | 固定题数 s | 完成一轮至少要几次 | B = 100 的轮数 / 已用次数 | B = 250 的轮数 / 已用次数 |
|---|---:|---:|---:|---:|
| 15 | 10 | 46 | 3 / 86 | 11 / 246 |
| 12 | 19 | 73 | 1 / 73 | 5 / 225 |
| 8 | 25 | 91 | 1 / 91 | 4 / 241 |

以下 Python 片段只做预算预演，可离线运行。它检查论文默认前提，返回固定题数、完整轮数和被测调用次数。

```python
from statistics import pvariance

def plan(scores, budget, pool_size):
    if len(scores) != 16 or any(not 0 <= x <= 1 for x in scores):
        raise ValueError("需要 16 个取值在 [0, 1] 内的分数")
    if pool_size < 30 or budget < 46:
        raise ValueError("论文默认前提要求至少 30 题和 46 次搜索调用")
    size = max(10, min(30, round(pvariance(scores) * 100)))
    rounds = (budget - 16 - size) // (2 * size)
    return size, rounds, 16 + size + rounds * 2 * size

assert plan([1] * 8 + [0] * 8, 100, 30) == (25, 1, 91)
assert plan([1] * 12 + [0] * 4, 250, 30) == (19, 5, 225)
assert plan([1] * 15 + [0], 250, 30) == (10, 11, 246)
```

**预算口径影响结论。** 以 8/16、预算 100 为例，搜索花 91 次。另用 20 道保留题各跑原版和选出版一次，再花 40 次，合计 131 次被测调用。还要加改写、可能的模型裁判、失败重试等开销。若增加独立验证集，验证费用也要另计。这个例子仅为一次搜索加两版盲测，不含人工版或 GEPA 对照。

换成多步 Agent 后，一次任务可能调用模型多次。实验报告同时列任务数、各角色实际请求数、输入输出 Token、工具耗时、端到端耗时和可核实的费用。若关心等成本表现，另设总费用上限，不能把 100 次 Agent 任务当 100 次 API 请求。

## 3. 在 LoopForge 里先做哪一步

### 已有实现和缺口

| 仓库入口 | 可复用部分 | 需要补齐的检查 |
|---|---|---|
| [协议](../packages/adapters/protocol.py) 与 [LoopRunner](../packages/loop_core/runner.py) 的 `_execute_against_cases` | 能传入版本正文、题目并保存结果 | 当前执行入口只把 question 放入 input。补齐结构化输入、版本哈希和实际执行证据 |
| [模拟 Skill 适配器](../packages/adapters/mock_skill_adapter.py) 的 `execute` | 可模拟工具失败 | 读取问题且有随机分支，没有使用传入的 Skill 正文。不能拿它证明新旧 Skill 有差别 |
| [LoopRunner](../packages/loop_core/runner.py) 的 `_compute_tool_accuracy`、`_compute_param_accuracy`、`_validate_skills_trace` | 保留原有债券任务行为 | 新评测要检查完整调用顺序、错误后恢复，允许按题目要求追问或零调用 |
| [评分先例](../phase2/loopforge_arm.py) 的 `_DeterministicJudge` | 复用业务代码已算出的分数 | 在模型外计算，确保执行端看不到答案。固定评分器版本，保留结构化错误原因 |
| [切分](../packages/evaluation/splits.py)、[数据模型](../apps/api/app/models.py) 与 `_evaluate_locked_test` | 题族隔离、版本、执行、候选与锁定验收 | 搜索题池放在开发侧。保护最终题，演示拆分不可出泛化结论 |
| [BudgetTracker](../packages/loop_core/budget.py) | 轮次、Token、时间及候选限制 | 增加按角色记录的请求计数与整轮预算预检。多步任务在内部每次调用前也要检查 |

### 三次独立实验

**第一步，先让版本对比可信。** 沿用[已存档的方案](../README.md#early-evaluation)。两套各 6 题 × 5 组 × 3 次是 180 次模拟任务，只检验程序。准备一条应加载 Skill 的题和一条不应加载的题，检查实际加载事件或可核验的读取记录、文件哈希与最终动作。区分“已挂载”“实际读取”“按规则完成”。拿不到加载证据就标未知。不要只统计已触发的题，否则漏触发会被排除。

**第二步，单独试 Prompt 搜索。** 在同一种可程序评分的任务上，预留至少 30 道搜索题，再准备与之不同族的最终测试题。若要调超参数或选不同方法，另留验证题。以同一模型、相同题面和工具权限，比较原版、人工版和按论文复现的 BudgetAPO。预算允许时加入 GEPA，统一搜索预算并披露额外开销。题目不足时只比较冻结的两个版本，先不宣称复现了论文。此前邮件实验的 39 次是多组合计的总请求，无法直接套用论文预算。

**第三步，单独试 Skill 改写。** 固定 Harness 和底层模型，从开发集采集带版本和执行结果的历史记录。用同一批记录分别做“一次直接改写”和“分组、核查、合并”，同时保留原版。除原版外，两组都只生成一份草稿，再用相同的未见题比较。这样能回答多做聚类和核查，是否值得额外的模型开销。历史数据稀少时，先保留直接改写对照。

**何时组合。** SkillRefiner 一次产出一版 Skill，BudgetAPO 每轮自行改写两个 Prompt 并做选择。若将一个候选位置换成历史轨迹产生的 Skill，就改变了优化对象和提案方式。应将其作为新的混合实验，两个候选都必须针对同一类文件，沿用相同模型、权限、题目与预算。要保留单方法对照，才能解释收益来自哪一步。

### 什么时候停止

- 运行前固定主指标、不能退化的关键行为、最大搜索费用和轮次。冻结评分规则、模型与数据版本。搜索用过的题和错误反馈不得冒充独立验收。
- 保存每轮最好版本、实际改动、修复与退化题目、费用和停机原因。没有可信证据、没有候选胜出或剩余预算不足时保留当前版本。区分“没有找到更好版本”和“没有完成有效比较”。
- 在最终验收前冻结提交版本，按题配对列出都对、修复、退化、都错。重复运行按题或场景族汇总，不把重复次数当独立样本数。小样本只报告观察到的结果。
- 最终题只用于这轮验收。看过错例再改，下一轮需换新的最终题，旧题转入回归集。没有新的独立题时，可以继续修错并报告回归表现，暂停对外宣称泛化提升。
