# LoopForge

**用同一批业务任务判断一份 Prompt 或 Skill 改完后值不值得换用，用实际操作和文件判断 Agent 有没有把事情做对。**

[快速启动](#quick-start) · [工作台用法](#site-guide) · [实验结论](#results-map) · [如何判断换稿](#unified-acceptance) · [代码入口](#site-integration) · [离线验证](#delivery-check) · [复查记录](#review-log) · [历史档案](#archive-index)

<!-- ACTIVE-START -->
<a id="product-goal"></a>

## 项目目标

业务人员提交案例、期望结果和待测版本。LoopForge 先找出原稿哪里出错，再把开发题上的错误交给优化器，最后在没有参与调优和选稿的新题上检查收益、误伤与成本。是否采用改稿由使用者决定。

| 要做的决策 | 工作台能给出的证据 | 目前的边界 |
|---|---|---|
| Prompt 是否值得改 | 同模型、同题对照，可交给官方 GEPA 迭代，逐题查看得失 | 需有可核验的标准。开放写作只有离线人评样例 |
| Skill 能否换稿 | 固定加载正文评测，可用官方 SkillOpt 多轮改正文，保留文件头 | 文本分数无法证明 Agent 会在合适的时机调用 Skill |
| Agent 是否完成任务 | 检查加载、工具操作、误改、恢复、最终文件、回复一致性和成本 | 单独评测 Agent。当前不自动改造 Agent，也不训练模型权重 |
| 工作簿能否交付 | 核对目标区、公式重算、格式与保护区，可下载实际文件 | 只支持登记的公开训练题和固定脚本 |

<a id="optimizer-roadmap"></a>

## 当前任务

**V1.3 已完成，当前交付工作为整理实验、代码与公开仓库。** 原站已串起 [V1.1 文本评测与迭代](#workbench-iteration)、[V1.2 工作簿](#workbook-guide) 和 [V1.3 Agent 执行与恢复](#agent-guide)。这些编号表示功能里程碑，包版本见 [pyproject.toml](pyproject.toml)。

**已有证据支持定位错误和复核交付。** 部分任务改稿后提分，但尚未证明多轮优化在新业务上能稳定超过直接改稿、持续减少误伤或在第二轮后继续提升。[实验与限制](#results-map)

**停止边界**　优化算法研究冻结。采购实验 A 已结束，B 第四周期慢更新未完成，C 未启动。不得续跑 B、启动 C、读取或使用 12 道未开验题。没有待自动启动的新版本或真实实验。

<a id="g05a"></a>

## 如何验收

- **工程改动**　先在实际入口复现缺口，再用同一用例验证。核对请求、反馈、实际父稿、候选、官方决策、报告，覆盖同稿不同回答、复验与中断。
- **改稿效果**　按题族分开发、验证和一次性验收。只将开发证据交给改稿端，验证用于选稿，冻结后再做独立验收。分开列修复、误伤、复发、关键字段与成本。缺少可配对的答卷就标未测。
- **Agent 交付**　按应加载和不应加载分组，核对轨迹、实际文件及最终回复。导入答卷只能复核答案。脚本预设的恢复动作不能证明模型会自主纠错。
- **可复查**　保留评分版本、输入、逐题回执和统计口径。分别标明真实调用、历史回放、模拟测试和人工复核。离线检查只证明对应的工程行为。

<a id="optimizer-review"></a>

## 执行与更新

- 按 [AGENTS.md](AGENTS.md) 先读到本区末尾。用户最新明确要求优先。“继续”只接续已经确认且未完成的工作。历史计划、示例命令与讨论不自动成为任务。
- 优先复用官方框架与共用模块。业务规则留在样本和验收脚本。保留旧回放，不静默更换引擎，不另建实验页，不自行增加选稿、否决、回退或编辑限制。
- 每批外部调用须单独确认服务、外发内容、含重试的次数与费用上限。Codex 订阅另计会话上限。历史授权已结束。已用验收题仅作回归，其余封存题保持隔离。
- 方向和进度只维护在本 README。交付时更新当前任务和[复查记录](#review-log)，注明验收证据、适用范围与遗漏。只有用户明确更改目标或优先级才调整执行约定。

<!-- ACTIVE-END -->

<a id="quick-start"></a>

## 快速启动

推荐使用 **CPython 3.13.9** 和 Node.js 20+。基础包要求 Python 3.11+，逐字节复核历史报告和官方选稿时请使用与 CI 相同的 3.13.9。以下命令适用于 macOS 和 Linux。首次安装依赖需要网络。**只看报告和离线复核无需 API Key、订阅或沙箱。**

```bash
git clone https://github.com/70122017/LoopForge.git
cd LoopForge
python3 -m venv .venv
.venv/bin/python -m pip install -e ".[dev,phase2,skillopt]"
npm --prefix apps/web ci
npm --prefix apps/web run build
LOOPFORGE_LOCAL_WORKSPACE=1 LOOPFORGE_SERVE_WEB=1 LOOPFORGE_EVAL_APIS='[]' \
  LOOPFORGE_DATABASE_URL=sqlite:///./local-workspace.db \
  .venv/bin/python -m uvicorn apps.api.app.main:app --host 127.0.0.1 --port 8017 --no-proxy-headers
```

打开[工作台](http://127.0.0.1:8017/#dashboard)，点「查看使用示例」里的[门店排期报告](http://127.0.0.1:8017/#report/p3-agent-execution-01)。筛选「发生误改」看 `s02` 怎样恢复，筛选「无文件」看 `s11` 为什么有回复仍未完成。两者都只读已归档记录。

本机体验免登录，只绑定回环地址，勿经代理或开放到公网。同一浏览器配置共用工作区和已保存模型。清除 Cookie、到期或换浏览器会进入新工作区，旧数据仍保留。团队部署请使用独立数据库并启用账号权限。

只想看两轮模拟改稿，可在安装 Python 依赖后执行 `.venv/bin/python scripts/run_demo.py`。它使用临时数据库，结果不会出现在工作台。

<a id="skillopt-install"></a>

<details>
<summary>训练 Skill 前准备固定版本的官方 SkillOpt 源码</summary>

**新建 SkillOpt 任务还需固定版本源码。** 在仓库根目录执行。只安装 PyPI 发行包不够。离线机器可将相同文件复制到下列位置，再执行最后一行校验。网站能力检查和训练入口都会检查源码，缺包时不启动新训练。

```bash
mkdir -p vendor-pkgs
rev=0d4e5f17496734c742b051846c01a6df37c394f4
curl -fsSL "https://codeload.github.com/microsoft/SkillOpt/zip/$rev" -o "vendor-pkgs/skillopt-$rev.zip"
.venv/bin/python -c 'from packages.optimizers.skillopt_runtime import source_bytes; source_bytes()'
```

</details>

<a id="team-start"></a>

<details>
<summary>团队站点、管理员初始化和双端口开发</summary>

以下命令从仓库根目录执行，网站与 API 共用 8017 端口。首次构建前先执行 `npm --prefix apps/web ci`。管理员初始化和网站必须使用同一数据库配置。未使用 .env 的本地默认启动方式如下。只在首次初始化时运行第一条，交互输入用户名和至少 12 位密码。已有用户时拒绝覆盖，不会生成默认密码。

```bash
.venv/bin/python -m apps.api.app.accounts
npm --prefix apps/web run build
LOOPFORGE_SERVE_WEB=1 .venv/bin/python -m uvicorn apps.api.app.main:app --host 127.0.0.1 --port 8017
```

打开[创建任务](http://127.0.0.1:8017/#create)或[工作台](#site-guide)，在[优化器接口](http://127.0.0.1:8017/api/optimization/optimizers)可核对版本。上述命令不加载 `.env`。若希望使用配置文件中的模型凭据，在启动命令末尾加 `--env-file .env`。

开发时也可以使用以下双端口启动方式。下面为后端显式开启内置评测服务。

在第一个终端启动后端。首次使用时复制示例配置，保留已有的 `.env`。若站点使用 `--env-file .env`，首次创建管理员也使用下面第二条命令加载相同配置。已初始化的数据库跳过第二条。

```bash
test -f .env || cp .env.example .env
.venv/bin/python -m dotenv -f .env run --no-override -- .venv/bin/python -m apps.api.app.accounts
LOOPFORGE_EVAL_AUTOSTART=1 .venv/bin/python -m uvicorn apps.api.app.main:app --host 127.0.0.1 --port 8001 --env-file .env
```

另开终端，从仓库根目录启动前端。

```bash
cd apps/web
npm ci
npm run dev -- --host 127.0.0.1
```

打开 [本地网页](http://127.0.0.1:3000)。开发服务器将 `/api` 和 `/health` 转发至 8001。修改环境配置后重启后端。

[服务端接口配置示例](examples/evaluation-apis.json)只写环境变量名。管理员通过对应环境变量提供密钥和独立的 `LOOPFORGE_EVAL_LIVE_TOKEN`。数据库、配置与临时文件不入库。

</details>

<a id="site-guide"></a>

## 使用工作台

| 手上有什么 | 从哪里开始 | 需要准备什么 |
|---|---|---|
| 一版或两版正文，尚无答卷 | [Prompt 评测](http://127.0.0.1:8017/#create/prompt) 或 [Skill 评测](http://127.0.0.1:8017/#create/skill) | 粘贴正文，手填或导入题目、期望结果，选择模型 |
| 两版 Skill 和一份 Excel 题单 | [对比两版 Skill](http://127.0.0.1:8017/#create/auto) | 可勾选多个 API 或模型，各模型分别出报告 |
| 已有两版答卷 | [复核已有答卷](http://127.0.0.1:8017/#create/review) | 上传题单、答卷与对应版本，离线复核错误和业务风险 |
| 已完成的自动文本评测 | 报告 → [继续自动迭代](#workbench-iteration) | 先看原稿诊断，再准备验证题和独立验收题 |
| 需要核对文件 | [工作簿执行](#workbook-guide) 或 [Agent 评测](#agent-guide) | 先读归档，重新执行需安装对应的本地依赖 |

<a id="business-automatic"></a>

### 文本评测与费用

1. 选项目，上传 Prompt 或 Skill。可选第二版和无指令组。按任务选择精确文本、数值误差、必含词、禁用词、长度或逐字段评分。用同一批题、同一模型、同一重复序号配对。
2. 点「＋ 添加我的 API」，填写兼容地址、密钥和模型。添加或预览不发送题目。点「测试连接」会访问模型列表。确认执行后才发送对应正文、题面、输入和格式要求。参考答案留在本地。
3. 请求计划为 **题数 × 实际组数 × 每题重复数 × 模型数**。费用由用量和配置单价估算，实际以服务商账单为准。未填写单价时无法估算人民币费用。单路异常单独列出，不补造答卷。
4. 报告内选同一模型的两版，先核对新增错误与关键字段，再看总分和成本。已完成的导入答卷与脚本模拟可做定时回归。在线任务不进入定时回归。

<details>
<summary>个人凭据与团队权限</summary>

[网页配置](apps/web/src/components/PersonalModels.tsx) · [服务端](apps/api/app/personal_models.py) · [权限测试](tests/integration/test_evaluation_personal.py)

默认一次性使用，可选择加密保存。个人模型与账号绑定，其他项目成员不能复用。服务端派发前检查账号、项目、模型和地址。个人授权失效时不会改用团队密钥。密钥不要写入 URL、Skill、题单或日志。

- 本机默认首次添加时在服务账号的 `~/.config/loopforge/model-vault.key` 创建权限 0600 的主密钥。API 与独立 worker 须共享同一主密钥。分机部署可通过密钥管理服务向两者注入相同的 `LOOPFORGE_MODEL_VAULT_KEY`（Fernet 格式）。不要将主密钥提交仓库、写入数据库或和数据库备份放在一起。遗失主密钥后需重新添加个人配置。
- 已提交的临时凭据与单个计划绑定，成功或失败时删除，异常中断最长保留有效期 24 小时，过期即拒用，运行中的 worker 定期清理。手动删除和管理员重置账号密码使相应配置不再可用，不撤回已发请求，也不会吊销服务商原始 Key。站点能够解密用于执行，须信任部署环境。尚未验证公网多租户运维。

</details>

<a id="workbench-iteration"></a>
<a id="v11-review"></a>

### V1.1 · 从评测继续迭代

只读报告、导入答卷、无指令组和 Agent 任务不能直接发起自动改稿。

1. **先选稿看诊断**　在已完成的自动文本评测报告展开「继续自动迭代」，选 V1 或 V2。查看独立题、题族、有效题次、对错、复答波动及缺失或异常数量。未补题或临时密钥已释放也可看。只读用户点「查看原稿诊断」。个人模型来源仅原账号可查，团队来源按项目读权限查看。诊断只读历史回执，不占题、不调模型。填写改进目标，按需指定每题都有的 JSON 关键字段。
2. 原评测题全部作为开发题，按本次配置重新作答。另给验证题与独立验收题，每组至少一题，原站三个分区合计 6 至 96 题。每行一个 JSON 对象，包含 `id`、`family`、`prompt`、`expected`，可附 `input` 和 `should_trigger`。严格字段任务也可用原站 Excel 模板。题号须唯一，题族和同一输入不得跨区。同项目确认时预占。已发出的验收输入不可再次使用，正常结束或已处理的中断会释放未发出的验收题。同族新题只可留在原分区。请为同义变体标注同一题族。
3. **确认执行授权**　项目编辑者在原项目发起。团队接口需重新输入执行口令。个人模型可选已保存的同配置，或在来源报告点「新建临时授权」。服务地址、模型、输出上限和用量参数名须一致。新授权的单价按本次预览核对，不改历史计费。新临时授权只可用于该来源的一次迭代，不出现在普通评测模型列表。未提交 1 小时失效，提交后最长有效 24 小时，正常完成、失败或已处理的取消会清理。启动和每次派发均检查权限与凭据，不回退到旧密钥。
4. **预览再启动**　预览核对来源回执、评分、模型和发送范围，不调用模型。历史实耗只计所选版本。作答上限含训练和两稿验收，改稿另计，两项均含重试。训练最低预留按 GEPA 首轮或 SkillOpt 固定周期计算，不含改稿，额外验证、复验和重试可能使训练提前结束。Token 限额按单次输出展示，**没有人民币硬上限**。未来用量未定，总费用显示未知。更换授权、题目、参数或预算后重新预览确认。
5. **看选稿和交付**　Prompt 用官方 GEPA，Skill 用官方 SkillOpt，只改正文，文件头保留。作答端每次只看到当前正文、单题和输出要求。改稿端只接收开发证据，验证分用于选稿。报告分别展示官方选择、验证成绩、独立验收和本次用量。按[三稿口径](#three-version-example)看新增修复、恢复、丢失修复、新增误伤及关键字段损失。缺少同题同遍答卷时标未测。原稿和最佳稿各验一遍无法判断复答稳定性。用量齐全且单价已知时按输入和输出 Token 估算费用，实际费用以服务商为准。原评测报告保持不变，由用户决定是否采用新稿。

<a id="workbook-guide"></a>
<a id="v12-review"></a>

### V1.2 · 工作簿执行与交付检查

在「工作簿执行」选择 1–12 道已登记的 SpreadsheetBench 公开训练题。可先选 `31011` 和 `379-36`。预览后确认，后台按原样另存和固定解题脚本各生成一份 XLSX。可下载文件并导出 JSON。此处实际运行工作簿，与上传 Excel 题单进行文本评测分开。

报告分别列官方目标区得分、公式随输入变化的结果、格式要求、保护区和样式差异。未校准、未检查、缺引擎和实测失败分列。独立检查不改官方分。重算需要 worker 能找到 `soffice` 或 `libreoffice`。不支持上传任意代码或任意工作簿执行。

<a id="p1-public-review"></a>
<details>
<summary>准备公开工作簿和固定版本依赖</summary>

先[安装锁定的 SkillOpt 源码](#skillopt-install)。API 与 worker 需要同一缓存。服务不自动下载训练集。以下命令下载固定版本并校验摘要。

```bash
rev=ab0b742b0fc95b946f212d80ac7771b5531272e4
file=spreadsheetbench_verified_400.tar.gz
dir="vendor-pkgs/spreadsheetbench/$rev"
mkdir -p "$dir"
if [ ! -f "$dir/$file" ]; then
  curl -q -fLsS --retry 2 --proto '=https' --proto-redir '=https' \
    "https://huggingface.co/datasets/KAKA22/SpreadsheetBench/resolve/$rev/$file" \
    -o "$dir/$file.part" &&
  echo "10ef893dd29cb13ab97143ea787e68cdc9574a13873ab9a54e50b31dc03fc949  $dir/$file.part" | shasum -a 256 -c - &&
  mv -n "$dir/$file.part" "$dir/$file"
fi
```

</details>

<a id="agent-guide"></a>
<a id="v13-review"></a>

### V1.3 · Agent 执行与恢复

一般 Agent 评测可对照 A 直接作答、B 固定 Skill、C 无 Skill 的 Agent、D 可调用 Skill 的 Agent。B 对 A 看固定正文收益，D 对 C 看提供 Skill 后的变化。D 对 A 同时包含工具、上下文和 Skill 的差异，不能把全部差值归给 Skill。

「执行与恢复」专门核查过程。原站可查看门店排期的 [44 次冻结记录](docs/checkpoints/2026-12-31/agent-execution-01/report.json)。新采集入口限定本地 OpenCode 脚本任务。

**运行新任务**　按[沙箱安装](#sandbox)准备可选沙箱和原站 worker。在「Agent 评测 → 执行与恢复」点「载入图书调拨示例」，选项目或填新项目名，核对「预览评测计划」后点「确认执行」。刷新监控页可继续查看。任务完成后点「查看评测报告」，可筛选逐次证据并导出 JSON。每个题号执行 C 无 Skill、D 可调用 Skill 两组，D 另报漏加载和误加载。4 题各组一遍共 8 题次。此入口不接收授权口令、预算或另传的答卷。

**换成自己的本地用例**　只用可信数据。参照[图书调拨](examples/agent-execution/library-transfer)一起上传或编辑五份文件，改动后重新预览。保留 `config.yaml` 中的 `strict_json` 和模拟协议名称 `deepseek-flash`。在 `SKILL.md` 写技能，`dataset.jsonl` 按题给出题号、题族、输入、应否触发和单层 JSON 参考结果。另两份文件按相同题号逐一对应。

| 文件 | 要填写什么 | 核对方式 |
|---|---|---|
| [fixture.jsonl](examples/agent-execution/library-transfer/fixture.jsonl) | `load_skill` 指定 D 组是否尝试加载，`answer` 指定拟交付内容 | OpenCode 实际读输入、按设定操作文件，评分器独立核对交付物。C 没有 Skill，不算漏加载 |
| [probes.jsonl](examples/agent-execution/library-transfer/probes.jsonl) | `protected` 列出输入 `initial` 和参考结果中应保持不变的字段。`draft` 设中间稿，`read_missing` 和 `read_final` 设提前读和最终回读，`reply` 可覆盖口头回复，`omit_file` 设不交文件 | 中间稿按回读摘要核对，末稿按评分侧文件摘要核对。未交付须有工作区缺件证据。没有恢复机会时显示未测 |

**读报告**　官方通过要求文件正确且保留输入。业务纠正看首次写错后最终是否写对，保护字段看曾经误改后是否全部恢复，工具恢复看失败后同一操作是否成功。后续写成功不等于此前读失败已经恢复。工作区仅比较初末状态。脚本覆盖固定故障，不能推断线上路由、自主纠错或真实模型成本。站内保留经核对的题次、字段变化、操作、结果文件内容、回复和摘要。导出的评测 JSON 用于复核，完整命令行复算需另有原始回执。

<a id="sandbox"></a>
<details>
<summary>可选本地沙箱与工具验证</summary>

以下步骤仅适用于本机验证过的 Apple Silicon Mac。另备可执行的 `rg` 和 `opencode-darwin-arm64` 1.19.5 的原生 `bin/opencode`，后者放在 `benchmark_runs/nvcheck/bin/opencode`。不要复制用户配置目录。Pi 路径还需 Pi 1.10.0。运行环境、浏览器和工具二进制不随源码分发。只用可信任务包。

```bash
N="$PWD/benchmark_runs/nvcheck"
python3.13 -m venv "$N/nv"
"$N/nv/bin/python" -m pip install -r infra/requirements/sandbox-macos-arm64-py313.txt
"$N/nv/bin/python" -m pip check
cp scripts/nvidia_local_gateway.py "$N/nv/lib/python3.13/site-packages/"
command -v rg
test -x "$N/bin/opencode"
T="$(mktemp -d)"
.venv/bin/python -B -m scripts.evaluation_job_check examples/skill-packs/cold-receipt --mode simulation --out "$T/simulation"
```

准备好沙箱后，以下两项测试各自使用临时库执行 8 个题次，只访问本机服务。浏览器测试另需 Chrome。

```bash
LOOPFORGE_LOCAL_SANDBOX_TEST=1 .venv/bin/python -B -m pytest -q \
  tests/integration/test_evaluation_agent_execution.py::test_p3_library_real_tools_no_model
npm --prefix apps/web run build
node apps/web/tests/evaluation.mjs --agent-execution
```

</details>

<a id="results-map"></a>
<a id="evidence-summary"></a>

## 实验结论与决策依据

### 真实模型结果

每行只在同一批题内比较。一次作答计一个题次，同题重复作答不会增加独立题数。各研究的模型、输入和预算不同，相同预算上限也不代表实耗相同。

| 问题 | 同批观测 | 能支持的结论 |
|---|---|---|
| Prompt 优化后能换稿吗 | [FinQA 独立验收](docs/checkpoints/2026-12-21/finqa-g02-acceptance.json)中 GEPA Current Best 从 42/60 到 43/60，修 3 题，伤 2 题 | 按公司重采样的差值区间跨零。该批保留原稿。这是旧入口的结果 |
| 自动改稿比直接改更好吗 | [租赁与排播](docs/checkpoints/2026-12-28/gepa-skill-v3-01/paired.tsv)共 64 道新题，每版两遍。原稿、直接多轮、SkillOpt、GEPA 单稿、双稿各答对 34、44、37、41、31 次，分母均为 128 | 这批直接多轮最高。八条路径第二轮后推荐正文均未变。研究中的 GEPA 双稿与站内 Prompt 配置不同 |
| 第一轮之后还有增量吗 | [星台订阅模型与 SkillOpt](docs/checkpoints/2026-12-30/codex-skillopt-01/report.json)验证从 7/12 到 12/12，首轮后又用 204 次有效调用，最终仍选第一稿 | 未独立验收这一稿。[直接改稿实验](docs/checkpoints/2026-12-30/codex-acceptance-01/report.json)使用另一批题，不能排榜 |
| Agent 成功加载就能做对吗 | [DeepSeek 四组](docs/checkpoints/2026-12-28/harness-matrix-02/pairing.tsv)在 16 题上各答两遍，A/B/C/D 正确数为 16、19、16、23，分母各 32 | D 应加载的 16 次全部加载，正确交付 7 次。另 16 次中误加载 8 次，仍全部答对。加载与交付要分开看 |
| 工具纠错是否划算 | [DeepSeek 另一批 18 题、216 次执行](docs/checkpoints/2026-12-28/skill-reliability-02/report/summary.json)中，可调用 Skill 时原始与工具辅助 Agent 均为 30/36，估算费用约 ¥0.809 与 ¥1.171 | 在该条件下增加开销，整题正确数未增加 |
| 采购跨轮反馈有效吗 | 暂停前 170 个订阅会话含开发作答 104 次、验证作答 54 次、编辑 12 次。14 道不同题的作答全部正确 | 无待修错误，也没有新题验收。不能估计反馈效果、修复保留率或误伤。仅有本机阶段摘要 |

<a id="optimizer-frozen"></a>

### 多轮优化为什么仍需人工判断

- **总分上升仍可能丢失修复。** [17 批历史实验](docs/checkpoints/2026-12-28/skillopt-review/summary.json)共 [89 条路径](docs/checkpoints/2026-12-28/skillopt-review/paths.tsv)，55 条能配对，其中 52 条较原稿净增，仅 4 条符合当时无损交付要求，均来自研修报名。42 条换稿路径中，首个入选稿修好的 275 个题次，末稿又错了 43 个。
- **第二轮后的有效样本很少。** 55 条里 20 条未换稿，2 条后来才首次入选，19 条缺第二轮成绩。其余 14 条中 12 条净增，4 条提分且无损。此处对照第二轮，上一项对照原稿，不能合并计算。
- **生成与选稿都有局限。** [事后候选审计](docs/checkpoints/2026-12-29/iteration-selection-01/audit.json)中 15 份不同候选均未达到交付要求。21 对候选的验证与诊断排序同向 8 对、反向 8 对、至少一侧同分 5 对。事后诊断不回填官方选择。

<a id="three-version-example"></a>

### 为什么需要三稿对照

[租赁逐题答卷](docs/checkpoints/2026-12-28/skillopt-candidates-01/answers.tsv)中，按同一题号与重复号对齐原稿、第一稿和第三轮候选（32 题 × 2 遍）。[选稿记录](docs/checkpoints/2026-12-29/iteration-selection-01/selection.tsv)确认第一稿是第三轮的实际父稿。第三轮验证从 8/12 降到 5/12，官方拒绝了这稿。事后诊断从 23/64 到 29/64，净增 6 个题次。

| 原稿 → 父稿 → 候选 | 题次 | 相对父稿的变化 |
|---|---:|---|
| 错 → 错 → 对 | 4 | 两份对照稿都没答对，本稿修好 |
| 对 → 错 → 对 | 6 | 恢复原稿已有的正确结果 |
| 错 → 对 → 错 | 3 | 丢失父稿相对原稿的修复 |
| 对 → 对 → 错 | 1 | 两份对照稿都答对，本稿误伤 |
| 父稿与候选同对或同错 | 50 | 整题对错没变，字段仍需另查 |

**10 个修复题次中有 6 个恢复了原稿的正确答案。4 个误伤题次中有 3 个丢掉了父稿的修复。** 租赁 Q15 在第一稿两遍都对，第 2、3、4 轮候选两遍都错。这三份均从第一稿出发且均被拒绝，不能算成保留稿连续复发，也不能把三轮收益相加。这些得失只相对于这三份稿。要称为历史首次修复，需要完整且可比较的更早记录。

<a id="unified-acceptance"></a>

### 何时可以建议换稿

- 有标准答案时使用既有交付约定。相对原稿至少多对一道题、没有新增整题错误、没有关键字段损失。开放任务按事先约定的标准与复核证据判断。缺少独立验收或存在未解决的关键分歧时，不建议自动换稿。用户决定是否采用。
- 修复率按原错题次计，误伤率按原对题次计。复发率按首个入选稿已修好、且有后续可比版本的题次计，分子为末稿再次答错的题次。途中出错又恢复另列。分母为零记不适用。题次按同题同遍配对，单列独立题数与两遍都对的题。
- 只有第二轮之后保留稿在同批新题上有新增收益，才报告后续增量。正文未变记正文增量为零，另列复答波动。若无第二轮快照则不推算。框架没选到稿、任务执行中断、验收未达标分别说明。上述规则只用于判断交付，不参与官方选父稿。

<a id="evaluation-checks"></a>
<a id="p0-diagnostic-review"></a>
<a id="p1-delivery-review"></a>
<a id="p2-writing-review"></a>
<a id="p3-agent-review"></a>

### 工程验证与未覆盖项

| 阶段 | 回执与观察 | 不能据此推断的内容 |
|---|---|---|
| P0 原稿诊断 | [选稿轨迹](docs/checkpoints/2026-12-29/iteration-selection-01/selection.tsv)与[反馈](docs/checkpoints/2026-12-29/iteration-selection-01/feedback.tsv)可对照实际父稿、开发错误与候选得失 | 没有中间稿答卷就不能推算多轮收益 |
| P1 真实工作簿，固定脚本 | 80 对公开训练工作簿中选 12 题。多轮共产出 176 份文件，106 份通过官方目标值检查，其中 52 份缺题目要求的公式。[交付检查](packages/benchmark/spreadsheet_delivery.py) | 目标值相等不能保证公式能重算、格式正确或模型能解题 |
| P2 开放写作，人工记录与模拟裁判 | [HelpSteer2 样例](examples/open-writing)共 6 道英文题、12 份答卷，24 个聚合分和 68 个逐人分。OpenEvals 使用固定 3 分的本地回包 | 验证评分、配对和分歧统计。未校准真实裁判、中文写作或接入自动选稿 |
| P3 门店排期，脚本实际操作 | [11 题，4 个题族，44 次执行](docs/checkpoints/2026-12-31/agent-execution-01/trials.json)中通过 28 次。40 次交付文件，保护字段误改 16 次、恢复 12 次，4 次无文件 | 脚本指定错误、加载和恢复动作，未测自主纠错能力 |
| V1.3 图书调拨，站内新任务 | [8 次执行](docs/checkpoints/2026-12-31/agent-execution-02/trials.json)中 4 次通过、6 次交文件、误改 4 次、恢复 2 次，另有 2 次缺文件。`b04` 回复正确却没有文件 | C、D 使用相同文件脚本，结果只用于验收工作台 |

<a id="site-integration"></a>

## 现行框架与代码入口

网页和 API 通过 REST 与 SSE 通信。网站用数据库保存任务，研究脚本用本地计划与回执。两边复用评分、证据分区和优化器调度。原站选择一个引擎，研究入口可以组织多路对照。

| 环节 | 读代码的顺序 | 当前边界 |
|---|---|---|
| 工作台评测 | [工作台](apps/web/src/pages/Dashboard.tsx) → [文本预览和确认](apps/api/app/api/routes/evaluation_auto.py)或[任务包](apps/api/app/api/routes/evaluation_jobs.py) → [评测 worker](apps/worker/evaluations.py) | 自动文本评测可从[报告续接迭代](apps/web/src/components/EvaluationIteration.tsx)。导入答卷、无指令对照、历史归档和 Agent 任务只做评测 |
| 工作台工作簿 | [选题](apps/web/src/components/WorkbookForm.tsx) → [预览、确认](apps/api/app/api/routes/evaluation_jobs.py) → [同一评测队列](apps/worker/evaluations.py) → [绑定执行回执](apps/api/app/evaluation_workbooks.py) → [原站报告](apps/web/src/components/WorkbookReport.tsx) | 复用P1 的官方执行和独立检查。按公开训练题逐份产生文件，无模型、训练或自动选稿。报告和下载受项目权限及文件摘要校验保护 |
| 网站改稿 | [评测来源与预算](apps/api/app/api/routes/evaluation_iteration.py) → [创建运行](apps/api/app/api/routes/optimization.py) → [LoopRunner](packages/loop_core/runner.py) | 一次选一个版本、模型和引擎。旧[管理员表单](apps/web/src/pages/CreateTask.tsx)仍有独立兼容路径 |
| 研究计划与执行 | [订阅入口](scripts/codex_iteration.py)或[离线入口](scripts/iteration_offline.py) → [训练适配](apps/api/app/iteration_offline.py) → [引擎调度](packages/optimizers/iteration_search.py) | [预算预检](scripts/iteration_budget.py)估计请求，不判断能否提分。[订阅传输](scripts/codex_transport.py)仅用于本机研究，网站继续用自己的模型服务 |
| 评分与开发反馈 | [题目与评分](packages/evaluation/skill_bundle.py) → [证据分区](packages/evaluation/evidence.py) → [开发历史](packages/evaluation/iteration.py) → [站内适配](packages/optimizers/site_feedback.py)及[反思材料](packages/optimizers/iteration_search.py) | 已有字段错误、连续失败、同文复答、修复和复发。开发题可回传，验证只回传分数。开关是否生效要核对实际请求 |
| 官方 GEPA | [网站桥接](packages/optimizers/web.py)和研究调度经[统一执行](packages/optimizers/execution.py)调用 [gepa.optimize](packages/optimizers/official_gepa.py) | 锁定 0.1.4。工作台续接使用 `current_best`，最终按[官方 best_idx](https://github.com/gepa-ai/gepa/blob/v0.1.4/src/gepa/core/result.py#L76-L78)选取。[多候选实验](packages/optimizers/gepa_skill.py)另用 `optimize_anything` |
| 官方 SkillOpt | [网站桥接](packages/optimizers/skillopt_bridge.py)和研究适配 → [业务训练](packages/optimizers/skillopt_business.py) → [隔离进程](packages/optimizers/skillopt_runtime.py) → [BusinessEnv](packages/optimizers/skillopt_defaults.py) | 安装包 0.2.0，源码锁定 [0d4e5f1](https://github.com/microsoft/SkillOpt/blob/0d4e5f17496734c742b051846c01a6df37c394f4/skillopt/engine/trainer.py)。官方负责提案、更新、Gate、慢更新与最终选择。项目封装模型传输和任务证据 |
| 文件任务离线研究 | [命令](scripts/spreadsheet_iteration.py) → [官方环境接入](packages/benchmark/spreadsheet_iteration.py) → [工作簿与回执核验](packages/evaluation/spreadsheet_report.py) → [共用报告](packages/evaluation/iteration_report.py) | 复用官方 SpreadsheetBench 环境与训练器。固定脚本运行合成样例或[公开训练工作簿](#p1-public-review)，冻结后才做回归与全量文件对照 |
| 文件交付复查 | [独立命令](scripts/spreadsheet_delivery.py)读取已冻结的公开训练题回执，复用[判分核对](packages/evaluation/spreadsheet_report.py)，另存[交付报告](packages/benchmark/spreadsheet_delivery.py) | 仅在训练后使用，分列官方判分、公式响应、格式要求和样式差异 |
| 候选与交付 | [版本轨迹](packages/evaluation/iteration_tracks.py) → [网站报告适配](packages/optimizers/skillopt_site_report.py)或[研究验收](apps/api/app/iteration_acceptance.py) → [共用报告](packages/evaluation/iteration_report.py) | 已区分普通候选、工作稿和推荐稿，另报首修保留、恢复、关键字段、复答与成本。没有对应版本的同题答卷就不能推算 |
| Agent 实际交付 | [在线调度](apps/api/app/evaluation_online.py)或[离线任务](packages/evaluation/jobs.py) → [沙箱任务与操作证据](scripts/skill_runtime.py) → [独立评测](packages/evaluation/dimensions.py) | 复用 SkillEvaluator 与 Harbor，执行环境可选 OpenCode 或 Pi。导入答案没有工具证据，当前训练也不会自动收到完整沙箱轨迹 |
| Agent 执行与恢复 | [任务表单](apps/web/src/components/EvaluationForm.tsx) → [站内队列](packages/evaluation/jobs.py) → [本地执行](scripts/agent_execution.py) → [回执复算](scripts/agent_execution_report.py)与[误改归因](packages/evaluation/agent_outcomes.py) → [归档适配](packages/evaluation/agent_archive.py) → [原站报告](apps/web/src/components/AgentExecutionReport.tsx) | 只读归档和新任务共享同一复算入口。仅脚本场景核对预设动作顺序，常规 Agent 的操作顺序由轨迹记录 |
| 开放写作研究 | [命令](scripts/writing_evaluation.py) → [评分与分歧](packages/evaluation/writing.py) → [OpenEvals 适配](packages/evaluation/openevals_bridge.py) | 仅离线模拟和回放。规则、裁判意见和人工分列 |

开发时先看 [apps](apps) 中的实际调用入口、[packages](packages) 中的通用实现和 [tests](tests) 中的对应测试。新业务的题单、Skill、答卷和交付约定放在 [examples](examples)。[scripts](scripts) 中含历史实验及真实调用入口，不能把所有脚本当作离线自测命令。

<a id="delivery-check"></a>

## 离线验证

安装好依赖后可先执行下列两项。所有输出写到新的临时目录。第一项用临时数据库跑通预览、入队、独立 worker、进度和导出。第二项从已发布的回执重新计算报告。

```bash
out=$(mktemp -d)
.venv/bin/python -B -m scripts.evaluation_job_check examples/skill-packs/cold-receipt \
  --mode imported --out "$out/imported"
cat "$out/imported/summary.json"

src=docs/checkpoints/2026-12-31/agent-execution-02
.venv/bin/python -B -m scripts.agent_execution examples/agent-execution/library-transfer \
  --replay "$src" --out "$out/replay"
cmp "$src/report.json" "$out/replay/report.json"
cmp "$src/trials.json" "$out/replay/trials.json"
```

冷链收货应有 32 个题次，A/B/C/D 各对 4/8，外部调用和费用为零。图书调拨的两条 `cmp` 都应成功且无输出。复核门店排期时将目录改为 `agent-execution-01` 和 `examples/agent-execution/store-roster`。

<details>
<summary>开放式写作样例、依赖与模拟回放</summary>

[NVIDIA HelpSteer2](https://huggingface.co/datasets/nvidia/HelpSteer2/blob/990b2711a36180dd19d9c94b8627844866f8982a/README.md) 由 [Wang 等](https://arxiv.org/abs/2406.08673)发布，采用 [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/)。按题面固定 train 中六对英文样例，含俳句、道歉信、咨询介绍、表情故事、生日祝福和巴黎书信。[提取脚本](scripts/prepare_helpsteer_writing.py)校验两个压缩包的 SHA-256，按题面和答卷原文匹配不同排序的文件。保留[原文](examples/open-writing/helpsteer2.jsonl)、[已发布的聚合分](examples/open-writing/human.jsonl)和[匿名逐人分](examples/open-writing/individual.jsonl)，另编题号和答卷位置。a、b 仅代表题内位置。聚合分每个维度 12 条，逐人分各 34 条，只统计分散程度，不作为额外答卷或第二批独立复核。所用评分字段没有逐篇文字评语，引用处仅记来源和原分。

按[开发回归](#ci-setup)准备 OpenEvals 0.2.6 后，使用 Bash 或 zsh 运行。模拟客户端不联网。

```bash
pack=examples/open-writing
out=$(mktemp -d)
for mode in simulate replay; do
  args=(--simulate)
  if [ "$mode" = replay ]; then args=(--replay "$out/simulate/replies.jsonl"); fi
  .venv/bin/python -B -m scripts.writing_evaluation \
    --tasks "$pack/helpsteer2.jsonl" --criteria "$pack/criteria.json" \
    --human "$pack/human.jsonl" --individual "$pack/individual.jsonl" \
    "${args[@]}" --output "$out/$mode"
done
diff -qr "$out/simulate" "$out/replay"
.venv/bin/python -B -m pytest -q tests/integration/test_{writing_evaluation,helpsteer_writing,skill_dimensions,evaluation_unified,skill_bundle}.py tests/unit/test_evaluation_{core,comparison,splits}.py
```

</details>

<a id="ci-setup"></a>

### 开发回归

完整后端回归依赖[锁定版 SkillOpt 源码](#skillopt-install)和两个独立环境。OpenEvals 用于写作样例，Inspect AI 负责[历史复答的聚合](packages/benchmark/inspect_repeats.py)。首次在仓库根目录准备以下环境，已安装的可跳过。

```bash
.venv/bin/python -m venv vendor-pkgs/openevals-0.2.6/venv
vendor-pkgs/openevals-0.2.6/venv/bin/python -m pip install 'openevals==0.2.6'
.venv/bin/python -m venv vendor-pkgs/repeat-env
vendor-pkgs/repeat-env/bin/python -m pip install 'inspect-ai==0.3.298'
```

浏览器联调需要 Chrome，公开工作簿和沙箱的专用测试还需要对应缓存及工具。[CI](.github/workflows/ci.yml) 按文件把后端测试分成三组并行执行，本地用下列命令一次运行全部测试。前端依赖以[锁文件](apps/web/package-lock.json)为准。

```bash
.venv/bin/ruff check packages apps tests scripts
.venv/bin/python -B -m pytest -q -rs
npm --prefix apps/web test
npm --prefix apps/web run build
```

### 公开仓库的数据边界

- 跟踪源代码、公开或虚构样例、已使用的脱敏回执和审计表。保留历史 TSV 的空列、补丁上下文和原始文件摘要。数据库、密钥、个人配置、运行目录、本机缓存和未开验题不入库。
- [星台公开开发包](examples/observatory-development)包含 16 道开发题和 12 道验证题。已完成的星台独立复核绑定原题单摘要。公开测试在临时目录构造其他分区，不需要读取真实封存材料。
- 部分历史命令依赖本机材料，包括星台试验的历史输入摘要和 G05 的封存分区。公开检出可运行[星台模拟测试](tests/integration/test_observatory_pilot.py)和 [G05 隔离测试](tests/public_rehearsal.py)。合成测试验证流程，不能重新证明未公开原题的去重或模型成绩。历史采购报告仅保留阶段结论。

<a id="review-log"></a>

## 复查记录

| 范围 | 验收证据 | 边界 |
|---|---|---|
| V1.1 评测与迭代 | 网站与研究入口以图书预约核对四轮请求、反馈、候选和决定。到货核对在 Chrome 使用 57 次本地模拟调用跑通 Prompt 和 Skill | 原评测导出不变。未测试真实供应商和计费 |
| V1.2 工作簿 | 两次独立执行各 12 题、24 份交付。原样另存通过 0/12，固定脚本 12/12。固定脚本有 6 题缺必要公式，其中 5 题未随输入更新，1 题参考未校准 | `31011` 改 D6 后参考 R6 从 1323.8168 变为 1376.2169，交付仍为原值。独立检查不改变官方分 |
| V1.3 执行与恢复 | 原站只读归档与新任务共用回执复算。核对误写后恢复、工具失败、回复与文件冲突、缺文件、任务中断及权限。[接口测试](tests/integration/test_evaluation_agent_execution.py) | 缺旧证据时不补推过程。没有运行新模型实验 |
| 复答依赖核对 | 干净检出发现两项历史回放缺少独立 Inspect AI 解释器。按原版本补齐本机与 CI 安装步骤后，[历史两路及三路对照](tests/integration/test_skillopt_v1_study.py)、[复答评分](tests/integration/test_skillopt_offline.py)与[版本回放](tests/integration/test_skillopt_versions.py)共 14 项通过 | 使用本地模拟及冻结回执，未改评分或选稿 |
| 旧测试兼容性 | [邮件反思测试](tests/unit/test_phase2_loopforge_arm.py)改用三个不同的模拟输入，[凭据拒存测试](tests/unit/test_sensitive_config.py)补齐当前账号上下文。后端单元测试 447 项通过、4 项跳过 | 保留跨分区查重、权限判断、评分逻辑和原有断言 |
| 跨环境回放 | Python 3.11 顺序求和导致四条 GEPA 历史路径出现 56 处字段宏平均末位差异。[共用统计](packages/evaluation/comparison.py)改用 `math.fsum` 后与原摘要一致。[并行反思回放](tests/integration/test_optimizer_execution.py)在同一步连续分析请求内按系统指令逐个匹配，不跨越合并或下一轮。针对原失败入口的本地复核 247 项通过、2 项跳过 | 官方 SkillOpt 内部使用解释器求和。回放环境固定为原记录使用的 CPython 3.13.9，保留官方代码、原始分数和全部严格检查 |
| 公开交付 · 2026-12-31 | 对照公开索引验证冷链导入 32 个题次，门店与图书 52 次执行的报告和逐次证据均逐字节一致。前端 48 项测试、构建与 Ruff 通过。星台回放与 G05 分区专项合计 130 项通过。 | 本次仅整理与离线复核，未调用真实模型、未修改官方优化器或历史成绩 |

<a id="archive-index"></a>

## 历史与证据

[实验回执目录](docs/checkpoints)按批次归档。下列材料用于定位当时的代码、配置与证据，旧阶段号和开发指令不再决定当前任务。

| 要查的内容 | 证据位置 |
|---|---|
| 早期 Prompt 与邮件基线 | [Phase 2](phase2) · [早期实验](experiments) · [FinQA 回执](docs/checkpoints/2026-12-21) |
| SkillOpt 反思、全文重写、慢更新等对照 | [第一批](docs/checkpoints/2026-12-25) · [反馈、组合验证与跨批回归](docs/checkpoints/2026-12-27) |
| 直接多轮、官方和增强版对照，Agent 成本 | [逐题记录与汇总](docs/checkpoints/2026-12-28) |
| 统一入口、版本轨迹与订阅实验 | [接入复核](docs/checkpoints/2026-12-29) · [星台开发和历史验收](docs/checkpoints/2026-12-30) |
| Agent 工作台实际执行 | [门店排期](docs/checkpoints/2026-12-31/agent-execution-01) · [图书调拨](docs/checkpoints/2026-12-31/agent-execution-02) |

<a id="early-evaluation"></a>
<a id="g02-acceptance"></a>
<a id="g04-acceptance"></a>
<a id="g04-search"></a>
<a id="legacy-development-prompt"></a>

早期设计文档保留在 [docs/history](docs/history)。整理前的 9,424 行实验日志、旧开发 Prompt 和历次完整复查记录保存在 [Git 历史快照](https://github.com/70122017/LoopForge/blob/590f72469db646b52b6ba2d44b6bd55f20258e84/README.md)。网页因文件过大无法预览时，可在完整检出中查看原文。

```bash
git show 590f72469db646b52b6ba2d44b6bd55f20258e84:README.md | less
```
