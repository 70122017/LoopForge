import { useState } from "react";
import { useQuery } from "../hooks/evaluation";
import { writable, useIdentity } from "../Access";
import { Project } from "../hooks/useApi";

type TaskNames = { name: string; project: string; pid: string; canCreate: boolean; sameName: boolean };
export function taskInput({ name, project, pid, canCreate, sameName }: TaskNames) {
  const title = name.trim();
  if (!title) throw Error("请填写任务名称。");
  if (pid) return { name: title, project_id: Number(pid) };
  if (!canCreate) throw Error("请选择可编辑的项目。");
  const chosen = project.trim() || (sameName ? title : "");
  if (!chosen) throw Error("请填写新项目名称。");
  return { name: title, new_project: chosen };
}

// A new project is allocated at preview. Select it on subsequent edits to avoid creating duplicates.
export function useTaskBasics({ sameName = false } = {}) {
  const { user, refreshProjects } = useIdentity();
  const projects = useQuery<Project[]>("/api/projects");
  const [created, add] = useState<Project[]>([]);
  const [pid, select] = useState("");
  const [name, title] = useState("");
  const [project, rename] = useState("");

  function details() {
    return taskInput({ pid, name, project, canCreate: user.can_create, sameName });
  }

  async function assign(id: number) {
    if (!pid) {
      add([...created, { id, name: details().new_project!, adapter_type: "offline", created_at: "" }]);
      select(String(id));
      await refreshProjects();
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
            新项目名称{sameName && "（可选，留空同任务名）"}
            <input
              className="input"
              aria-label="新项目名称"
              maxLength={200}
              value={project}
              onChange={(e) => rename(e.target.value)}
              placeholder={sameName && name.trim() ? "预览时创建 " + name.trim() : "预览时创建"}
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
  return {
    inputs, details, assign,
    needsName: !name.trim(),
    needsProject: !pid && (!user.can_create || (!sameName && !project.trim())),
  };
}
