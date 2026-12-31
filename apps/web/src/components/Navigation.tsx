import { useEffect, useRef } from "react";
import { useIdentity, writable } from "../Access";
import type { View } from "../App";

type Props = {
  view: View;
  navigate: (view: View) => void;
  dark: boolean;
  toggle: () => void;
};

export default function Navigation({ view, navigate, dark, toggle }: Props) {
  const { user, logout } = useIdentity();
  const menu = useRef<HTMLDetailsElement>(null);
  useEffect(() => {
    function outside(event: Event) {
      if (menu.current && !menu.current.contains(event.target as Node)) menu.current.open = false;
    }
    document.addEventListener("pointerdown", outside);
    document.addEventListener("focusin", outside);
    return () => {
      document.removeEventListener("pointerdown", outside);
      document.removeEventListener("focusin", outside);
    };
  }, []);
  return (
    <header className="workspace-bar">
      <div className="workspace-nav">
        <a href="#dashboard" className="wordmark" aria-label="LoopForge 工作台">
          <img alt="" src="/assets/loopforge.svg" width="32" height="32" />
          LoopForge
        </a>
        <nav aria-label="主导航">
          {(
            [
              ["dashboard", "工作台"],
              ["tasks", "评测任务"],
              ...(writable(user)
                ? ([
                    ["datasets", "数据集"],
                    ["models", "模型管理"],
                  ] as const)
                : []),
            ] as const
          ).map(([target, name]) => (
            <button
              key={target}
              aria-current={view === target ? "page" : undefined}
              onClick={() => navigate(target)}
            >
              {name}
            </button>
          ))}
          <details
            ref={menu}
            onKeyDown={(e) => {
              if (e.key === "Escape") {
                menu.current!.open = false;
                menu.current!.querySelector("summary")?.focus();
              }
            }}
          >
            <summary>
              更多{" "}
              <svg width="13" height="13" viewBox="0 0 16 16" aria-hidden>
                <path d="m3 6 5 5 5-5" fill="none" stroke="currentColor" strokeWidth="1.6" />
              </svg>
            </summary>
            <div
              onClick={() => {
                menu.current!.open = false;
              }}
            >
              <button onClick={() => navigate("monitor")}>运行监控</button>
              <button onClick={() => navigate("report")}>评测报告</button>
              <button onClick={() => navigate("candidates")}>分组对比</button>
              <a href="#monitor/regressions">定时回归</a>
              <a href="#examples">使用示例</a>
              <a href="#report/archive">历史实验与导入</a>
              {user.admin && <a href="#create">Prompt 评测与优化</a>}
              {!user.local && (
                <>
                  <button onClick={() => navigate("team")}>账号与权限</button>
                  <button onClick={logout}>退出登录</button>
                </>
              )}
            </div>
          </details>
        </nav>
        <div className="workspace-tools">
          <button
            className="theme-button"
            aria-label="切换主题"
            title={dark ? "浅色模式" : "深色模式"}
            onClick={toggle}
          >
            <svg
              viewBox="0 0 24 24"
              width="19"
              height="19"
              fill="none"
              stroke="currentColor"
              strokeWidth="1.7"
              strokeLinecap="round"
              strokeLinejoin="round"
              aria-hidden
            >
              {dark ? (
                <>
                  <circle cx="12" cy="12" r="4" />
                  <path d="M12 2v2m0 16v2M2 12h2m16 0h2M5 5l1.5 1.5m11 11L19 19M19 5l-1.5 1.5m-11 11L5 19" />
                </>
              ) : (
                <path d="M20.8 14.1A9 9 0 0 1 9.9 3.2a9 9 0 1 0 10.9 10.9Z" />
              )}
            </svg>
          </button>
          {writable(user) && view !== "dashboard" && view !== "create" && (
            <a className="btn" href="#dashboard">
              ＋ 新建评测
            </a>
          )}
        </div>
      </div>
    </header>
  );
}
