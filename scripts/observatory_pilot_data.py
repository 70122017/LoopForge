"""P2 data boundary. Only project the original 28 training/selection rows into a lane."""

from collections import Counter
from dataclasses import replace
from hashlib import sha256
from itertools import islice
from pathlib import Path
from tempfile import TemporaryDirectory

from packages.evaluation.comparison import fingerprint
from packages.evaluation.evidence import Binding
from packages.evaluation.skill_bundle import Bundle, encode, parse
from scripts.observatory_study import PACK as STUDY_PACK
from scripts.observatory_study import ROOT, gw, read

PACK = ROOT / "examples/observatory-development"
HOLDOUT = ROOT / "examples/observatory-pilot/holdout.json"
OLD = ROOT / "examples/iteration-observatory"
HISTORY = (
    OLD / "dataset.jsonl",
    OLD / "agent/dataset.jsonl",
    STUDY_PACK / "dataset.jsonl",
    STUDY_PACK / "agent.jsonl",
)


def inputs_sha():
    return {p.relative_to(ROOT).as_posix(): sha256(p.read_bytes()).hexdigest() for p in HISTORY}


def bundle_for(rows):
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        for name in ("SKILL.md", "config.yaml"):
            (root / name).write_bytes((PACK / name).read_bytes())
        (root / "dataset.jsonl").write_text("".join(encode(row) + "\n" for row in rows))
        return Bundle(root)


def training():
    with (PACK / "dataset.jsonl").open() as stream:
        bundle = bundle_for(parse(line) for line in islice(stream, 28))
    groups = read(PACK / "families.json")
    plan = bundle.plan("imported")
    ids = [f"{prefix}{n:02}" for prefix, size in (("d", 16), ("v", 12)) for n in range(1, size + 1)]
    if (
        list(bundle.items) != ids
        or bundle.config.model != gw.MODEL
        or bundle.config.repeats != 1
        or bundle.config.grader != "json"
        or bundle.skill != (OLD / "SKILL.md").read_text()
        or len({i.input["观测参数"] for i in bundle.items.values()}) != 28
        or any(
            fingerprint(expected(i.input["观测参数"])) != fingerprint(i.expected)
            for i in bundle.items.values()
        )
    ):
        raise ValueError("unexpected training data")
    bindings = []
    for n, case in enumerate(plan.cases, 1):
        group = groups[case.family]
        if group != ("train" if n <= 16 else "validation"):
            raise ValueError("wrong training split")
        bindings.append(
            Binding(replace(case, partition="development" if group == "train" else group), n)
        )
    return bundle, tuple(bindings)


def expected(params):
    rain, wind, visibility, urgent, minutes, prep, requested = map(int, params.split("/"))
    closed = rain or wind >= 12
    frames = max(0, min(requested, (minutes - prep - 5) // 10))
    if closed or (visibility < 5 and not urgent):
        frames = 0
    return {
        "处置": "封闭" if closed else "执行" if frames else "暂缓",
        "曝光帧": frames,
        "开顶": bool(frames),
        "拍摄分钟": frames * 10,
    }


def fixture():
    # Separate inputs and source names for local execution, never the P2 holdout.
    return {
        f"模拟源{n}": [
            f"0/{w}/{4 if n < 2 else 7}/{n % 2}/{77 + n}/7/{8 if n < 3 else 3}"
            for w in (7, 10, 11, 12)
        ]
        for n in range(4)
    }


def seal(offline):
    return fingerprint(fixture()) if offline else sha256(HOLDOUT.read_bytes()).hexdigest()


def check_groups(groups):
    # Local de-duplication reads only the family and input, never emits an old question.
    old = set()
    for path in HISTORY:
        with path.open() as stream:
            for line in stream:
                row = parse(line)
                if row["family"] in groups:
                    raise ValueError("reused family")
                old.add(row["input"]["观测参数"])
    params = Counter(v for values in groups.values() for v in values)
    if (
        len(groups) != 4
        or any(len(v) != 4 for v in groups.values())
        or len(params) != 16
        or old.intersection(params)
    ):
        raise ValueError("duplicate or incomplete pilot panel")


def open_panel(bundle, offline, digest):
    if offline:
        groups = fixture()
        actual = fingerprint(groups)
    else:
        data = HOLDOUT.read_bytes()
        actual = sha256(data).hexdigest()
        groups = parse(data.decode())
    if digest != actual:
        raise ValueError("changed holdout")
    check_groups(groups)
    rows = [v.model_dump() for v in bundle.items.values()]
    for i, (family, values) in enumerate(groups.items()):
        for j, value in enumerate(values):
            rows.append(
                {
                    "id": f"p{i * 4 + j + 1:02}",
                    "family": family,
                    "prompt": f"为{family}生成本次观测执行单。",
                    "input": {"观测参数": value},
                    "expected": expected(value),
                    "should_trigger": True,
                }
            )
    return bundle_for(rows), list(groups)
