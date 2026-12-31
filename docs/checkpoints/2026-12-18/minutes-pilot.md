# 商务纪要小试 · 真实 Prompt 对照与 Skill 加载检查

**最新结果见[第 5 节](#skill-cycle)。** 下文第 1 至 4 节保留此前实验的时间顺序和当时状态。

**5 道有完整配对的题，两版均答对。** 改版在这 5 道题上共多用 105 个输入 Token，未观察到修复或退化。第 6 题只有基础版返回了答案。改版超时一次，不能据此认定改版的语义质量更差。当前先保留基础版作为基线。

## 1. DeepSeek API 实测

固定 `deepseek-flash`，关闭思考模式，温度 0，输出上限 256 Token，要求 JSON。A 使用[原版 P0](../../../examples/benchmark/p0.md)，B 使用[仓库改版 P1](../../../examples/benchmark/p1.md)。P1 增加复核、排序和区分建议价与已确认金额的要求。没有证据证明 P1 由人工独立编写，故不将它标成人工组。

使用 [6 条独立编写的虚构开发题](../../../examples/benchmark/minutes_study/dev.json)，两版共享同一套明确的业务规则，每题每版各答一次，交替先后顺序。只把公开题目与指令发给模型。[标准答案](../../../examples/benchmark/minutes_study/dev_keys.json)保留在本地，初报、成交价、状态三个字段全部相符才通过。两组均已知业务规则，本次只测额外提醒的增量价值。

| 题号 | 主要难点 | 预期初报 / 成交（元） | 预期状态 | A | B |
|---|---|---|---|---|---|
| dev01 | 预算、万元与签章 | 186000 / 174000 | confirmed | 通过 | 通过 |
| dev02 | 签收意向价但待审批 | 97500 / 空 | pending | 通过 | 通过 |
| dev03 | 跨年、多轮报价 | 81000 / 76000 | confirmed | 通过 | 通过 |
| dev04 | 遗失初报，不能拿预算补 | 空 / 47200 | confirmed | 通过 | 通过 |
| dev05 | 两份签章文件冲突 | 142000 / 空 | clarify | 通过 | 通过 |
| dev06 | 千元表头，仅首报 | 286400 / 空 | initial | 通过 | 读取超时 |

端到端任务通过数为 A 6/6、B 5/6。内容比较覆盖 5/6，两组均为 5/5。第 11 次请求为 B 的 dev06，等待约 30 秒超时。未重试，仅执行尚未发送的第 12 次请求 A 的 dev06。12 次额度已全部用完。

| 只比较 dev01–05 | A | B |
|---|---:|---:|
| 输入 Token | 932 | 1037 |
| 输出 Token | 88 | 88 |
| 正确题数 | 5 | 5 |

11 次返回用量的请求合计输入 2146、输出 193，缓存命中为 0。按[官方高峰价格](https://api-docs.deepseek.com/zh-cn/quick_start/pricing/)每百万未缓存输入 2 元、输出 8 元估算，已知部分约 0.005836 元。超时请求没有返回用量，合计账单未知。服务端返回的模型名为别名，未据此推断具体快照。

## 2. 官方 Harness 的本地加载检查

使用[官方 Python SDK](https://github.com/deepseek-ai/deepseek-harness/blob/master/docs/user/guide/python-sdk.md) 的 `0.3.0rc2` 与 `sdk` 配置，每组用独立工作区和临时用户目录。系统沙箱限制网络到本机回环，禁止读取用户桌面。模型端由[本地脚本](../../../scripts/probe_minutes_skill.py)返回固定的工具请求或结束信号。判据是本地模型端实际收到的消息中能否找到对应版本的完整正文。没有调用真实模型。

| 组 | 目录列出目标 Skill | 首次请求可见正文 | 工具返回对应正文 |
|---|---|---|---|
| C 无业务 Skill | 否 | 否 | 否 |
| D 挂载 v1，脚本请求加载 | 是 | 否 | 是 |
| E 挂载 v2，脚本请求加载 | 是 | 否 | 是 |
| F 将 v1 正文随 Prompt 发送 | 否 | 是 | 否 |
| D-skip 挂载 v1，脚本未请求 | 是 | 否 | 否 |

五项传递检查均达到预期。**挂载不保证读取。** 本地脚本预先指定了何时调用工具，不能由此估计自主触发率、节省的 Token 或真实任务收益。v1 和 v2 的名称与描述相同，只有正文变化。描述定位是核对已有结构化结果，直接从原文抽取属于相邻任务。正式评测应单列这两种意图。

## 3. 待复核题库与预算

已起草 [30 道抽取候选题](../../../examples/benchmark/minutes_study/review_cases.json)和 [20 道触发请求](../../../examples/benchmark/minutes_study/triggers.json)。尚未发送给模型。题面与标签分文件，做了格式和文本去重检查。标签由同一轮起草，仍需独立复核，尤其是缺附件、金额冲突以及应触发请求是否有足够材料。不能把它们称作经过独立验证的盲测集。

- 质量比较按 A–F 六组、30 题、每题 3 次规划，共 540 次任务。触发测试优先用同一描述的 v1，10 正例、10 近似负例各 3 次，另计 60 次。未知加载状态单列，不当作漏触发。
- 总计 600 次任务，其中直答 180 次、Harness 420 次。若每个 Harness 任务最多调用模型 4 次，则最多为 1860 次请求。只按每次 2048 输入、256 输出估算，直答部分约 1.11 元。尚无真实 Harness 用量，暂不估算其费用。计划不自动执行。
- 下一步先检查已有 Skill 的适用范围，在真实框架下验证少量正负触发，再决定是否扩展。优先保留完整执行证据。若已有指令满足需求，允许不改写。

## 4. Skill-up 与 Langfuse 本地试接

**接入可行。** 在两次完整联调中，各用 3 道虚构开发题跑了 3 组。Skill-up 0.17.0 负责创建工作区、放置 Skill、调用自定义执行器和生成对比报告。执行器使用官方 DeepSeek Harness Python SDK 0.3.0rc2。本机 HTTP 服务按脚本发出工具请求和答案，新增外部模型调用为 0。未使用候选题、触发题或公司材料。

| 开发题 | C 无业务 Skill | D 挂载 v1 | E 挂载 v2 | 预设的错误 |
|---|---|---|---|---|
| dev01 双方签章 | 通过 | 通过 | 通过 | 无 |
| dev02 意向价待审批 | 失败 | 失败 | 通过 | 将 8.8 万元意向价当成已确认的成交价 |
| dev03 跨年报价 | 通过 | 通过 | 失败 | 将往年初报 6.5 万元当成本次初报 8.1 万元 |

每组均为 2/3。复用 LoopForge 的金额与状态评分器，逐条对账后，`skill-up compare --fail-on-regression` 报告修复 dev02、退化 dev03，返回 1。故意设置这个结果来检查总分相同时能否阻止退化版本通过。正式接入时须同时核对逐题状态和比较报告，执行异常也可能返回 1。无 Skill 组即使显示 `configuration: with_skill`，仍须查看安装内容与实际加载证据。

两个独立的 Langfuse 4.73.0 临时实例都完成了以下检查。

- 上传两个版本，按测试标签取回文件，逐字比对并校验 SHA-256。测试标签从 v1 移到 v2 再退回 v1，未修改生产标签。
- 通过 OTLP 回放 9 条任务记录和 6 条工具记录，写入并逐题读回 9 个分数。后端记录显示两个版本各加载 3 次 `SKILL.md`，无业务 Skill 组未加载。回放时间不能用于分析延迟。
- 清理测试容器及卷。仓库未引入新的常驻服务。测试使用 Skill-up 的 [Custom Engine](https://github.com/alibaba/skill-up/tree/v0.17.0/examples/deepseek-harness) 接口，未安装 DSH 插件。

**边界**　这组结果只验证运行、评分、拦截和记录。尚未验证真实模型的自主触发、自动改写、独立样本收益、实时上报或员工操作界面。建议先保留现有业务评分器，把 Skill-up 作为可选执行器，待出现多版本协作需要时再部署 Langfuse。

本机报告在 `benchmark_runs/skill-up-local-01/`，该目录由 Git 忽略。打开 `compare.html` 查看 v1/v2 逐题差异，`verified.json` 汇总三组状态，`langfuse.json` 保存回放核验信息，`controls.jsonl` 保存上文 5 项加载复查结果。测试脚本位于 [Skill-up 试接](../../../scripts/probe_skill_up.py) 和 [Langfuse 回放](../../../scripts/probe_local_langfuse.py)。

### 复现这次联调

使用 [Skill-up v0.17.0](https://github.com/alibaba/skill-up/releases/tag/v0.17.0) 和 `deepseek-harness-sdk==0.3.0rc2`。本轮使用 macOS ARM64 官方 CLI 压缩包，SHA-256 为 `8d6811a4028b269696ee36397b0fdf7b2f873451585f2aeda51a0af283b52494`。CLI 使用本地运行模式，限于仓库的虚构示例。联调时还用系统沙箱限制了个人目录访问和对外联网，这层隔离独立于脚本。运行目录应为新目录。

```bash
.venv/bin/python -m scripts.probe_skill_up --cli "$(command -v skill-up)" \
  --out benchmark_runs/skill-up-repeat
```

若 SDK 独立安装在临时目录，另传 `--sdk` 指向含有 `deepseek_harness` 和运行时的目录。可选的回放只访问本机回环地址。它需要一个临时的空白 Langfuse 项目，用环境变量 `LF_PROBE_PROJECT_ID` 和 `LF_PROBE_SECRET_KEY` 传入该项目的公开标识及密钥。端口按实际映射填写。

```bash
.venv/bin/python -m scripts.probe_local_langfuse --run benchmark_runs/skill-up-repeat --port 34877
```

<a id="skill-cycle"></a>

## 5. 真实模型单轮改写和留出验收

**保留原版。** 新版修复了唯一一道开发错题。另 10 道留出题原版已全对，没有观察到新增收益或退化。此次试验没有改动仓库中的 [v1](../../../examples/benchmark/skills/v1/SKILL.md) 和 v2，也没有发布候选。

| 题集 | 原版 | 自动改写版 | 修复 | 退化 | 输入 Token，原版 → 候选 |
|---|---:|---:|---:|---:|---:|
| 开发和回归 | 7/8 | 8/8 | 1 | 0 | 1,798 → 2,486 |
| 留出验收 | 10/10 | 10/10 | 0 | 0 | 2,225 → 3,085 |

**为什么改。** 开发题 qa29 中，双方已书面确认成交，记录成交金额的附件遗失。原版正确保留初报 94,000 元、将成交额留空，却把状态判为 `clarify`。候选将状态和金额分开核实，复测得到 `confirmed`，金额仍为空。完整改动及逐题证据见[审计记录](skill-cycle.json)。

**如何执行。** 从第 3 节的 30 道候选纪要中预选 18 道，为每道配一份有错的结构化草稿，构成[固定核对任务和分组](../../../examples/benchmark/minutes_study/skill_cycle.json)。8 道开发、10 道留出。每道每版回答一次，使用 `deepseek-flash`、关闭思考、温度 0。三字段完全相符才通过。预定条件为开发和留出均无逐题退化，且留出通过数严格上升才推荐新版复核。同分保留原版。

1. [执行入口](../../../packages/benchmark/minutes_cycle.py)调用 Skill-up 0.17.0 安装 Skill、调度每个工作区并使用 LoopForge 评分器比对。官方 DeepSeek Harness SDK 0.3.0rc2 使用本地固定工具请求加载 Skill。核实所选正文确实经工具返回后，才向官方 API 发送题面和相应正文，再将模型回复交回 Harness。这个设计测正文变化，不测自主路由、默认 Harness 全上下文或纯模型与 Agent 之间的差距。
2. 取 [skill-upper v0.17.0](https://github.com/alibaba/skill-up/blob/v0.17.0/skills/skill-upper/SKILL.md) 第 8 步作为改写指令的一部分。DeepSeek 仅收到原版、开发错题及其纠正信息。LoopForge 负责组织步骤，未执行完整的上游插件工作流。只生成一次候选，原始元数据不变，先冻结正文及哈希，再复跑开发题并评测两版留出题。
3. 清点 37 个调用记录并复算请求摘要、加载证据、评分与比较结果。36 次作答加 1 次改写，总输入 10,529 Token，缓存命中 2,176，输出 831。按 [DeepSeek 官方高峰价](https://api-docs.deepseek.com/zh-cn/quick_start/pricing/)计入命中估算约 0.02344 元，全部按未命中估算约 0.02771 元。以服务商账单为准。Skill-up 通用报告未采集网关用量，请以审计记录为准。本轮结束，不复用剩余预算。

**如何解读。** 留出题没有专门覆盖“确认成交但金额缺失”的新变体，所有草稿至少有一处错误，也未测全对草稿会否被误改。题库由项目侧编写，未做独立业务复核。不要据此断言规则已泛化，也不能断言规则无效。下一次优先收集新的缺件、冲突、原本正确的草稿和无需改动的对照。本轮的 18 个题号已使用，今后只作开发或回归。

本机 `benchmark_runs/minutes-skill-cycle-01/` 目录保留 `dev-compare.html`、`holdout-compare.html`、`candidate/SKILL.md` 和调用记录。项目回归 132 项通过。以下复查命令不读取密钥，也不发外部请求。

```bash
.venv/bin/python -m packages.benchmark.minutes_cycle --dry-run
.venv/bin/python -m pytest -q tests/unit/test_minutes_cycle.py
```

## 本地复查

运行记录在 `benchmark_runs/minutes-ab-01/`，包括 `manifest.json`、`results.jsonl`、`summary.json` 和 `skill-transport.jsonl`。该目录由 Git 忽略。官方 SDK 仅临时安装，未改项目依赖。以下命令均不发模型请求。

```bash
.venv/bin/python -m packages.benchmark.minutes_pilot
.venv/bin/python -m packages.benchmark.minutes_plan
.venv/bin/python -m pytest -q tests/unit/test_minutes_pilot.py
```
