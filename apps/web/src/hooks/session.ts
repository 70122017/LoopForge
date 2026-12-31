// Reject a stale tab's write after another tab changes the account cookie.
export function sessionHeaders(): Record<string, string> {
  try {
    const scope = JSON.parse(sessionStorage.getItem("lf.scope") || "null")?.scope;
    return scope ? { "X-LoopForge-Session": scope } : {};
  } catch {
    return {};
  }
}
