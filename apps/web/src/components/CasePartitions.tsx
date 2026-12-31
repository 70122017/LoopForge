const labels = { train: "开发", validation: "验证", locked_test: "独立验收" };
type Partition = keyof typeof labels;
const parts = Object.keys(labels) as Partition[];
export type PartitionMap = Record<string, Partition>;
export type Counts = Record<Partition, { cases: number; families: number | null }>;

type Group = { family: string; count: number; part?: Partition };
type Split = ReturnType<typeof partitionCases>;

export function readPartitions(value: unknown): PartitionMap {
  const invalid = () => Error("案例分区缺失或冲突，请核对原文件。");
  if (!value || typeof value !== "object" || Array.isArray(value)) throw invalid();
  const groups = new Set<string>();
  for (const [name, part] of Object.entries(value)) {
    const key = name.trim().toLowerCase();
    if (!key || name !== name.trim() || groups.has(key) || !parts.includes(part)) throw invalid();
    groups.add(key);
  }
  return value as PartitionMap;
}

export function partitionCases(source: string, assignments: PartitionMap | undefined, strict: boolean) {
  const groups = new Map<string, Group>();
  const byFamily = new Map(
    Object.entries(assignments ?? {}).map(([name, part]) => [name.toLowerCase(), part]),
  );
  const lines: Record<Partition, string[]> = { train: [], validation: [], locked_test: [] };
  const values = new Map<string, Set<string>>();
  const counts: Counts = {
    train: { cases: 0, families: 0 },
    validation: { cases: 0, families: 0 },
    locked_test: { cases: 0, families: 0 },
  };
  let issue = "";
  for (const line of source.split("\n")) {
    if (!line.trim()) continue;
    const { family, expected } = JSON.parse(line);
    const key = family.trim().toLowerCase();
    const part = assignments ? byFamily.get(key) : "train";
    const existing = groups.get(key);
    if (existing) existing.count++;
    else {
      groups.set(key, { family, count: 1, part });
      if (part) {
        const tally = counts[part];
        if (["manual", "unknown"].includes(key)) tally.families = null;
        else if (tally.families !== null) tally.families++;
      }
    }
    if (!part) {
      issue = "请为每个业务分组选定分区。";
      continue;
    }
    // Preserve the original JSONL rather than re-encoding numbers and line separators.
    lines[part].push(line);
    counts[part].cases++;
    if (part === "train" && strict) {
      for (const [field, value] of Object.entries(expected)) {
        if (!values.has(field)) values.set(field, new Set());
        values.get(field)!.add(JSON.stringify(value));
      }
    }
  }
  if (assignments && parts.some((key) => !lines[key].length))
    issue ||= "请按业务分组分区，开发、验证和独立验收都需要案例。";
  return {
    issue,
    groups: [...groups.values()],
    counts,
    fields: Object.fromEntries([...values].map(([key, options]) => [key, [...options].sort()])),
    payload: assignments
      ? {
          dataset: lines.train.join("\n"),
          reserved_cases: { validation: lines.validation.join("\n"), locked_test: lines.locked_test.join("\n") },
        }
      : { dataset: source },
  };
}

export function CasePartitions({
  split,
  assignments,
  set,
}: {
  split: Split;
  assignments?: PartitionMap;
  set: (v?: PartitionMap) => void;
}) {
  const { counts, groups } = split;
  function move(family: string, part: Partition) {
    const next = new Map<string, Partition>();
    for (const group of groups) if (group.part) next.set(group.family, group.part);
    next.set(family, part);
    set(Object.fromEntries(next));
  }
  return (
    <section className="case-editor">
      <div className="ev-line">
        <label>
          <input
            type="checkbox"
            aria-label="预留验证和独立验收题"
            checked={!!assignments}
            onChange={(e) => {
              if (e.target.checked) set({});
              else if (
                (!counts.validation.cases && !counts.locked_test.cases) ||
                window.confirm("取消预留将把整批案例用于初评，包含原先的验证和验收题。确认取消预留？")
              )
                set(undefined);
            }}
          />
          为自动迭代预留验证和独立验收题
        </label>
      </div>
      {assignments ? (
        <>
          <p className="muted">
            同一案例的改写属于同一组（题族），整组只放在一个分区。三部分合计 6 至 96 题。
            初评只答开发题，验证题仅用于选稿，独立验收题留到选稿冻结后。
          </p>
          <div className="grid two">
            {groups.map(({ family, count, part }) => (
              <label key={family}>
                {family === "manual" ? "未分组" : family} · {count} 题
                <select
                  className="input"
                  aria-label={"分区·" + family}
                  value={part ?? ""}
                  onChange={(e) => move(family, e.target.value as Partition)}
                >
                  <option value="" disabled>选择用途</option>
                  {parts.map((k) => <option key={k} value={k}>{labels[k]}</option>)}
                </select>
              </label>
            ))}
          </div>
          {split.issue && <p role="status">{split.issue}</p>}
        </>
      ) : (
        <p className="muted">整批案例用于初评。想先评后改，也可以在报告里补充全新的验证和独立验收题。</p>
      )}
      <div className="ev-line" aria-label="案例覆盖">
        {parts.filter((key) => assignments || key === "train").map((key) => (
          <strong key={key}>
            {labels[key]} {counts[key].cases} 题 · {counts[key].families === null ? "分组未知" : counts[key].families + " 组"}
          </strong>
        ))}
      </div>
    </section>
  );
}
