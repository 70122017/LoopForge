import { useEffect, useState } from "react";
import { api, Project, Task, useApi } from "../hooks/useApi";

export default function Dashboard() {
  const { loading, error, call } = useApi();
  const [projects, setProjects] = useState<Project[]>([]);
  const [tasks, setTasks] = useState<Task[]>([]);

  useEffect(() => {
    call(async () => {
      const [p, t] = await Promise.all([
        api.listProjects(),
        api.listTasks(),
      ]);
      setProjects(p || []);
      setTasks(t || []);
    });
  }, []);

  const runningCount = tasks.filter(t => t.status === "running").length;
  const promptCount = tasks.filter(t => t.artifact_type === "prompt").length;
  const skillCount = tasks.filter(t => t.artifact_type === "skill").length;

  return (
    <section className="view active">
      <div className="hero">
        <div>
          <div className="eyebrow">Reflective Loop · GEPA-inspired</div>
          <h2>让 Prompt 与 Skills 的调优成为可度量的工程闭环</h2>
          <p>以优化目标为驱动，自动执行、评估、反思、生成候选并完成 Pareto 筛选。</p>
        </div>
        <div className="orbit"><i /></div>
      </div>

      {loading && <div className="card"><p style={{textAlign:"center",color:"var(--muted)"}}>加载中...</p></div>}
      {error && <div className="card"><p style={{textAlign:"center",color:"var(--red)"}}>{error}</p></div>}

      <div className="grid stats">
        <div className="card stat"><div className="stat-label">活跃项目</div><div className="stat-value">{projects.length}</div></div>
        <div className="card stat"><div className="stat-label">运行中任务</div><div className="stat-value">{runningCount}</div><div className="delta">{promptCount} Prompt · {skillCount} Skills</div></div>
        <div className="card stat"><div className="stat-label">任务总数</div><div className="stat-value">{tasks.length}</div></div>
        <div className="card stat"><div className="stat-label">系统状态</div><div className="stat-value" style={{fontSize:18}}>正常</div></div>
      </div>
    </section>
  );
}
