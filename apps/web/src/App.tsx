import RegressionSchedules from "./components/RegressionSchedules";
import { useEffect, useState } from "react";
import AccessGate, { writable, useIdentity, Team } from "./Access";
import WorkbookForm from "./components/WorkbookForm";
import BusinessForm from "./components/BusinessForm";
import EvaluationForm from "./components/EvaluationForm";
import Navigation from "./components/Navigation";
import { Datasets, type Cases } from "./components/TestCases";
import { Models } from "./components/PersonalModels";
import Dashboard, { Examples } from "./pages/Dashboard";
import CreateTask from "./pages/CreateTask";
import Monitor from "./pages/Monitor";
import Candidates from "./pages/Candidates";
import Report from "./pages/Report";
import "./styles/global.css";
import "./styles/evaluation.css";
import "./styles/workspace.css";

export type View =
  | "tasks"
  | "examples"
  | "models"
  | "datasets"
  | "dashboard"
  | "create"
  | "monitor"
  | "candidates"
  | "report"
  | "team";

const titles = {
  dashboard: "工作台",
  tasks: "评测任务",
  examples: "使用示例",
  datasets: "数据集",
  models: "模型管理",
  create: "新建评测",
  monitor: "运行监控",
  candidates: "分组对比",
  report: "评测报告",
  team: "账号与权限",
};
export default function App() {
  return (
    <AccessGate>
      <Workspace />
    </AccessGate>
  );
}
function Workspace() {
  const { user } = useIdentity();

  const [route, setRoute] = useState(window.location.hash);
  useEffect(() => {
    function changed() {
      setRoute(window.location.hash);
      window.scrollTo(0, 0);
    }
    window.addEventListener("hashchange", changed);
    return () => window.removeEventListener("hashchange", changed);
  }, []);
  const [name, run, candidate] = route.slice(1).split("?")[0].split("/");
  const view: View =
    Object.hasOwnProperty.call(titles, name) &&
    (writable(user) || !["models", "datasets"].includes(name)) &&
    !(user.local && name === "team")
      ? (name as View)
      : "dashboard";
  const runId = /^[1-9]\d*$/.test(run) ? Number(run) : undefined;
  const requested = runId || (/^p[0-9]+-[a-z0-9-]+$/.test(run) ? run : undefined);
  const setView = (next: View) => {
    const keep = next === "monitor" ? runId : ["report", "candidates"].includes(next) ? requested : undefined;
    const [, id] = location.hash.split("?")[0].split("/");
    const scoped =
      ["report", "candidates"].includes(next) &&
      ["report", "candidates"].includes(view) &&
      id &&
      id !== "archive";
    window.location.hash = scoped
      ? location.hash.replace("#" + view, "#" + next)
      : keep
        ? next + "/" + keep
        : next;
  };
  const candidateId = /^[1-9]\d*$/.test(candidate) ? Number(candidate) : undefined;
  const [theme, setTheme] = useState<"dark" | "light">(() => {
    try {
      return localStorage.getItem("loopforge-theme") === "light" ? "light" : "dark";
    } catch {
      return "dark";
    }
  });

  const toggleTheme = () => {
    const next = theme === "dark" ? "light" : "dark";
    setTheme(next);
    try {
      localStorage.setItem("loopforge-theme", next);
    } catch {}
  };

  const title =
    view === "monitor" && run === "regressions"
      ? "定时回归"
      : view === "create" && run === "prompt"
        ? "Prompt 评测"
        : view === "create" && run === "skill"
          ? "Skill 评测"
          : view === "create" && run === "auto"
            ? "对比两版 Skill"
            : view === "create" && run === "review"
              ? "复核已有答卷"
              : view === "create" && run === "pack"
                ? "Agent 评测"
                : view === "create" && run === "workbook"
                  ? "工作簿执行"
                  : titles[view];
  useEffect(() => {
    document.title = title + " · LoopForge";
  }, [title]);
  const [pending, setPending] = useState<Cases>();
  useEffect(() => {
    if (view !== "datasets") setPending(undefined);
  }, [view]);
  const businessForm = ["auto", "review", "prompt", "skill"].includes(run);

  return (
    <div className="app" data-theme={theme}>
      <Navigation view={view} navigate={setView} dark={theme === "dark"} toggle={toggleTheme} />
      <main className="main">
        {view !== "dashboard" && <h1 className="page-title">{title}</h1>}
        {view === "dashboard" && <Dashboard />}
        {view === "tasks" && <Dashboard tasksOnly />}
        {view === "examples" && (
          <>
            <p className="entry-intro">以下是历史演示，成绩与费用不计入你的任务。查看报告不会调用模型。</p>
            <Examples />
          </>
        )}
        {view === "datasets" && (
          <Datasets
            start={(target, cases) => {
              setPending(cases);
              window.location.hash = "create/" + target;
            }}
          />
        )}
        {view === "models" && <Models />}
        {view === "team" && <Team />}
        {view === "create" &&
          (run === "workbook" && writable(user) ? (
            <section className="view active">
              <WorkbookForm />
            </section>
          ) : businessForm && writable(user) ? (
            <section className="view active">
              <BusinessForm
                key={run}
                initial={pending}
                automatic={run !== "review"}
                single={run === "skill" || run === "prompt"}
                target={run === "prompt" ? "prompt" : "skill"}
              />
            </section>
          ) : user.admin ? (
            <CreateTask pack={run === "pack"} />
          ) : writable(user) ? (
            <section className="view active">
              <EvaluationForm />
            </section>
          ) : (
            <p>当前账号没有可编辑的项目。请联系管理员分配权限。</p>
          ))}
        {view === "monitor" &&
          (run === "regressions" ? (
            <RegressionSchedules key={route} run={candidateId} />
          ) : (
            <Monitor requested={runId} />
          ))}
        {view === "candidates" && <Candidates key={route} requested={requested} />}
        {view === "report" && (
          <Report key={route} requested={requested} candidateId={candidateId} archive={run === "archive"} />
        )}
      </main>
    </div>
  );
}
