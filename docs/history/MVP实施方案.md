> 早期设计档案，仅供追溯。当前目标、实现状态和验收方式见 [项目 README](../../README.md)。

# Loop + GEPA Prompt/Skills 自动优化平台：MVP 实施方案

> 实施状态说明：当前是 **GEPA-inspired 反思式基线**，已具备评估—反思—变异—筛选—回归闭环；完整 GEPA 仍是后续算法升级项。

## 1. 实施目标

第一阶段先证明完整技术闭环可运行：输入 Prompt 或 `SKILL.md`、优化目标、被测应用和评估案例后，平台能够自动执行基线、评估、反思、生成候选、筛选、回归并输出分析报告。

MVP 同时支持 Prompt 与 Skills，但分别优化；GEPA 是首个优化策略，Loop 核心不绑定具体业务和算法。

## 2. 总体架构

```text
React Web
   │ REST / SSE
FastAPI API
   ├── Project / Task / Run 管理
   ├── Artifact 与版本管理
   ├── Adapter 配置和连通性检查
   └── 报告查询
   │
Celery + Redis ── Loop Orchestrator
                   ├── Baseline Executor
                   ├── Evaluator / Judge
                   ├── Failure Analyzer
                   ├── GEPA Reflector / Mutator
                   ├── Candidate Evaluator
                   ├── Pareto Selector
                   ├── Regression Runner
                   └── Stop Controller
   │
MySQL
   ├── 配置和运行状态
   ├── Prompt/Skills 版本及血缘
   ├── 案例、轨迹和指标
   └── 报告数据
```

被测 AI 应用通过标准 Adapter 或通用 HTTP API 接入。Prompt 优化允许只返回答案；Skills 优化必须返回工具调用等结构化轨迹。

> 部署边界：Celery/Redis 任务入口已经保留；当前本地一键运行默认使用 FastAPI 进程内后台线程，便于不启动 Redis 也能演示。生产部署需要把同一个 `LoopRunner` 调度到 Celery worker，并用环境变量或外部密钥管理器向 worker 提供凭据。

## 3. 后端核心模块

- `projects`：管理被测 AI 应用及固定接入环境。
- `artifacts`：保存不可变的 Prompt/Skills 版本和版本血缘。
- `datasets`：管理种子案例、平台衍生案例和观察案例。
- `adapters`：屏蔽不同被测系统的请求与响应差异。
- `evaluation`：计算规则指标，并调用 Judge 进行语义评估。
- `optimizers`：定义统一优化策略接口；MVP 实现 GEPA。
- `loop`：驱动多轮执行、检查点、暂停恢复、预算和停止条件。
- `reports`：聚合基线、迭代、候选、指标、回归和成本信息。

Prompt 与 Skills 共用 Loop；对象差异放在 `strategies/prompt.py` 和 `strategies/skill.py`。

## 4. 单次 Run 的核心流程

```text
冻结 Run 配置与起始版本
→ 校验 Adapter、数据集和预算
→ 执行基线并评分
→ 聚类失败 + 分析关键失败
→ GEPA 根据优化目标和反馈生成候选
→ 并行执行候选并评分
→ 硬约束过滤 + Pareto 筛选
→ 回归测试
→ 保存主候选/观察候选/淘汰候选
→ 判断继续、暂停或停止
→ 生成推荐结果与在线分析报告
```

默认候选策略为局部修复 70%、整体重写 30%。

## 5. 核心数据模型

- `projects`：项目与被测应用配置。
- `optimization_tasks`：长期优化目标及对象类型。
- `runs`：每次执行的冻结配置、状态、预算和停止原因。
- `artifacts`：Prompt/Skills 原文、类型、哈希和来源。
- `artifact_versions`：版本文本、父版本、策略及变更说明。
- `datasets` / `test_cases`：数据集、种子/衍生类型和置信度。
- `executions`：某版本在某案例上的输出、耗时、Token 和错误。
- `traces`：意图、工具、字段、参数、结果等结构化轨迹。
- `metric_definitions` / `metric_results`：指标配置及评分结果。
- `reflections`：失败聚类、根因和改进建议。
- `candidates`：候选状态、父版本、变异策略和综合得分。
- `checkpoints`：Loop 可恢复状态与幂等键。
- `reports`：报告快照和推荐结论。

大文本和 JSON 先存 MySQL；若执行轨迹快速膨胀，再引入对象存储，不阻塞 MVP。

## 6. Adapter 最小协议

请求：

```json
{
  "run_id": "run_xxx",
  "case_id": "case_xxx",
  "artifact_type": "prompt",
  "artifact_content": "...",
  "input": {"question": "..."},
  "timeout_ms": 60000
}
```

响应：

```json
{
  "answer": "...",
  "trace": {
    "intent": "...",
    "tool_calls": [],
    "field_mappings": []
  },
  "usage": {"input_tokens": 0, "output_tokens": 0},
  "latency_ms": 0,
  "error": null
}
```

Skills 任务要求 `trace.tool_calls` 可用于验证触发、参数和工具结果；Prompt 任务的 `trace` 可以为空。

## 7. API 第一批接口

- `POST /api/projects`：创建项目并配置 Adapter。
- `POST /api/projects/{id}/connection-test`：测试被测应用连接。
- `POST /api/tasks`：创建 Prompt 或 Skills 优化任务。
- `POST /api/tasks/{id}/runs`：选择起始版本并创建 Run。
- `POST /api/runs/{id}/start`：启动 Loop。
- `POST /api/runs/{id}/pause`：请求安全暂停。
- `POST /api/runs/{id}/resume`：从检查点恢复。
- `GET /api/runs/{id}`：查询阶段、预算和指标进度。
- `GET /api/runs/{id}/candidates`：查看候选与 Pareto 结果。
- `GET /api/runs/{id}/report`：查看在线优化报告。
- `GET /api/artifact-versions/{id}/download`：下载优化版本。

运行进度第一版可使用 SSE，避免引入更复杂的双向通信。

## 8. 建议代码结构

```text
apps/
  api/                  # FastAPI API
  worker/               # Celery worker 入口
  web/                  # React 管理页面
packages/
  loop_core/            # 状态机、编排、预算、检查点
  gepa_optimizer/       # Reflector、Mutator、Selector
  evaluation/           # 指标、Judge、回归
  adapters/             # 标准 Adapter 与通用 HTTP Adapter
  artifact_strategies/  # Prompt/Skills 独立策略
  reporting/            # 报告聚合
infra/
  docker-compose.yml
  mysql/
  redis/
tests/
  unit/
  integration/
  e2e/
```

## 9. MVP 实施顺序

1. 建立 FastAPI、MySQL、Redis、Celery 和 React 工程骨架。
2. 完成 Artifact、Task、Run、Case、Execution、Candidate 数据模型。
3. 完成 Mock Adapter 与通用 HTTP Adapter。
4. 跑通单版本、单案例的执行与评分。
5. 实现最小 GEPA：反思、局部修改、整体重写。
6. 实现候选并行评估、硬约束和 Pareto 筛选。
7. 实现多轮 Loop、预算、停止、检查点、暂停恢复。
8. 增加 Prompt/Skills 策略差异和 Skills 轨迹校验。
9. 完成运行页面、候选对比和在线报告。
10. 接入第一个真实项目并进行端到端验证。

## 10. 第一阶段完成定义

使用一个 Mock 被测应用和一组固定案例，能够完整执行至少两轮优化；每轮产生局部修复和整体重写候选；能够展示指标、Token、耗时、失败分析、候选变化、Pareto 结果和停止原因；任务中断后能够从检查点恢复；Prompt 与 Skills 各跑通一次独立闭环。

## 11. 第一阶段收口验收（已完成）

当前第一阶段按“可复现的离线闭环”完成验收，而不是按“生产级完整 GEPA”验收。

| 验收项 | 状态 | 验证口径 |
| --- | --- | --- |
| Prompt 独立闭环 | 通过 | 真实 `LoopRunner` 离线集成测试覆盖基线、至少两轮、局部修复与整体重写 |
| Skills 独立闭环 | 通过 | 不替换主执行器，验证工具调用、字段映射等结构化轨迹 |
| 候选筛选与血缘 | 通过 | 覆盖硬约束、Pareto、逐案例回归、父版本和多轮版本血缘 |
| 指标与报告 | 通过 | 保存原始指标、综合效用、Token、耗时、失败分析、候选比较和停止原因 |
| 暂停与恢复 | 通过 | 在安全轮次边界持久化完整检查点，恢复时不重跑基线和已完成轮次 |
| Web 演示链路 | 通过 | 创建、运行监控、候选比较和报告页面读取真实 API 数据 |
| 凭据与连通性 | 通过 | 新建 Run 不持久化明文密钥，连接测试执行真实 Adapter 健康检查 |
| 自动化验证 | 通过 | `pytest -q`、`ruff check packages apps tests scripts`、`npm run build` 作为统一门禁 |

第一阶段仍明确不包含：GEPA 论文算法的完整复现、真实业务效果结论、跨进程生产级密钥托管、分布式故障恢复以及大规模并发压测。这些边界不阻塞第二阶段实验，但不能在简历或报告中被描述为已经完成。

进入第二阶段后，应冻结本阶段离线用例作为回归集，选择一个真实应用，使用固定数据划分和多随机种子，对比原始版本、人工调优版本和 LoopForge 版本。只有真实目标上的质量、成本、延迟与回归安全均有可复现实验记录，才能形成项目的核心效果结论。
