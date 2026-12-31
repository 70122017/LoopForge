import { useState } from "react";
import { useQuery } from "../hooks/evaluation";
import { writable, useIdentity } from "../Access";
import { Project } from "../hooks/useApi";

// A new project is allocated at preview. Select it on subsequent edits to avoid creating duplicates.
export function useTaskBasics() {
  const { user } = useIdentity();
  const projects = useQuery<Project[]>("/api/projects");
  const [created, add] = useState<Project[]>([]);
  const [pid, select] = useState("");
  const [name, title] = useState("");
  const [project, rename] = useState("");

  function details() {
    if (!name.trim() || (!pid && (!user.can_create || !project.trim())))
      throw Error("请填写任务名称，选择或新建项目。");
    return {
      ...(pid ? { project_id: Number(pid) } : { new_project: project.trim() }),
      name: name.trim(),
    };
  }

  function assign(id: number) {
    if (!pid) {
      add([...created, { id, name: project.trim(), adapter_type: "offline", created_at: "" }]);
      select(String(id));
    }
  }

  const inputs = (
    <>
      <div className="job-basics">
        <label>
          所属项目
          <select className="input" aria-label="所属项目" value={pid} onChange={(e) => select(e.target.value)}>
            <option value="">{user.can_create ? "新建项目" : "请选择可编辑项目"}</option>
            {[
              ...created,
              ...(projects.data || []).filter(
                (p) => writable(user, p.id) && !created.some((c) => c.id === p.id),
              ),
            ].map((p) => (
              <option value={p.id} key={p.id}>
                {p.name} · #{p.id}
              </option>
            ))}
          </select>
        </label>
        <label>
          任务名称
          <input
            className="input"
            maxLength={100}
            value={name}
            onChange={(e) => title(e.target.value)}
            aria-label="任务名称"
            placeholder="方便以后查找的名称"
          />
        </label>
        {!pid && user.can_create && (
          <label>
            新项目名称
            <input
              className="input"
              aria-label="新项目名称"
              maxLength={200}
              value={project}
              onChange={(e) => rename(e.target.value)}
              placeholder="预览时创建"
            />
          </label>
        )}
      </div>
      {projects.error && (
        <button className="btn" onClick={projects.retry}>
          重新读取项目
        </button>
      )}
    </>
  );
  return { inputs, details, assign };
}
