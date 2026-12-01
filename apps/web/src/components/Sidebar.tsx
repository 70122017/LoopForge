import type { View } from "../App";

interface SidebarProps {
  currentView: View;
  onNavigate: (view: View) => void;
}

const navItems: { view: View; label: string; icon: string }[] = [
  { view: "dashboard", label: "总览", icon: "◈" },
  { view: "create", label: "创建优化任务", icon: "＋" },
  { view: "monitor", label: "Loop 运行监控", icon: "◎" },
  { view: "candidates", label: "候选对比", icon: "◇" },
  { view: "report", label: "优化报告", icon: "▤" },
];

export default function Sidebar({ currentView, onNavigate }: SidebarProps) {
  return (
    <aside className="side">
      <div className="brand">
        <div className="logo">LF</div>
        <div>
          <b>LoopForge</b>
          <small>Reflective Optimization Studio</small>
        </div>
      </div>
      <div className="label">WORKSPACE</div>
      <nav className="nav">
        {navItems.map((item) => (
          <button
            key={item.view}
            className={currentView === item.view ? "active" : ""}
            onClick={() => onNavigate(item.view)}
          >
            {item.icon}　{item.label}
          </button>
        ))}
      </nav>
      <div className="label" style={{ marginTop: 18 }}>
        SYSTEM
      </div>
      <nav className="nav">
        <button>⚙　模型与 Adapter</button>
        <button>⌁　评估指标</button>
      </nav>
      <div className="budget">
        <div className="flex between">
          <small>本月 Token 预算</small>
          <b>63%</b>
        </div>
        <div className="bar" style={{ margin: "9px 0" }}>
          <span style={{ width: "63%" }} />
        </div>
        <small>3.16M / 5M tokens</small>
      </div>
    </aside>
  );
}
