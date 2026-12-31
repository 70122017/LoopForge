import { useRef, useState, type FormEvent } from "react";
import { query, request, useQuery } from "../hooks/evaluation";

export type Provider = {
  id: string;
  label: string;
  model: string;
  endpoint: string;
  input_cny: number | null;
  output_cny: number | null;
  max_tokens: number;
  token_param: "max_tokens" | "max_completion_tokens";
  ready: boolean;
  scope?: "temporary" | "personal";
};
export type Authorization = Omit<Provider, "ready" | "scope"> & {
  scope: "site" | "temporary" | "personal";
};

export const autoUrl = "/api/evaluations/automatic/";
const url = autoUrl + "personal";
export function scopeName(m: Provider) {
  return m.scope === "temporary" ? "单次使用" : m.scope === "personal" ? "个人保存" : "团队共享";
}

// The catalog is already scoped to the current account. The server checks
// this match again when sealing the preview, starting and dispatching.
export function compatibleModels(source: Authorization, providers: Provider[]) {
  return providers.filter((m) =>
    source.scope !== "site" && (m.scope === "personal" || m.scope === "temporary") && m.ready &&
    m.endpoint === source.endpoint && m.model === source.model &&
    m.max_tokens === source.max_tokens && m.token_param === source.token_param,
  );
}

export async function addPersonal(data: FormData, iteration?: { source: Authorization; runId: string }) {
  if (!window.isSecureContext) throw Error("请在 HTTPS 或本机打开站点后添加密钥。");
  const fixed = iteration?.source;
  const value = (name: string) => String(data.get(name) || "").trim();
  const models = fixed ? [fixed.model] : value("models").split(/[\s,，]+/).filter(Boolean);
  if (!models.length || new Set(models).size !== models.length) throw Error("请填写模型名，去掉重复项。");
  if (Boolean(value("input")) !== Boolean(value("output")))
    throw Error("输入和输出单价请同时填写，或同时留空。");
  return request<Provider[]>(url + (iteration ? query({ source_run_id: iteration.runId }) : ""), {
    label: fixed?.label ?? (value("label") || new URL(value("base")).host),
    base_url: fixed?.endpoint ?? value("base"),
    api_key: value("secret"),
    models,
    save: !fixed && data.has("save"),
    input_cny: value("input") ? Number(value("input")) : null,
    output_cny: value("output") ? Number(value("output")) : null,
    max_tokens: fixed?.max_tokens ?? Number(value("tokens")),
    token_param: fixed?.token_param ?? value("param"),
  });
}

function Prices({ source }: { source?: Authorization }) {
  return (
    <>
      <label>
        输入单价
        <input type="number" name="input" className="input" defaultValue={source?.input_cny ?? ""} step="any" min="0.000001" />
      </label>
      <label>
        输出单价
        <input type="number" name="output" className="input" defaultValue={source?.output_cny ?? ""} step="any" min="0.000001" />
      </label>
    </>
  );
}

export function IterationAuthorization({ source, choices, selected, choose, authorize }: {
  source: Authorization;
  choices: Provider[];
  selected: string;
  choose: (id: string) => void;
  authorize: (data: FormData) => void;
}) {
  const adding = selected === "new";
  const secret = useRef<HTMLInputElement>(null);
  return (
    <section className="iteration-authorization">
      <h4>本次迭代授权</h4>
      <p>
        {source.scope === "temporary" && "原评测的临时密钥已释放。"}
        选择同配置的个人模型或新建临时授权，无需重跑评测。训练会重新作答。
      </p>
      <p className="muted">{source.model} · {source.endpoint} · {source.token_param} = {source.max_tokens}</p>
      <div className="ev-actions">
        <label>
          同配置的个人模型
          <select className="input" name="authorization_id" value={adding ? "" : selected}
            disabled={adding || !choices.length} onChange={(event) => choose(event.target.value)}>
            <option value="">{choices.length ? "请选择授权" : "暂无同配置授权"}</option>
            {choices.map((m) => (
              <option key={m.id} value={m.id}>
                {m.label} · {scopeName(m)} · {m.id.slice(-6)}
              </option>
            ))}
          </select>
        </label>
        <button type="button" className="btn" onClick={() => choose(adding ? "" : "new")}>
          {adding ? "取消新建" : "新建临时授权"}
        </button>
      </div>
      {adding && (
        <form className="api-add" autoComplete="off" onSubmit={(event) => {
          event.preventDefault();
          const data = new FormData(event.currentTarget);
          if (secret.current) secret.current.value = "";
          authorize(data);
        }}>
          <label>
            API Key
            <input ref={secret} className="input" name="secret" type="password" autoComplete="new-password" maxLength={4096} required />
          </label>
          <p>仅本次迭代可用。密钥加密暂存，未启动 1 小时后失效。启动后最迟 24 小时失效，运行结束即清理。</p>
          <small>请核对原评测单价（元 / 百万 Token）。也可两项都留空，费用将显示未知。</small>
          <div className="grid two"><Prices source={source} /></div>
          <button type="submit" className="btn primary">仅授权本次迭代</button>
        </form>
      )}
    </section>
  );
}

export function PersonalModels({
  manage = false,
  models,
  apis,
  changed,
  reload,
}: {
  manage?: boolean;
  models: Provider[];
  apis: string[];
  changed: (ids: string[]) => void;
  reload: () => void;
}) {
  const [open, show] = useState(false);
  const [busy, wait] = useState(false);
  const [error, fail] = useState("");
  const [message, notify] = useState("");
  const [removing, remove] = useState("");
  const [checking, probe] = useState("");
  const [save, remember] = useState(false);
  async function perform(action: () => Promise<void>) {
    wait(true);
    fail("");
    notify("");
    try {
      await action();
    } catch (e) {
      fail((e as Error).message);
    } finally {
      wait(false);
    }
  }
  function add(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = event.currentTarget;
    const data = new FormData(form);
    void perform(async () => {
      const records = await addPersonal(data);
      form.reset();
      show(false);
      remember(false);
      changed([...apis, ...records.map((m) => m.id)]);
      reload();
      notify((manage ? "已添加 " : "已添加并勾选 ") + records.length + " 个模型。未发送任何模型请求。");
    });
  }
  function action(m: Provider, kind: "probe" | "remove") {
    void perform(async () => {
      const result = await request<{ listed?: boolean }>(url + "/" + m.id + "/" + kind, {});
      if (kind === "remove") {
        remove("");
        changed(apis.filter((id) => id !== m.id));
        reload();
        notify("已删除 " + m.label + " · " + m.model);
      } else {
        probe("");
        notify(
          m.label +
            " · " +
            m.model +
            (result.listed
              ? " 已出现在服务返回的模型列表中，未测试作答。"
              : " 的服务可连接，但未在列表中找到此模型。"),
        );
      }
    });
  }
  return (
    <>
      <div className="ev-line">
        <button
          className="btn"
          type="button"
          disabled={busy}
          onClick={() => {
            show(!open);
            remember(false);
            fail("");
            notify("");
            remove("");
            probe("");
          }}
        >
          {open ? "取消添加" : "＋ 添加我的 API"}
        </button>
        {!manage && <small>可多选，按模型分别出报告。</small>}
      </div>
      {open && (
        <form className="api-add" autoComplete="off" onSubmit={add}>
          <fieldset disabled={busy}>
            <p>
              仅支持公网 HTTPS 的 Chat Completions 接口。请核对域名，模型名和地址会显示在报告中，密钥只填在
              API Key 栏。
            </p>
            <div className="grid two">
              <label>
                Base URL
                <input
                  required
                  type="url"
                  name="base"
                  className="input"
                  autoComplete="off"
                  placeholder="https://api.example.com/v1"
                  maxLength={512}
                />
              </label>
              <label>
                API Key
                <input
                  required
                  type="password"
                  name="secret"
                  className="input"
                  placeholder="添加后不再显示"
                  autoComplete="new-password"
                  maxLength={4096}
                />
              </label>
              <label>
                模型名称
                <input
                  required
                  name="models"
                  className="input"
                  placeholder="多个名称用逗号分隔，如 model-a, model-b"
                />
              </label>
              <label>
                配置名称（可选）
                <input name="label" className="input" maxLength={50} placeholder="默认使用域名" />
              </label>
            </div>
            <details>
              <summary>单价与输出限制（可选）</summary>
              <p>
                单价单位为元 / 百万 Token。同次添加的模型共用这组设置，单价不同时请分别添加。留空只统计请求和
                Token，不限制金额。
              </p>
              <div className="grid two">
                <Prices />
                <label>
                  单次最大输出 Token
                  <input
                    required
                    type="number"
                    name="tokens"
                    className="input"
                    defaultValue={1024}
                    min={1}
                    max={65536}
                  />
                </label>
                <label>
                  输出上限参数
                  <select className="input" name="param">
                    <option>max_tokens</option>
                    <option>max_completion_tokens</option>
                  </select>
                </label>
              </div>
            </details>
            <label>
              <input
                type="checkbox"
                name="save"
                checked={save}
                onChange={(e) => remember(e.target.checked)}
              />
              加密保存到当前工作区，下次继续使用
            </label>
            <p>
              {save
                ? "可随时删除。更换地址或密钥时请重新添加。"
                : "密钥加密暂存，未提交 1 小时后失效。每个模型仅供一条任务使用，结束后清理，后续迭代可重新授权。"}
            </p>
            <button type="submit" className="btn primary">
              {manage ? "添加模型" : save ? "保存并选中" : "本次使用并选中"}
            </button>
          </fieldset>
        </form>
      )}
      <div className="auto-models">
        {models.map((m) => (
          <div key={m.id} className="api-item">
            <label className={apis.includes(m.id) ? "chosen" : ""}>
              <span>
                <input
                  type="checkbox"
                  hidden={manage}
                  value={m.id}
                  disabled={busy || manage}
                  checked={apis.includes(m.id)}
                  onChange={(e) =>
                    changed(e.target.checked ? [...apis, m.id] : apis.filter((id) => id !== m.id))
                  }
                />
                {m.label} · {m.model}
              </span>
              <small>
                {scopeName(m)} · {new URL(m.endpoint).host}
              </small>
              <small>
                {m.input_cny == null
                  ? "未填单价"
                  : "输入 ¥" + m.input_cny + " / 输出 ¥" + m.output_cny + "（每百万 Token）"}{" "}
                · {m.ready ? (m.scope ? "可选择" : "可执行") : "仅预览"}
              </small>
            </label>
            {m.scope && (
              <div className="api-tools">
                {removing === m.id ? (
                  <>
                    <p>删除会停止后续请求，已发送的请求无法撤回。</p>
                    <button type="button" disabled={busy} className="btn" onClick={() => action(m, "remove")}>
                      确认删除
                    </button>
                    <button type="button" className="btn" onClick={() => remove("")}>
                      取消
                    </button>
                  </>
                ) : checking === m.id ? (
                  <>
                    <p>
                      将携带密钥 GET {m.endpoint.replace(/\/chat\/completions$/, "/models")}，不发送题面或
                      Skill。
                    </p>
                    <button type="button" disabled={busy} className="btn" onClick={() => action(m, "probe")}>
                      确认检查
                    </button>
                    <button type="button" className="btn" onClick={() => probe("")}>
                      取消
                    </button>
                  </>
                ) : (
                  <>
                    <button
                      type="button"
                      className="btn"
                      disabled={busy}
                      onClick={() => {
                        probe(m.id);
                        remove("");
                        notify("");
                        fail("");
                      }}
                    >
                      测试连接
                    </button>
                    <button
                      type="button"
                      className="btn"
                      disabled={busy}
                      onClick={() => {
                        remove(m.id);
                        probe("");
                        notify("");
                        fail("");
                      }}
                    >
                      删除
                    </button>
                  </>
                )}
              </div>
            )}
          </div>
        ))}
      </div>
      {busy && <p role="status">处理中…</p>}
      {error && (
        <p role="alert" className="form-error">
          {error}
        </p>
      )}
      {message && <p role="status">{message}</p>}
    </>
  );
}

export function Models() {
  const list = useQuery<Provider[]>(autoUrl + "providers");
  return (
    <div className="ev card br-form">
      <p>
        管理 Prompt 和 Skill 评测可选的模型。添加后在创建任务时勾选，预览费用再确认。Agent
        使用站点单独配置的沙箱。
      </p>
      {list.error && (
        <button className="btn" onClick={list.retry}>
          加载失败，重试
        </button>
      )}
      <PersonalModels manage models={list.data || []} apis={[]} changed={() => {}} reload={list.retry} />
      {list.data?.length === 0 && <p>还没有可用模型。请准备接口地址、模型名称和 API Key。</p>}
    </div>
  );
}
