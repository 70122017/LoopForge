"""Exercise the study split and pilot seal without opening unpublished questions."""

from pathlib import Path
from shutil import copyfile

import pytest

from packages.evaluation.skill_bundle import encode, lines
from scripts import observatory_execution as sandbox
from scripts import observatory_pilot_data as data
from scripts import observatory_study as study


def _sample(prefix, n):
    family = f"演练{prefix}{(n - 1) // 4}"
    window = (100 if prefix == "t" else 150) + n
    wind, frames = 9 + n % 4, 5 + n % 9
    params = f"{int(n % 7 == 0)}/{wind}/{3 + n % 5}/{n % 2}/{window}/9/{frames}"
    row = {
        "id": f"{prefix}{n:02}",
        "family": family,
        "prompt": f"为{family}生成本次观测执行单。",
        "input": {"观测参数": params},
        "expected": data.expected(params),
        "should_trigger": True,
    }
    if prefix == "x" and n in (7, 8):
        row["should_trigger"] = False
        if n == 7:
            row.update(prompt="只抄录风速和申请帧数。", expected={"风速": wind, "申请帧数": frames})
        else:
            row.update(
                prompt="只抄录窗口分钟和校准分钟。", expected={"窗口分钟": window, "校准分钟": 9}
            )
    return row


@pytest.fixture(scope="module", autouse=True)
def observatory_samples(tmp_path_factory):
    root = tmp_path_factory.mktemp("observatory")
    pack = root / "study"
    pack.mkdir()
    private = (study.PACK, data.HOLDOUT.parent)
    original_open = Path.open

    def public_only(path, *args, **kwargs):
        if any(path.absolute().is_relative_to(parent) for parent in private):
            pytest.fail("test tried to read a private observatory pack")
        return original_open(path, *args, **kwargs)

    with pytest.MonkeyPatch.context() as guard:
        guard.setattr(Path, "open", public_only)
        for name in ("SKILL.md", "config.yaml"):
            copyfile(data.PACK / name, pack / name)
        rows = list(lines(data.PACK / "dataset.jsonl"))
        families = study.read(data.PACK / "families.json")
        assert len(rows) == 28 and set(families.values()) == {"train", "validation"}
        synthetic = [_sample("t", n) for n in range(1, 33)]
        families.update({r["family"]: "locked_test" for r in synthetic})
        (pack / "families.json").write_text(encode(families))
        (pack / "dataset.jsonl").write_text("".join(encode(r) + "\n" for r in rows + synthetic))
        (pack / "agent.jsonl").write_text(
            "".join(encode(_sample("x", n)) + "\n" for n in range(1, 9))
        )
        guard.setattr(study, "PACK", pack)
        guard.setattr(study, "STUDY", root / "resume")
        guard.setattr(sandbox, "PACK", pack)
        guard.setattr(sandbox, "STUDY", study.STUDY)

        # Both history paths and their relative manifest names must resolve inside the fixture.
        history = (
            copyfile(data.OLD / "dataset.jsonl", root / "old.jsonl"),
            copyfile(data.OLD / "agent/dataset.jsonl", root / "old-agent.jsonl"),
            pack / "dataset.jsonl",
            pack / "agent.jsonl",
        )
        guard.setattr(data, "ROOT", root)
        guard.setattr(data, "HISTORY", history)
        guard.setattr(data, "HOLDOUT", root / "pilot.json")
        # Distinct from data.fixture() so that an accidental panel substitution is observable.
        pilot = {
            f"演练源{i}": [
                f"{int(i == 3)}/{w}/{4 + i}/{i % 2}/{210 + i}/8/6" for w in (8, 10, 11, 12)
            ]
            for i in range(4)
        }
        data.HOLDOUT.write_text(encode(pilot))
        yield
