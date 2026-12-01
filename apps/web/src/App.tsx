import { useState } from "react";
import Sidebar from "./components/Sidebar";
import Dashboard from "./pages/Dashboard";
import CreateTask from "./pages/CreateTask";
import Monitor from "./pages/Monitor";
import Candidates from "./pages/Candidates";
import Report from "./pages/Report";
import "./styles/global.css";

export type View = "dashboard" | "create" | "monitor" | "candidates" | "report";

const viewTitles: Record<View, [string, string]> = {
  dashboard: ["Optimization workspace", "平台总览"],
  create: ["Configure run", "创建优化任务"],
  monitor: ["Live orchestration", "Loop 运行监控"],
  candidates: ["Pareto frontier", "候选版本对比"],
  report: ["Explainable outcome", "优化分析报告"],
};

export default function App() {
  const [view, setView] = useState<View>("dashboard");
  const [theme, setTheme] = useState<"dark" | "light">(() => {
    try {
      return (localStorage.getItem("loopforge-theme") as "dark" | "light") || "dark";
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

  const [eyebrow, title] = viewTitles[view];

  return (
    <div className="app" data-theme={theme}>
      <Sidebar currentView={view} onNavigate={setView} />
      <main className="main">
        <header className="top">
          <div className="flex">
            <div>
              <div className="eyebrow">{eyebrow}</div>
              <h1 className="title">{title}</h1>
            </div>
          </div>
          <div className="actions">
            <span className="tag">
              <i className="dot" /> 系统运行正常
            </span>
            <button className="icon" onClick={toggleTheme}>
              {theme === "dark" ? "☀" : "☾"}
            </button>
            <button className="btn primary" onClick={() => setView("create")}>
              ＋ 新建任务
            </button>
          </div>
        </header>
        {view === "dashboard" && <Dashboard />}
        {view === "create" && <CreateTask />}
        {view === "monitor" && <Monitor />}
        {view === "candidates" && <Candidates />}
        {view === "report" && <Report />}
      </main>
    </div>
  );
}
