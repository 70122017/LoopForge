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

**当前工程基线为 V1.4，Git 标签为 `checkpoint-2026-12-31`。** 包含原站评测、自动迭代、交付风险与预算控制，以及本轮优化器接入修复。见[冻结范围与复查记录](#freeze-20261231)。标签用于复现工程版本，不代表对真实模型效果的承诺。

**优化器接入的三个 P0 和五个 P1 均已完成离线复查。** 本轮修复了改稿输出上限、并行反思、数值容差、条件风险和重复输入提示。见[五项 P1 的复现、证据和边界](#p1-integration-review)。保留官方算法、选稿规则、原有授权上限和历史结论。当前停在离线验收，不自动启动真实实验或后续版本。

| 优先级 | 问题与修复位置 | 必须验证 |
|---|---|---|
| P0 · GEPA 改稿异常 | 作答端已有结束原因检查，改稿端只识别空文本与 `length`。共用已有判定，保留已发请求用量，异常稿不得进入选稿或验收 | 同一非空正文只换结束标记。正常完成，截断、过滤、服务错误均停止，独立验收零发送 |
| P0 · GEPA 轮次预算 | 预览按父稿可复用估计，停止回调每轮预留两份开发作答。让训练预算和预览按同一批次需求计算，仅扣除可确认的缓存命中 | 3 开发、2 验证、5 验收的两轮任务上限 25 次，4 开发、4 验证的四轮训练上限 40 次。核查未命中、额度不足及验收预留 |
| P0 · SkillOpt 跨周期反馈 | 普通反思可以读取开发参考，慢更新比较只取作答、轨迹及错误原因。通过已有开发反馈接口保留必要的正确值，核对官方比较文本和实际请求 | 同题连续错答 A，标准 B 和 C 应可区分。核查精确文本、字段级错误、验证与验收答案隔离及旧回放 |

| P1 接入修复 | 处理方式 | 离线验收 |
|---|---|---|
| SkillOpt 输出上限 | 保留官方请求参数，原站可在预览前明确授权改稿上限。按已授权范围派发，旧配置不自动提额 | 对照官方请求、预览授权和实际传输参数，检查上限较大、较小、篡改及费用 |
| 并行反思 | 独立分析请求按编号配对，复用调用次数和金额预留，等同批请求结算再进入下一阶段 | 模拟同时在途、逆序答复、预算不足和异常中断，不串答、不挤占验收预算 |
| 数值容差 | 按实际评分器传递绝对和相对容差 | 同答 105、参考 100，容差 0 和 4 的改稿证据应可区分，复核 103 的评分 |
| 条件风险 | 原站与研究入口使用同一份冻结规则及开发题风险证据 | 对照条件命中、不适用、无规则、字段错误及分区隔离 |
| 重复输入 | 在初评付费前识别无法衔接迭代的重复输入，引导使用重复作答次数 | 初评、补题、已预留计划与旧报告一起检查，保留题族隔离和仅评测用途 |

**V1.4 P0 和 P1 已完成离线验收，停在业务人员独立试用前。** 业务人员可以[一次准备案例、核查改稿风险、记录采用意见](#v14-guide)，并在初评和迭代前分别[设置金额上限](#amount-control)。沿用 [V1.1 文本评测与迭代](#workbench-iteration)、[V1.2 工作簿](#workbook-guide) 和 [V1.3 Agent 执行与恢复](#agent-guide) 的原站入口。这些编号表示功能里程碑，包版本见 [pyproject.toml](pyproject.toml)。

### V1.4 执行方案

| 优先事项 | 必须交付 | 离线验收 |
|---|---|---|
| P0 业务风险贯穿全流程 | 初评冻结字段、方向、适用条件和风险等级。迭代沿用同一规则，只用开发题形成反馈。独立验收分别显示整题得失、受保护的字段与格式、用户关键字段和条件风险 | 覆盖金额偏高与偏低、条件不适用、普通字段丢失、缺失与未测。原有严格检查、官方选稿与分数保持不变 |
| P0 一次准备案例 | 沿用工作台手填和表格入口，支持业务分组。可按题族一次预留开发、验证、独立验收，首次调用前看分区和覆盖，确认后沿用到迭代 | 初评只答开发题，验证不参与改稿，独立验收在选稿冻结后才使用。同一输入或题族跨区须拒绝，保留旧报告手动补题入口 |
| P0 选稿、验收和审批 | 同时展示官方选稿、验证、独立验收、风险与人员意见。多版本报告明确按有正文的 V1 和 V2 审批，自动迭代可按冻结的原稿和候选记录决定、理由及依据 | 未完成验收、错版本、篡改、无权限不得冒充完整证据。审批不替换生产稿、不改官方决策、不触发模型调用 |
| P1 金额预算 | 文本初评按整批模型、迭代按本次作答与改稿分别设置人民币预算，绑定预览确认。按配置单价先预留再结算，包含重试，给独立验收留额度 | 覆盖缺价、超额、改动确认、临界金额、并发、异常用量、验收前不足，未发送的验收题不计已用 |
| P1 操作精简 | 沿用原站，减少重复录入和专业参数的必填项，提前解释分组，保留高级调整与费用确认 | 初次使用能看懂要准备什么、纠正填写错误、用建议次数完成预览，老报告及手工设置仍能使用 |
| P1 业务体验 | 从空项目开始，以不熟悉工具的业务人员视角，用新业务在本地浏览器走到记录换稿意见 | 在桌面和窄屏复核，核查实际发送内容、费用、得失和审批。模拟体验与真实业务人员的独立试用分开记录 |

[复查记录](#review-log)包含缺口复现、历史回执、剧院改签和社区超市两条原站流程。预算按[本批评测或本次迭代](#amount-control)单独确认。本轮仅做离线模拟，未使用真实模型、API 额度或订阅，未修改官方优化器核心。

**后续安排只作记录。** 之后的候选方向依次为 V1.5 开放写作裁判校准、V1.6 企业 Agent 接入、V1.7 真实业务自动改稿投入与收益验证。完成 V1.4 P1 后停止，不自动执行后续事项。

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
| 已完成的自动文本评测 | 报告 → [继续自动迭代](#workbench-iteration) | 先看原稿诊断，沿用已预留的分区，或手动补题 |
| 需要核对文件 | [工作簿执行](#workbook-guide) 或 [Agent 评测](#agent-guide) | 先读归档，重新执行需安装对应的本地依赖 |

<a id="business-automatic"></a>

### 文本评测与费用

1. 进入 Prompt 或 Skill 评测，选择已有项目或新建项目。有创建权限时只需填任务名，成功预览会用它创建同名项目，也可以单独填写项目名。上传或粘贴正文，可选第二版和无指令组。按任务选择精确文本、数值误差、必含词、禁用词、长度或逐字段评分。用同一批题、同一模型、同一重复序号配对。
2. 点「＋ 添加我的 API」，填写兼容地址、密钥和模型。添加或预览不发送题目。点「测试连接」会访问模型列表。确认执行后才发送对应正文、题面、输入和格式要求。参考答案留在本地。
3. 初评请求计划为 **开发题数 × 实际组数 × 每题重复数 × 模型数**。未预留分区时全部题目用于初评。可填[本批金额上限](#amount-control)，预览核对请求数、发往的服务和费用，再确认执行。单路异常单独列出，不补造答卷。
4. 报告内选同一模型的两版，先核对新增错误与关键字段，再看总分和成本。已完成的导入答卷与脚本模拟可做定时回归。在线任务不进入定时回归。

<a id="amount-control"></a>

### 怎样控制费用

初评和迭代各确认一次。输入金额以人民币元计，支持 0.000001 至 2147.483647 元。**留空只限制请求次数和单次输出，不限制金额。** 填写上限时，所有选中模型必须提供每百万 Token 的输入、输出单价。修改预算或模型后，重新预览并确认。

| 步骤 | 确认前看什么 | 金额不足时 |
|---|---|---|
| 初评 | 所有模型合计的预留费用，各模型单独显示请求数与预留 | 整批不启动，可减少模型、案例、重复次数或调整金额 |
| 自动迭代 | 初评历史用量单列。本次包含作答、分析、改稿、重试和独立验收。先按原稿长度估算首批验证和两稿验收所需预留 | 低于起步预留不启动。训练逐次检查，保留验收额度。选稿后用实际两稿长度重新核对，整批不足时不发送验收题，报告标未测 |
| 查账 | 进度页看本批上限，报告看用量和估算。迭代中断时核对已发送次数、已知费用和待结算预留 | 原因分为轮数完成、次数不足、金额不足、服务商异常等。已处理的停止会释放未发出的验收题，再次使用有金额上限的计划须重新预览 |

原站按请求消息的 UTF-8 字节数加 256 的余量、最大输出和配置单价预留。模型返回有效用量后按实际输入、输出 Token 结算，设限任务按请求向上取整到微元。超时或缺用量时保留未结算金额。预留是发送前的保守估算，不能保证完成全部轮次。单价填错、服务商额外收费或异常超报时，已经发出的请求无法撤回，实际费用以服务商为准。此处上限仅覆盖工作台文本初评和单次迭代，项目及账号没有累计限额。

<details>
<summary>个人凭据与团队权限</summary>

[网页配置](apps/web/src/components/PersonalModels.tsx) · [服务端](apps/api/app/personal_models.py) · [权限测试](tests/integration/test_evaluation_personal.py)

默认一次性使用，可选择加密保存。个人模型与账号绑定，其他项目成员不能复用。服务端派发前检查账号、项目、模型和地址。个人授权失效时不会改用团队密钥。密钥不要写入 URL、Skill、题单或日志。

- 本机默认首次添加时在服务账号的 `~/.config/loopforge/model-vault.key` 创建权限 0600 的主密钥。API 与独立 worker 须共享同一主密钥。分机部署可通过密钥管理服务向两者注入相同的 `LOOPFORGE_MODEL_VAULT_KEY`（Fernet 格式）。不要将主密钥提交仓库、写入数据库或和数据库备份放在一起。遗失主密钥后需重新添加个人配置。
- 已提交的临时凭据与单个计划绑定，成功或失败时删除，异常中断最长保留有效期 24 小时，过期即拒用，运行中的 worker 定期清理。手动删除和管理员重置账号密码使相应配置不再可用，不撤回已发请求，也不会吊销服务商原始 Key。站点能够解密用于执行，须信任部署环境。尚未验证公网多租户运维。

</details>

<a id="v14-guide"></a>

### V1.4 · 一份案例表从初评到换稿审批

1. **分组和预留**　在 Prompt 或 Skill 评测中手填「业务分组」，或在[自动评测模板](http://127.0.0.1:8017/api/evaluations/excel/automatic)填写「题族」。同一交易或案例的改写放进同一组。勾选预留，整组选择开发、验证或独立验收。表格第五列「分区」也可直接填这三种用途，预留时每行都要填。确认前检查各区题数、组数和实际初评调用数。没有业务分组的旧数据标为分组未知。
2. **设置风险**　选「逐字段核对」，点「按字段填写」录入文字、数字、是或否、空值。下一条空答案可以沿用上一条的字段名和类型，需填写本题的值。也可直接使用 JSON。按开发题中的参考字段设定条件和关注等级。例如仅对参考结果为「受理」的案例检查手续费偏高、偏低。初评只发送开发题，规则和答案留在本地。分区表保存在项目的评测记录中。手填数据下载为 `cases.json` 时，带预留分区的文件用版本 2，未分区的仍用版本 1。文件不含密钥、风险规则或审批记录。
3. **继续迭代**　展开来源报告，选择起始正文。已预留的题无需再次上传，也不能替换。确认迭代后，改稿端可见开发答案、纠错记录、冻结的风险规则和逐题命中情况。验证题只参与选稿，验收题在有冻结候选后才作答。验证和验收参考答案不发给模型。
4. **看改稿的代价**　对照官方选稿、验证分和独立验收。受保护项沿用原站评分器，含格式、字段集合和嵌套检查。用户指定的关键字段按顶层字段单独统计。条件风险按参考值判断，分新增、消除、持续与无法判断。非数值参考、缺字段或类型错误不能证明金额无偏差。两份正文相同、无候选或验收不完整时不报告改稿收益。
5. **记录意见**　有审批权限的账号可在初评报告核对 V1 原稿与 V2 第二稿。V0 仅作无指令对照。迭代报告的审批单独绑定起始稿、官方入选稿和实际验收证据，站内建议保留原稿时也可查入选稿。确认后追加决定、理由、审批人和时间。验收不完整只能保留或暂缓。没有候选或旧报告缺少核验依据时不能追认。审批不会部署、替换正文、重新评分或调用模型。

同项目内，新版已确认的自动评测按输入和题族检查跨区冲突，预览后再确认也会重查。预留分区只固定用途，不算已使用验收题。旧版未建分区索引的初评不补推用途，已有迭代的使用记录继续校验。不同项目之间不互查，相似题需要业务人员正确分组。

**同一题要多答几遍**　请用「每题每版作答次数」。只做初评时可以保留重复输入，预览会提示首对重复行号。打算继续改稿时请先去重，改稿入口比较最终题面时还会忽略大小写和多余空白。已预留三分区的任务会在初评前拒绝重复。旧报告仍可查看原稿诊断。

<a id="workbench-iteration"></a>
<a id="v11-review"></a>

### V1.1 · 从评测继续迭代

只读报告、导入答卷、无指令组和 Agent 任务不能直接发起自动改稿。

**SkillOpt 输出上限**　在「高级设置」可单独授权每次分析与改稿的输出 Token 数，留空沿用 4096。实际请求取官方请求与授权上限的较小值。提高上限可能增加每次需要预留的金额，不会提高整批预算或改变作答上限。提交前核对预览，运行后在「逐轮修改依据」查看每次记录。历史回执缺少的参数不补推。

1. **先选稿看诊断**　在已完成的自动文本评测报告展开「继续自动迭代」，选 V1 或 V2。查看独立题、题族、有效题次、对错、复答波动及缺失或异常数量。未补题或临时密钥已释放也可看。只读用户点「查看原稿诊断」。个人模型来源仅原账号可查，团队来源按项目读权限查看。诊断只读历史回执，不占题、不调模型。填写改进目标，从开发题共有字段中勾选要重点复核的项目，也可手填。预览时检查字段是否适用于每一题。
2. 初评实际回答的题全部作为开发题，按本次配置重新作答。已预留时沿用原分区。未预留或旧报告需另给验证题与独立验收题。每组至少一题，原站三个分区合计 6 至 96 题。每行一个 JSON 对象，包含 `id`、`family`、`prompt`、`expected`，可附 `input` 和 `should_trigger`。严格字段任务也可用原站 Excel 模板。题号须唯一，题族和同一输入不得跨区。同项目确认时预占。已发出的验收输入不可再次使用，正常结束或已处理的中断会释放未发出的验收题。同族新题只可留在原分区。请为同义变体标注同一题族。
3. **确认执行授权**　项目编辑者在原项目发起。团队接口需重新输入执行口令。个人模型可选已保存的同配置，或在来源报告点「新建临时授权」。服务地址、模型、输出上限和用量参数名须一致。新授权的单价按本次预览核对，不改历史计费。新临时授权只可用于该来源的一次迭代，不出现在普通评测模型列表。未提交 1 小时失效，提交后最长有效 24 小时，正常完成、失败或已处理的取消会清理。启动和每次派发均检查权限与凭据，不回退到旧密钥。
4. **预览再启动**　预览核对来源回执、评分、模型和发送范围，不调用模型。历史实耗只计所选版本。作答上限含训练和两稿验收，改稿另计，两项均含重试。训练最低预留按 GEPA 首轮或 SkillOpt 固定周期计算，不含改稿，额外验证、复验和重试可能使训练提前结束。默认按[研究入口共用的请求测算](packages/evaluation/iteration_budget.py)给出两项上限，想手调可展开「高级设置」。每次输出上限与[金额预算](#amount-control)独立核对。更换授权、题目、参数或预算后重新预览确认。
5. **看选稿和交付**　Prompt 用官方 GEPA，Skill 用官方 SkillOpt，只改正文，文件头保留。作答端每次只看到当前正文、单题和输出要求。改稿端只接收开发证据，验证分用于选稿。报告分别展示官方选择、验证成绩、独立验收和本次用量。按[三稿口径](#three-version-example)看新增修复、恢复、丢失修复、新增误伤及受保护项损失。新版另列指定关键字段和风险。缺少同题同遍答卷时标未测。原稿和最佳稿各验一遍无法判断复答稳定性。用量齐全且单价已知时按输入和输出 Token 估算费用，实际费用以服务商为准。原评测报告保持不变，由用户决定是否采用新稿。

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

- 有标准答案时使用既有交付约定。相对原稿至少多对一道题、没有新增整题错误、没有关键字段损失。原站自动迭代另按既有完整检查处理任何已通过的字段与格式退化，只指定少数关键字段不会缩小检查范围。开放任务按事先约定的标准与复核证据判断。缺少独立验收或存在未解决的关键分歧时，不建议自动换稿。用户决定是否采用。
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
| V1.4 社区超市免运费，浏览器离线替身 | 从空工作台录入 6 题、3 组，开发、验证、验收各 2 题。初评 2 次，GEPA 迭代 13 次含 4 次验收。原稿把正好达到门槛的拼单判成收费，验收 1/2 → 2/2，修复 1 题、误伤 0 题 | 预设回包验证操作和核算。模拟审批采用，复查原始导出未变。不能据此推断新业务的真实提升或模型成本 |
| V1.4 剧院改签，浏览器离线替身 | [8 题 5 组](apps/web/tests/evaluation.mjs)分开发 2、验证 2、独立验收 4。三组初评 6 次，GEPA 迭代 17 次含验收 8 次。入选稿验证 2/2，验收从 3/4 变成 1/4，修复 1 题、误伤 3 题。3 题丢失受保护项，其中 1 题丢失指定的「处理」。3 道适用题新增多收、少收各 1 次 | 特意设置验证好、交付退化的回包，确认报告能识别并记录保留原稿的理由。不能据此评价模型或优化器能力 |
| V1.3 图书调拨，站内新任务 | [8 次执行](docs/checkpoints/2026-12-31/agent-execution-02/trials.json)中 4 次通过、6 次交文件、误改 4 次、恢复 2 次，另有 2 次缺文件。`b04` 回复正确却没有文件 | C、D 使用相同文件脚本，结果只用于验收工作台 |

<a id="site-integration"></a>

## 现行框架与代码入口

网页和 API 通过 REST 与 SSE 通信。网站用数据库保存任务，研究脚本用本地计划与回执。两边复用评分、证据分区和优化器调度。原站选择一个引擎，研究入口可以组织多路对照。

| 环节 | 读代码的顺序 | 当前边界 |
|---|---|---|
| 工作台评测 | [工作台](apps/web/src/pages/Dashboard.tsx) → [文本预览和确认](apps/api/app/api/routes/evaluation_auto.py)或[任务包](apps/api/app/api/routes/evaluation_jobs.py) → [评测 worker](apps/worker/evaluations.py) | 自动文本评测可从[报告续接迭代](apps/web/src/components/EvaluationIteration.tsx)。导入答卷、无指令对照、历史归档和 Agent 任务只做评测 |
| 工作台工作簿 | [选题](apps/web/src/components/WorkbookForm.tsx) → [预览、确认](apps/api/app/api/routes/evaluation_jobs.py) → [同一评测队列](apps/worker/evaluations.py) → [绑定执行回执](apps/api/app/evaluation_workbooks.py) → [原站报告](apps/web/src/components/WorkbookReport.tsx) | 复用P1 的官方执行和独立检查。按公开训练题逐份产生文件，无模型、训练或自动选稿。报告和下载受项目权限及文件摘要校验保护 |
| 业务分区与反馈 | [题族与分区](apps/web/src/components/CasePartitions.tsx) → [项目内核对](apps/api/app/iteration_inputs.py) → [规则与验收](packages/evaluation/business_risk.py) → [开发反馈](packages/optimizers/site_feedback.py) | 判断条件用参考值，验收明细只显示区内顺序、状态和丢失项 |
| 采用意见 | [原站报告](apps/web/src/components/IterationRisk.tsx) → [审批](apps/web/src/components/EvaluationApproval.tsx) → [核验](apps/api/app/iteration_review.py) → [追加记录](apps/api/app/api/routes/evaluation_reviews.py) | 启动时在原数据库新增 `iteration_decisions` 表，不改写历史报告 |
| 文本金额控制 | [初评逐单预留](apps/api/app/evaluation_text.py) → [迭代金额检查](apps/api/app/iteration_amount.py) → [模型发送与结算](apps/api/app/iteration_model.py) | 单次运行共用金额，作答、改稿分开计数。仅发生在发送边界，不改变官方评分或选稿 |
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
<summary>V1.4 原站离线复核</summary>

需本地已安装锁定的优化器依赖和 Chrome。浏览器测试新建临时数据库，在模型发送边界使用本地替身。浏览器命令依次覆盖首次使用和预算纠错、手填与 Excel 及两次审批、旧报告补题与两条迭代、多模型与账号隔离。

```bash
.venv/bin/python -B -m pytest -q tests/integration/test_{business_decisions,business_risk,business_sheet_partitions,workbench_reservations,evaluation_auto,evaluation_personal,evaluation_iteration,iteration_partitions,iteration_amount}.py
npm --prefix apps/web test
npm --prefix apps/web run build
node apps/web/tests/evaluation.mjs --first-use
node apps/web/tests/evaluation.mjs --business-cycle
node apps/web/tests/evaluation.mjs --iteration
node apps/web/tests/evaluation.mjs --automatic --multi-api
```

本机具备工作簿和沙箱依赖时，还可核对共享的项目权限和两版 Agent 答卷的费用归属。以下测试使用本地脚本或模拟传输，不需要模型密钥。执行期间保持代码版本不变，网关代码变化会使旧预览失效。

```bash
node apps/web/tests/evaluation.mjs --workbook
node apps/web/tests/evaluation.mjs --agent-execution
LOOPFORGE_LOCAL_SANDBOX_TEST=1 .venv/bin/python -B -m pytest -q \
  tests/integration/test_evaluation_{agent_execution,agents,dispatch,pi_gateway,schedules}.py \
  -k 'test_p3_library_real_tools_no_model or test_two_pi_versions or test_local_transport or test_pi_native_matrix or test_local_regression_sandbox'
```

</details>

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

<a id="freeze-20261231"></a>

### V1.4 工程冻结 · checkpoint-2026-12-31

- **获取同一版本**　可在新目录执行 `git clone --branch checkpoint-2026-12-31 --single-branch https://github.com/70122017/LoopForge.git LoopForge-frozen`，再按[快速启动](#quick-start)安装依赖。训练 Skill 还需[锁定版官方源码](#skillopt-install)。标签对应工程里程碑，Python 与前端包版本保持不变。
- **提交范围**　仅纳入审核过的源代码、测试、README 与忽略规则，保留原有公开样例和历史回执。新增数据库带后缀备份及根目录 `backups/`、`tmp/` 的排除规则。逐项核对 36 个敏感或临时路径，复核 Git 文件清单、嵌套 ZIP 和 GZip 回执。保留空密钥模板 `.env.example`，本机配置、数据库及备份、运行产物、依赖缓存和未开验数据不入库。
- **原站复查**　从候选 Git 文件导出独立副本，使用现有 Python 3.13.9 依赖和按锁文件重装的前端依赖。Ruff、63 项前端测试及生产构建通过。Chrome 首次启动检查一度超时，重跑原脚本通过首次使用、Prompt 和 Skill 三条流程。使用临时数据库和本地模拟回答，不使用模型 API 或订阅。保留原有实验结论及停止边界。
- **本地后端回归**　按 [CI 清单](.github/workflows/ci.yml)分三组，在隔离副本运行 227 个测试模块。分别通过 747、795、752 项，共 2,294 项通过，0 项失败。36 项因缺工作簿缓存及回执、Harbor 等沙箱、相邻邮件项目、BANKING77 文件或本机中期摘要而跳过。旧回放另提示未安装可选的 `json_repair`，不具备畸形 JSON 的自动修复能力。以上为本地结果，远端检查以 GitHub Actions 为准。

<a id="p1-integration-review"></a>

### V1.4 后的五项 P1 接入修复

基于 GEPA 0.1.4 和经校验的 [SkillOpt 0d4e5f1](packages/optimizers/skillopt_runtime.py)。上轮 P0 覆盖了结束原因、轮次预留和慢更新参考值，本轮进一步检查实际发送的参数、同时在途的请求、评分证据和初评到迭代的衔接。所有新调用均使用本地替身。

| 项目 | 修复前复现 | 修复后用相同入口核对 |
|---|---|---|
| [改稿上限](tests/integration/test_skillopt_editor_io.py) | 官方传入 16384，但接入层丢弃该参数。改授权值返回 422，报告也无法证明发出了什么 | [工作台](apps/api/app/api/routes/evaluation_iteration.py)把授权写进预览和任务，按[共用逻辑](packages/optimizers/skillopt_business.py)取较小值。留空、授权 2048、授权 20000 时分别实发 4096、2048、16384。改预览后确认返回 409，排队后篡改时零派发。研究端预留沿用其自身配置，模拟上限 512 却返回 513 时先记用量再报错 |
| [并行反思](tests/integration/test_skillopt_parallel_wire.py) | 旧通信锁覆盖发送和等候，原站第 6、7 次请求无法重叠，研究端也串行 | [工作进程](packages/optimizers/skillopt_worker.py)给同批独立反思编号，按编号回传。5 条逆序回复逐条匹配，错误编号能中止。次数只够 1 条或金额只够 1 条时仅派发 1 条，等在途调用结算，待结金额归零，未发送独立验收题 |
| [数值容差](tests/integration/test_iteration_policy.py) | 同答 105、参考 100 时，容差 0 和 4 均判错，但编辑请求无法区分这两个标准 | [开发目标](packages/evaluation/iteration.py)读取评分器的实际绝对和相对容差。检查直接改稿、GEPA、SkillOpt 和慢更新失败证据。103 在两种标准下分别判错、判对。原站相对容差为 0，研究入口另测 0.01 |
| [条件风险](tests/integration/test_iteration_policy.py) | 原站可冻结条件规则，研究计划和逐题反馈缺失对应信息 | 两端复用[规则校验和逐题归因](packages/evaluation/business_risk.py)。只使用开发数据，检查命中、不适用、缺字段、无规则和条件仅在验收区出现。成功与失败反思均可单独剥离进度反馈并保留风险。用印刷历史开发作答加一条示例规则，160 条原判分全一致，32 条适用、7 条命中。条数包含重复观察 |
| [重复输入](tests/integration/test_workbench_reservations.py) | 仅初评允许重复，直到继续迭代才报错 | [预览和原稿诊断](apps/api/app/iteration_inputs.py)复用优化入口的比较规则。两条重复行仅评测仍得到两份答卷，预留分区提前拒绝，旧报告提示重复后无需补题或重新授权。保留跨分区、题族与已使用验收题检查 |

**实际入口与旧档**　Chrome 使用临时数据库、模拟模型及测试凭据。Prompt 从初评 6 次到作答 12 次、改稿 1 次，Skill 从初评 6 次到作答 22 次、分析与改稿 10 次。Skill 在网页授权 2048，预览、传输及逐轮报告一致。剧院改签另测两条条件风险，初评 6 次，迭代 17 次含验收 8 次。[星台回放](tests/integration/test_codex_boundary.py)最初因新增字段无法逐项对齐，旧协议保留原回执格式后 248 份均可重放，官方选择、跨周期记录和版本一致。另复查报名与印刷的 6 个历史窗口，63 次错误作答的参考值均进入重建的[慢更新请求](tests/integration/test_skillopt_epoch_references.py)。

**独立复查**　后端相关回归分五组运行，分别通过 177、145、17、141、58 项，合计 538 项。前端 63 项通过，生产构建、上述三条 Chrome 流程、Ruff 与 `git diff --check` 通过。覆盖无金额上限的排队篡改、同批异常结算、条件风险与跨轮反馈组合、历史回放和原站旧报告。没有运行全仓所有测试。

**适用边界**　锁定版 SkillOpt 按反思完成顺序收集建议，真实并发可能改变 Merge 中的排列。需要严格共享前缀、按旧回执恢复或受旧接口总 Token 余额约束的路径保留顺序传输。请求内容变化时仍按摘要停止复用，不将不同请求视作相同。合并、选稿及跨周期更新沿用官方流程。Codex 订阅没有可传的单次输出上限，不虚报已经限额。旧档不回填、不重选，本轮没有测量真实耗时、费用或改稿收益，未恢复采购实验或使用未开验题。

### V1.4 后的三项接入修复

对照 GEPA 0.1.4 和 [SkillOpt 锁定源码](packages/optimizers/skillopt_runtime.py)，仅改项目接入。已有的单轮成功、普通反思和金额预留测试没有覆盖异常改稿正文、后轮缓存和慢更新最终请求。

| 复查入口 | 修复前复现 | 修复后用相同输入核对 |
|---|---|---|
| [工作台改稿](tests/integration/test_iteration_amount.py) · [研究入口](tests/integration/test_observatory_study.py) | 正文相同，`length` 已停止，但 `max_tokens`、`content_filter`、`error` 各继续发送 10 次模拟验收并产生通过报告。星台文本传输还可能接收工具回合的残余文字 | [GEPA 调用端](packages/optimizers/web.py)先记录用量再校验结束原因。显式结束标记须为 `stop`，缺省沿用历史兼容。三个原失败用例各计 5 次作答和 1 次改稿，候选、验收请求和完成报告均为零。正常组仍验收 10 次。研究入口按已返回的用量结算，Agent 仍能使用工具 |
| [工作台两轮](tests/integration/test_iteration_amount.py) · [研究入口四轮](tests/integration/test_gepa_site_feedback.py) | 上限 25 次时，原站只用 20 次便结束第一轮，放宽到 28 次才跑完。研究入口 40 次只能跑三轮 | [首轮预留与逐轮需求](packages/loop_core/budget.py)按题数统一计算。先验证原稿，首轮预留父稿、候选与候选验证。仅当所有可能父稿的整批作答均可复用时，后轮省去父稿预留。两轮实用 25 次（含 10 次验收），四轮训练实用 40 次。改稿独立计数。上限少一次或 Token 收紧使缓存失效时按剩余额度停止 |
| [SkillOpt 双入口](tests/integration/test_skillopt_site_feedback.py) · [旧开发答卷](tests/integration/test_skillopt_epoch_references.py) | 同题答 A，开发标准由带空白的 B 换成 C，慢更新比较文本仍相同。用原接入层重建报名、印刷六个跨周期窗口，失败侧可见完整参考值 0/63 | [业务适配器](packages/optimizers/skillopt_defaults.py)只将失败开发侧已有的参考文本附在 `fail_reason` 中，沿用精确文本转义。核对 Slow Update 和 Meta Skill 实际收到的消息。历史 120 对、240 份开发答卷逐题评分不变，重建的慢更新请求可见完整参考值 63/63，覆盖 26 对持续失败。两侧都错时各附一次，可能增加输入量 |

**独立复查**　固定代码后三组离线回归分别通过 177、140、17 项，共 334 项。覆盖原站与研究入口、计费和隔离、[预算预检](tests/integration/test_codex_costs.py)、[星台历史选稿](tests/integration/test_codex_skillopt.py)、[租赁排播旧结果](tests/integration/test_gepa_skill_v3.py)及[原报告重算](tests/integration/test_iteration_outcomes.py)。6 开发加 6 验证的全对模拟任务，首轮需有 24 次容量，实耗 12 次训练作答。23 次在预览时拒绝，原来的 29 和 30 次均可完成。新增预算依赖已计入研究计划的源码摘要。一次复测期间源码发生变更，确认校验在验收前阻止执行，固定版本重跑通过。Ruff 静态检查、改动段格式和差异检查通过。

**证据范围**　上述次数来自本地模拟和历史开发答卷重组。计数包含旧回执中的重复观察，不代表独立题数。未把新消息写回原档，也未据此推算模型提升。公开租赁、排播 GEPA 旧档的 24 份改稿缺少结束标记，无法逐次判定当时是否截断。验证和验收答案不作反思材料。未使用真实 API、订阅会话、采购实验或未开验题。

### 之前的复查

| 范围 | 验收证据 | 边界 |
|---|---|---|
| V1.4 P1 费用 | 原站没有可填写的人民币上限，迭代预览还要求手估两个次数。[初评](tests/integration/test_evaluation_auto.py)两模型共需预留 ¥0.020232，少 1 微元整批拒绝，等额时模拟 8 次合计 ¥0.000128。[迭代](tests/integration/test_iteration_amount.py)复查缺价、并发、篡改、重复提交、异常用量与全文变长后验收余额不足 | 拦截的请求仍属于优化器的尝试，费用报告只计实际派发。模拟并发使用本地 SQLite，未核对真实服务商账单 |
| V1.4 P1 首次体验 | [社区超市从空项目开始](apps/web/tests/evaluation.mjs)，复现并修复了首次创建后报告暂时缺少迭代权限。初评、迭代均先尝试 ¥0.000001，上限不足零发送。改为各 ¥1 后分别核对 ¥0.000028、¥0.000182，刷新可查审批，历史 Agent 报告 216 条仍可读 | Chrome 390 和 1280 像素视窗。模拟业务同事的首次使用，未邀请外部人员或接入公司数据 |
| V1.4 P1 反查 | 预算中断时后台曾覆盖停止原因，SkillOpt 实际未发出的改稿曾多算 1 次。相同确认曾在未使用的验收题释放后再次返回 202，设限后旧确认返回 409。核查改动预算、移除排队中的限额、改写报告金额与未设限旧传输接口 | 设限任务重新预览后可发起新运行。未改 GEPA、SkillOpt 算法和历史回执 |
| V1.4 P1 双稿查账 | [沙箱补测](tests/integration/test_evaluation_dispatch.py)发现 OpenCode 和 Pi 双稿任务完成后导出报 `invalid_trial`。D 组答卷改成 V1/V2 时沿用旧编号，现与脚本执行共用[按版本计算编号](apps/api/app/evaluation_versions.py)的逻辑。逐条核对报告、明细和账目，篡改账目仍返回 409 | 修正新任务的保存，未改写旧库。已有编号错误的旧报告不会自动修复。Pi 重复提交测试曾跨越本次代码变动，核对前后运行版本摘要后，同版复测通过 |
| V1.4 P1 离线验收 | 后端相关回归 715 项通过，另补跑 8 项本地沙箱均通过。前端 60 项、生产构建、Ruff、差异检查通过。Chrome 跑通首次使用、剧院改签、旧报告迭代、多模型、工作簿和 Agent 六条流程 | 社区超市 6 题分三组，初评 2 次，迭代 13 次含最后 4 次独立验收。预设答卷从 1/2 到 2/2，修复 1、误伤 0。用于核对证据和操作流程，不能推断真实模型收益 |
| V1.4 分区 | 旧站手填丢题族、带分区列 Excel 和自动预留接口返回 422。[手填与表格](apps/web/tests/business-partitions.mjs)已覆盖分区保存、重新载入和旧版兼容。[跨任务复查](tests/integration/test_workbench_reservations.py)发现两份预览可先后将同一输入用于开发和验收，现两种提交顺序均由 202 改为 409 | 预览和初评不消耗独立验收名额。多模型的首次评测只发送开发题 |
| V1.4 风险 | 单稿和含无指令对照的初评原先不接受风险规则，迭代也缺逐题风险证据。[已用回执复算](tests/integration/test_business_risk.py)核对租赁、排播 128 对，原稿答对 34 次、SkillOpt 稿答对 37 次，修复 6 次、误伤 3 次，另有 15 对两稿都错且丢失了已通过的检查项。剧院改签分别核对 GEPA 与四轮 SkillOpt 的实际改稿请求 | 历史分数未变。无匹配条件、方向无法判断、关键字段未指定和实测零损失分开显示 |
| V1.4 审批 | 三版本初评和迭代审批原先分别返回 422、404。[审批复查](tests/integration/test_business_decisions.py)覆盖权限、错版本、陈旧意见、来源及答卷变化、无候选、验收中断与历史报告。浏览器从初评暂缓到迭代保留原稿，刷新后两份意见仍可查 | 审批不改变原评测导出、官方决策和实际调用数 |
| V1.4 P0 离线验收 | 后端相关回归 674 项通过，前端 55 项通过，生产构建、Ruff 和差异检查通过。Chrome 覆盖手填导出再导入、Excel 分区、多模型替身、旧报告补题、Prompt 和 Skill 迭代、风险与审批 | 未开启 `LOOPFORGE_LOCAL_SANDBOX_TEST`，跳过 8 项依赖 Harbor、OpenCode 或 Pi 的测试。新业务使用预设答卷，未测真实模型能力和业务人员独立使用效果 |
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
