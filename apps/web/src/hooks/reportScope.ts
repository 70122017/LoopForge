import { useEffect } from "react";
import { Evaluation } from "./evaluation";

export function params() {
  return new URLSearchParams(location.hash.split("?")[1]);
}

export function link(view: string, id: string) {
  const search = params().toString();
  return "#" + view + "/" + id + (search ? "?" + search : "");
}

// Replace only this view's keys. Preserve the opposite page's direction and detail filters.
export function useScope(view: string, id: string, values: Record<string, string | number>) {
  const serialized = JSON.stringify(values);
  useEffect(() => {
    if (location.hash.split(/[/?]/)[0] !== "#" + view) return;
    const p = params();
    for (const [key, value] of Object.entries(JSON.parse(serialized) as Record<string, string | number>)) {
      if (value === "") p.delete(key);
      else p.set(key, String(value));
    }
    const hash = "#" + view + "/" + id + (p.size ? "?" + p : "");
    if (hash !== location.hash) {
      history.replaceState(history.state, "", hash);
      window.dispatchEvent(new Event("report-scope"));
    }
  }, [view, id, serialized]);
}

export function choices(r: Evaluation) {
  const p = params();
  const policy = p.get("policy") || "";
  const business = p.get("business") || "";
  const skill = p.get("skill_arm") || "";
  const variants = policy ? r.skill_arms : r.variants;
  const before =
    p.get("before") || (variants.includes("C") ? "C" : variants.includes("V2") ? "V1" : variants[0]);
  const after = p.get("after") || variants[variants.length - 1];
  const flag = p.get("flag") || "";
  const valid =
    (!policy || (!skill && r.variants.includes(policy))) &&
    (!business || r.businesses.includes(business)) &&
    (!skill || r.skill_arms.includes(skill)) &&
    (variants.length === 1 || before !== after) &&
    variants.includes(before) &&
    variants.includes(after) &&
    ["", "fix", "harm", "field"].includes(flag);
  return { valid, before, after, policy, business, skill, flag };
}
