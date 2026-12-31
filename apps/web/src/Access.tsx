import {
  createContext,
  useContext,
  useEffect,
  useRef,
  useState,
  type FormEvent,
  type ReactNode,
} from "react";
import { request, RequestError, useQuery } from "./hooks/evaluation";
import type { Project } from "./hooks/useApi";
import "./styles/access.css";

const roles = { viewer: "只读", editor: "编辑", reviewer: "审批", manager: "项目管理员" };
type Role = keyof typeof roles;
type User = { id: number; username: string; admin: boolean; can_create: boolean; enabled: boolean };
type Identity = Omit<User, "enabled"> & {
  roles: Record<number, Role>;
  scope: string;
  approval_token_required: boolean;
  local?: boolean;
};
type Member = { username: string; enabled: boolean; role: Role };
type Change = { actor: string; target: string; change: string; project_id: number | null; at: string };
const api = "/api/auth";
const Context = createContext<{
  user: Identity; logout: () => Promise<void>; refreshProjects: () => Promise<void>;
} | null>(null);
export function useIdentity() {
  return useContext(Context)!;
}
export function writable(user: Identity, id?: number) {
  if (user.admin) return true;
  if (id !== undefined) return ["editor", "manager"].includes(user.roles[id]);
  return user.can_create || Object.values(user.roles).some((r) => r === "editor" || r === "manager");
}
function protectStorage(user: Identity | null) {
  let changed = false;
  try {
    const previous = JSON.parse(sessionStorage.getItem("lf.scope") || "null");
    if (
      !user ||
      user.scope !== previous?.scope ||
      Object.keys(previous.roles).some((k) => user.roles[Number(k)] !== previous.roles[k])
    ) {
      changed = true;
      sessionStorage.removeItem("loopforge.pack.draft.v1");
      sessionStorage.removeItem("loopforge-last-run-id");
      localStorage.removeItem("loopforge-last-run-id");
    }
    if (user) sessionStorage.setItem("lf.scope", JSON.stringify({ scope: user.scope, roles: user.roles }));
    else sessionStorage.removeItem("lf.scope");
  } catch {
    try {
      sessionStorage.removeItem("loopforge.pack.draft.v1");
    } catch {}
  }
  return changed;
}
function announce() {
  try {
    localStorage.setItem("lf.identity", String(Date.now()));
  } catch {}
}
let pendingIdentity: Promise<Identity> | undefined;
function currentIdentity() {
  // Opening a browser workspace can set a cookie. Coalesce overlapping startup checks.
  return (pendingIdentity ??= request<Identity>(api + "/me").finally(() => {
    pendingIdentity = undefined;
  }));
}
export default function AccessGate({ children }: { children: ReactNode }) {
  const [user, set] = useState<Identity | null>();
  const [error, fail] = useState("");
  const [busy, wait] = useState(false);
  const version = useRef(0),
    generation = useRef(0);
  function accept(value: Identity | null) {
    if (protectStorage(value)) generation.current++;
    set(value);
  }
  async function refresh() {
    if (busy) return;
    const current = ++version.current;
    try {
      const data = await currentIdentity();
      if (current === version.current) accept(data);
    } catch (e) {
      if (current !== version.current) return;
      if (e instanceof RequestError && e.status === 401) accept(null);
      else {
        set(undefined);
        fail("无法核实登录状态，请检查 API 服务。");
      }
    }
  }
  async function refreshProjects() {
    // Never reuse a role list fetched before the new project was committed.
    await pendingIdentity?.catch(() => undefined);
    await refresh();
  }
  useEffect(() => {
    const sync = (e: StorageEvent) => {
      if (e.key === "lf.identity") void refresh();
    };
    const check = () => {
      if (!document.hidden) void refresh();
    };
    void refresh();
    const timer = setInterval(check, 15000);
    window.addEventListener("storage", sync);
    window.addEventListener("pageshow", check);
    window.addEventListener("focus", check);
    window.addEventListener("lf-expired", check);
    return () => {
      clearInterval(timer);
      window.removeEventListener("storage", sync);
      window.removeEventListener("pageshow", check);
      window.removeEventListener("focus", check);
      window.removeEventListener("lf-expired", check);
    };
  }, []);
  async function login(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    wait(true);
    fail("");
    const data = new FormData(event.currentTarget);
    try {
      const value = await request<Identity>(api + "/login", Object.fromEntries(data));
      version.current++;
      accept(value);
      announce();
    } catch (e) {
      fail((e as Error).message);
    } finally {
      wait(false);
    }
  }
  async function logout() {
    try {
      await request(api + "/logout", {});
      version.current++;
      location.hash = "";
      fail("");
      accept(null);
      announce();
    } catch {
      window.alert("注销未完成，请检查连接并重试。");
    }
  }
  if (user === undefined && !error) return <main className="lf-login">正在打开工作区…</main>;
  if (user)
    return (
      <Context.Provider key={user.scope + generation.current} value={{ user, logout, refreshProjects }}>
        {children}
      </Context.Provider>
    );
  return (
    <main className="lf-login">
      <form className="card lf-fields" onSubmit={login}>
        <div className="eyebrow">LoopForge · Evaluation Studio</div>
        <h1>登录工作区</h1>
        {user === undefined ? (
          <button type="button" className="btn" onClick={refresh}>
            {error ? "重新连接" : "正在检查登录状态…"}
          </button>
        ) : (
          <>
            <label>
              用户名
              <input
                className="input"
                name="username"
                aria-label="用户名"
                autoComplete="username"
                required
                maxLength={64}
              />
            </label>
            <label>
              密码
              <input
                className="input"
                name="password"
                aria-label="登录密码"
                type="password"
                autoComplete="current-password"
                required
                maxLength={256}
              />
            </label>
            <button className="btn primary" disabled={busy}>
              {busy ? "登录中…" : "登录"}
            </button>
            <small>请使用管理员分配的账号。首次部署需先在服务器创建管理员。</small>
          </>
        )}
        {error && <p role="alert">{error}</p>}
      </form>
    </main>
  );
}
const labels: Record<string, string> = {
  ...roles,
  remove: "移除成员",
  created: "新建账号",
  password_reset: "重置密码",
  password_changed: "修改密码",
  "create:manager": "创建项目",
  "enabled=True": "启用",
  "enabled=False": "停用",
  "create=True": "允许建项目",
  "create=False": "取消建项目",
};
export function Team() {
  const { user, logout } = useIdentity();
  const [revision, bump] = useState(0),
    [project, select] = useState(""),
    [busy, wait] = useState(false),
    [error, fail] = useState(""),
    [ok, saved] = useState("");
  const users = useQuery<User[]>(user.admin ? api + "/users" : null, revision);
  const projects = useQuery<Project[]>("/api/projects", revision);
  const memberUrl = project ? api + "/projects/" + project + "/members" : null;
  const members = useQuery<Member[]>(memberUrl, revision);
  const changes = useQuery<Change[]>(user.admin ? api + "/changes" : null, revision);
  const managed = projects.data?.filter((p) => user.admin || user.roles[p.id] === "manager");
  async function save(url: string, body: object, form?: HTMLFormElement) {
    wait(true);
    fail("");
    saved("");
    try {
      await request(url, body, undefined, url.startsWith(api + "/users/") ? "PATCH" : "POST");
      form?.reset();
      if (url === api + "/password") {
        await logout();
        return;
      }
      bump((n) => n + 1);
      saved("已保存");
    } catch (e) {
      fail((e as Error).message);
    } finally {
      wait(false);
    }
  }
  function submit(url: string) {
    return (e: FormEvent<HTMLFormElement>) => {
      e.preventDefault();
      const data: Record<string, unknown> = Object.fromEntries(new FormData(e.currentTarget));
      if (url === api + "/users") data.can_create = !!data.can_create;
      void save(url, data, e.currentTarget);
    };
  }
  const issue = error || [users, members, projects, changes].find((q) => q.error)?.error?.message;
  return (
    <fieldset disabled={busy} className="lf-team">
      <div className="card">
        <h3>
          {user.username} · {user.admin ? "站点管理员" : "成员"}
        </h3>
        <p>
          {user.admin ? "可管理所有账号和项目。" : "仅显示已授权项目。"}
          {user.can_create ? "可创建项目。" : ""}{" "}
          只读可查阅与导出，编辑可提交评测，审批可记录换稿意见。项目管理员兼有以上权限并可管理普通成员。
        </p>
        <div className="lf-row">
          {projects.data?.map((p) => (
            <span key={p.id}>
              #{p.id} {p.name} · {user.admin ? "站点管理员" : roles[user.roles[p.id]]}
            </span>
          ))}
          {projects.data?.length === 0 && "暂无项目，请联系管理员分配权限。"}
        </div>
        <details>
          <summary>修改我的密码</summary>
          <form className="lf-row" onSubmit={submit(api + "/password")}>
            <input
              type="password"
              className="input"
              autoComplete="current-password"
              placeholder="当前密码"
              name="previous"
              required
            />
            <Password />
            <button className="btn">保存并重新登录</button>
          </form>
        </details>
      </div>
      {(issue || ok) && (
        <div className="card lf-notice" role="status">
          {issue || ok}
        </div>
      )}
      {user.admin && (
        <div className="card">
          <h3>账号管理</h3>
          <form className="lf-row" onSubmit={submit(api + "/users")}>
            <input
              className="input"
              placeholder="新用户名"
              aria-label="新用户名"
              name="username"
              autoComplete="off"
              maxLength={64}
              required
            />
            <Password />
            <label>
              <input type="checkbox" name="can_create" /> 允许新建项目
            </label>
            <button className="btn primary">创建账号</button>
          </form>
          {users.data
            ?.filter((u) => !u.admin)
            .map((u) => {
              const url = api + "/users/" + u.id;
              return (
                <div key={u.id} className="lf-row">
                  <b>{u.username}</b>
                  <span>{u.enabled ? "可登录" : "已停用"}</span>
                  <button className="btn" onClick={() => save(url, { enabled: !u.enabled })}>
                    {u.enabled ? "停用" : "启用"}
                  </button>
                  <button className="btn" onClick={() => save(url, { can_create: !u.can_create })}>
                    {u.can_create ? "取消建项目权限" : "允许建项目"}
                  </button>
                  <details>
                    <summary>重置密码</summary>
                    <p>重置会删除此账号的个人及临时 API 凭据，后续调用将停止。不会在服务商处注销密钥。</p>
                    <form className="lf-row" onSubmit={submit(url)}>
                      <Password />
                      <button className="btn">重置并注销旧会话</button>
                    </form>
                  </details>
                </div>
              );
            })}
        </div>
      )}
      {!!managed?.length && (
        <div className="card">
          <h3>项目成员</h3>
          <div className="lf-row">
            <select
              aria-label="管理项目"
              className="input"
              value={project}
              onChange={(e) => {
                select(e.target.value);
                saved("");
                fail("");
              }}
            >
              <option value="">选择项目</option>
              {managed.map((p) => (
                <option key={p.id} value={p.id}>
                  #{p.id} {p.name}
                </option>
              ))}
            </select>
          </div>
          {memberUrl && (
            <>
              <form key={project} className="lf-row" onSubmit={submit(memberUrl)}>
                <input
                  className="input"
                  name="username"
                  aria-label="成员用户名"
                  placeholder="已有账号的用户名"
                  required
                />
                <select name="role" className="input" aria-label="项目角色">
                  {Object.entries(roles)
                    .filter(([k]) => user.admin || k !== "manager")
                    .map(([k, v]) => (
                      <option value={k} key={k}>
                        {v}
                      </option>
                    ))}
                </select>
                <button className="btn primary">添加或变更角色</button>
              </form>
              {members.data?.map((m) => (
                <div key={m.username} className="lf-row">
                  <b>{m.username}</b>
                  {roles[m.role]}
                  {!m.enabled && "（已停用）"}
                  {(user.admin || m.role !== "manager") && (
                    <button
                      className="btn"
                      onClick={() => save(memberUrl, { username: m.username, role: "remove" })}
                    >
                      移除成员
                    </button>
                  )}
                </div>
              ))}
            </>
          )}
        </div>
      )}
      {user.admin && (
        <details className="card">
          <summary>权限变更记录 · 最近 50 条</summary>
          {changes.data?.map((c, i) => (
            <p key={i}>
              {c.at.replace("T", " ").slice(0, 19)} · {c.actor} → {c.target}{" "}
              {c.project_id && "项目 #" + c.project_id} · {labels[c.change] || c.change}
            </p>
          ))}
        </details>
      )}
    </fieldset>
  );
}
function Password() {
  return (
    <input
      name="password"
      type="password"
      className="input"
      aria-label="新密码"
      placeholder="新密码，至少 12 位"
      minLength={12}
      maxLength={256}
      autoComplete="new-password"
      required
    />
  );
}
