"""Independent post-freeze checks. No API calls, model judge or candidate reselection."""

import csv
import gzip
import json
from collections import Counter, defaultdict

from packages.benchmark import skillopt_matched as study
from packages.benchmark.materials import digest
from packages.benchmark.skillopt_refund import require
from packages.benchmark.skillopt_retrospective import grade, validation
from packages.benchmark.skillopt_source_review import evaluate


def table(path, rows):
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        csv.writer(stream, delimiter="\t", lineterminator="\n").writerows(rows)


def gate_pairs(task, arm, run):
    if arm == "official":
        scores = validation(task, run)
        attempts = [
            (s.get("candidate_id"), s.get("upstream_action")) for s in run["trace"]["attempts"]
        ]
    else:
        groups = defaultdict(dict)
        for r in run["receipts"]:
            k = r["case"]
            if str(k).startswith("V"):
                g = groups[r["system_sha"]]
                require(k not in g, "repeated direct validation")
                g[k] = grade(r["content"], task["cases"][k]["expected_answer"])
        scores = {
            i: groups[digest(t)]
            for i, t in [(None, task["seed"]), *((int(k), v) for k, v in run["versions"].items())]
        }
        attempts = [(s["round"], s["decision"]) for s in run["steps"]]
    parent = None
    for i, (candidate, action) in enumerate(attempts, 1):
        if candidate is None:
            require(action is None, "decision without draft")
            continue
        pair = [[(int(ok), int(ok)) for ok, _ in scores[x].values()] for x in (parent, candidate)]
        require(all(len(p) == 12 for p in pair), "validation coverage")
        yield i, pair, action
        if action.startswith("accept"):
            parent = candidate
    require(parent == run["retained"], "parent mismatch")


def slices(task, group, versions):
    test = group["test"]["rows"]
    rows = []
    original = test[digest(versions["original"])]
    for label, text in versions.items():
        scores = test[digest(text)]
        grouped = defaultdict(list)
        for k in scores:
            expected = json.loads(task["cases"][k]["expected_answer"])
            grouped[expected["处理"]].append(k)
        for branch, keys in sorted(grouped.items()):
            delta = study.audit.compare(
                {k: original[k] for k in keys}, {k: scores[k] for k in keys}
            )
            fields = Counter()
            routes = Counter()
            for k in keys:
                fields.update(s[1:] for s in scores[k]["checks"] if s.startswith("/"))
                try:
                    value = json.loads(scores[k]["actual"])
                except ValueError:
                    value = None
                routes[str(value.get("处理")) if isinstance(value, dict) else "invalid"] += 1
            rows.append(
                [
                    label,
                    branch,
                    len(keys),
                    delta["before"],
                    delta["correct"],
                    len(delta["fixed"]),
                    len(delta["regressed"]),
                    delta["fields"],
                    json.dumps(fields, ensure_ascii=False, sort_keys=True),
                    json.dumps(routes, ensure_ascii=False, sort_keys=True),
                ]
            )
    return rows


def check_inputs(task, arm, run, frozen):
    """Verify each provided answer, its parent and wrong fields, not just the question set."""
    texts = {
        digest(x): x for x in (task["seed"], *run.get("versions", {}).values(), *frozen.values())
    }
    questions = task["cases"]
    pool = list(study.base.training(task, "B")["cases"])
    seen = defaultdict(list)
    answers = {}
    for row in run["receipts"]:
        step = row["step"]
        if row["role"] == "target":
            k = row["case"]
            require(k.startswith("T") == (arm == "test"), "split")
            body = study.site.post(texts[row["system_sha"]], questions[k]["question"])
            if arm == "official" or row["shared"]:
                body["temperature"] = 0.0
            require(digest(body) == row["request_sha256"], "target fingerprint")
            answers[k] = row
            continue
        body = row["editor_input"]
        require(digest(body) == row["request_sha256"], "editor fingerprint")
        content = "\n".join(m["content"] for m in body["messages"])
        allowed = {pool[i] for i in study.base.batches()[step - 1]}
        require(
            not any(c["question"] in content for k, c in questions.items() if k not in allowed),
            "unexpected question",
        )
        direct = arm == "direct"
        parent = (
            run["steps"][step - 1]["parent"]
            if direct
            else run["trace"]["attempts"][step - 1]["parent_candidate_id"]
        )
        parent_sha = digest(run["versions"].get(str(parent), task["seed"]))
        if direct:
            entries = json.loads(content.rsplit("## 本轮开发结果\n", 1)[1])
        else:
            entries = []
            for section in content.split("### Trajectory ")[1:]:
                pos = int(section.split("(id=", 1)[1].split(")", 1)[0])
                k = pool[pos]
                question = questions[k]["question"]
                require(
                    "Task: " + question + "\n" in section
                    and "[user] " + question + "\n" in section,
                    "trajectory mapping",
                )
                entries.append(
                    {
                        "id": k,
                        "question": question,
                        "reference": section.split("#### Hidden Reference\n")[1].splitlines()[0],
                        "actual": section.split("[assistant] ")[1].splitlines()[0],
                        "wrong_fields": json.loads(
                            section.split("Failure reason: json_wrong")[1].splitlines()[0]
                        )
                        if "Failure reason:" in section
                        else [],
                    }
                )
        for item in entries:
            k = item["id"]
            ref = questions[k]["expected_answer"]
            actual = answers[k]["content"]
            require(
                k in allowed
                and item["question"] == questions[k]["question"]
                and item["reference"] == ref
                and item["actual"] == actual
                and answers[k]["system_sha"] == parent_sha,
                "wrong trajectory",
            )
            truth = json.loads(ref)
            obj = json.loads(actual)
            wrong = sorted(
                f for f, v in truth.items() if type(obj.get(f)) is not type(v) or obj.get(f) != v
            )
            require(
                set(obj) == set(truth) and sorted(item["wrong_fields"]) == wrong,
                "wrong feedback fields",
            )
            seen[step].append(k)
    if arm != "test":
        for step, batch in enumerate(study.base.batches(), 1):
            require(Counter(seen[step]) == Counter(pool[i] for i in batch), "incomplete feedback")
    return sum(map(len, seen.values()))


def boundary_review(raw, folder):
    """Post hoc, fixed texts only. Never feed these diagnostics into training or selection."""
    grid = [
        [
            "业务",
            "题号",
            "题族",
            "应处理",
            "不同正文数",
            "全对稿数",
            "原稿错误字段",
            "直接末稿错误字段",
            "官方末稿错误字段",
        ]
    ]
    transfer = [
        [
            "业务",
            "路径",
            "应处理",
            "验证题数",
            "验证原稿正确",
            "验证末稿正确",
            "验收题数",
            "验收原稿正确",
            "验收末稿正确",
            "按验收占比折算的验证净增",
            "实际验收净增",
        ]
    ]
    for n, group in raw["results"].items():
        task = raw["plan"]["tasks"][n]
        frozen = raw["frozen"][n]
        seed = digest(task["seed"])
        finals = {a: digest(frozen[a + "-final"]) for a in study.ARMS}
        scores = defaultdict(dict)
        refs = {
            k: json.loads(c["expected_answer"]) for k, c in task["cases"].items() if k[0] in "VT"
        }
        for arm, run in group.items():
            check_inputs(task, arm, run, frozen)
            for r in run["receipts"]:
                k = r["case"]
                if k not in refs or r["shared"]:
                    continue
                h = r["system_sha"]
                require(k not in scores[h], "unexpected repeat")
                obj = json.loads(r["content"])
                require(obj.keys() == refs[k].keys(), "unexpected keys")
                scores[h][k] = sorted(
                    f for f, v in refs[k].items() if type(obj[f]) is not type(v) or obj[f] != v
                )
        for k, v in refs.items():
            observed = [s[k] for s in scores.values() if k in s]
            require(
                len(observed) == (len(scores) if k[0] == "V" else 3), "incomplete version coverage"
            )
            grid.append(
                [
                    n,
                    k,
                    task["cases"][k]["family_id"],
                    v["处理"],
                    len(observed),
                    observed.count([]),
                    *[
                        ",".join(scores[h][k]) or "全对"
                        for h in (seed, finals["direct"], finals["official"])
                    ],
                ]
            )
        for a, h in finals.items():
            for label in sorted({v["处理"] for v in refs.values()}):
                numbers = []
                for part in "VT":
                    keys = [k for k, v in refs.items() if k.startswith(part) and v["处理"] == label]
                    require(keys, "missing branch")
                    numbers.extend(
                        [len(keys), *[sum(not scores[x][k] for k in keys) for x in (seed, h)]]
                    )
                nv, v0, v1, nt, t0, t1 = numbers
                transfer.append([n, a, label, *numbers, (v1 - v0) * nt / nv, t1 - t0])
    table(folder / "boundary.tsv", grid)
    table(folder / "transfer.tsv", transfer)


def review(folder=study.ARCHIVE):
    with gzip.open(study.ARCHIVE / "receipts.json.gz", "rt", encoding="utf-8") as stream:
        raw = json.load(stream)
    report = study.audit.verify_table(study.ARCHIVE)
    require(study.Experiment().assess(raw) == report, "summary mismatch")
    comparisons = []
    gates = [["业务", "路径", "轮次", "父稿验证正确", "候选验证正确", "选稿决定"]]
    branches = [
        [
            "业务",
            "版本",
            "应处理",
            "题数",
            "原稿正确",
            "版本正确",
            "修复",
            "误伤",
            "损失字段",
            "字段正确次数",
            "实际处理次数",
        ]
    ]
    drafts = [["业务", "路径", "轮次", "候选编号", "正文改变", "是否入选", "正文"]]
    for n, t in raw["plan"]["tasks"].items():
        refs = study.ARCHIVE.with_name("skillopt-diagnostic-01") / "references" / n
        reference_texts = [(refs / f"{a}.md").read_text().strip() for a in "BC"]
        group = raw["results"][n]
        versions = raw["frozen"][n]
        branches.extend([n, *r] for r in slices(t, group, versions))
        for arm in study.ARMS:
            run = group[arm]
            for i, pair, action in gate_pairs(t, arm, run):
                comparisons.append(pair)
                gates.append([n, arm, i, *[sum(x for x, _ in part) for part in pair], action])
            for step in report["businesses"][n]["arms"][arm]["training"]:
                cid = step.get("candidate", step["round"])
                v = run["versions"].get(str(cid))
                parent = run["versions"].get(str(step["parent"]), t["seed"])
                drafts.append(
                    [
                        n,
                        arm,
                        step["round"],
                        cid,
                        v is not None and v != parent,
                        cid is not None and cid == step["retained"],
                        v,
                    ]
                )
            for row in run["receipts"]:
                if row["role"] == "optimizer":
                    content = "\n".join(msg["content"] for msg in row["editor_input"]["messages"])
                    require(
                        not any(
                            c["question"] in content
                            for k, c in t["cases"].items()
                            if k.startswith(("T", "V"))
                        ),
                        "blind leak",
                    )
                    require(
                        not any(ref in content for ref in reference_texts), "reference exposure"
                    )
    for gate, rerun in zip(gates[1:], evaluate(comparisons, True), strict=True):
        require(gate[-1] == rerun["hard"], "pinned gate changed")
    boundary_review(raw, folder)
    table(folder / "gates.tsv", gates)
    table(folder / "branches.tsv", branches)
    table(folder / "drafts.tsv", drafts)
    return len(comparisons)


if __name__ == "__main__":
    print("Verified decisions", review())
