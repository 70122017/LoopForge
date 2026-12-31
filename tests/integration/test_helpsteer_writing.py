"""Reproducible human-label binding without downloading or invoking a model."""

import gzip
import json
from hashlib import sha256
from pathlib import Path

import pytest

from packages.evaluation.comparison import fingerprint
from scripts import prepare_helpsteer_writing as source

SAMPLE = Path(__file__).resolve().parents[2] / "examples/open-writing"


def _rows(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_published_sample_and_individual_ratings_bind_exactly():
    cases = _rows(SAMPLE / "helpsteer2.jsonl")
    assert len(cases) == len(source.PAIRS) == 6
    assert {r["id"] for r in cases} == source.PAIRS.keys()
    assert all(set(r) == {"id", "input", "responses"} for r in cases)
    answers = {
        (r["id"], candidate): fingerprint([r["input"], r["responses"][candidate]])
        for r in cases
        for candidate in ("a", "b")
    }
    counts = []
    for name in ("human", "individual"):
        rows = _rows(SAMPLE / f"{name}.jsonl")
        assert len(rows) == len({r["row"] for r in rows}) == 12
        assert {(r["id"], r["candidate"]): r["input_output_sha"] for r in rows} == answers
        for r in rows:
            if name == "human":
                assert r["row"] == source.PAIRS[r["id"]] + int(r["candidate"] == "b")
            else:
                assert len(r["helpfulness"]) == len(r["coherence"])
                counts.append(len(r["helpfulness"]))
            for rubric in ("helpfulness", "coherence"):
                scores = r[rubric] if name == "individual" else [r[rubric]]
                assert all(type(v) is int and 0 <= v <= 4 for v in scores)
    assert sorted(counts) == [2, 2] + [3] * 10


@pytest.fixture
def archives(tmp_path, monkeypatch):
    monkeypatch.setattr(source, "PAIRS", {"short": 1})

    def write(name, rows):
        path = tmp_path / f"{name}.jsonl.gz"
        data = "".join(json.dumps(r) + "\n" for r in rows).encode()
        path.write_bytes(gzip.compress(data))
        monkeypatch.setattr(source, name.upper() + "_SHA", sha256(path.read_bytes()).hexdigest())
        return path

    a = {"prompt": "Write a note.\n", "response": "Thank you! 🌻", "helpfulness": 4, "coherence": 3}
    b = {**a, "response": "No.", "helpfulness": 0}
    votes = [
        {**b, "helpfulness": [0, 1], "coherence": [3, 3]},
        {**a, "prompt": a["prompt"].strip(), "helpfulness": [1, 1], "coherence": [1, 1]},
        {**a, "helpfulness": [4, 2, 4], "coherence": [2, 3, 4]},
    ]
    return write, [a, b], votes


def test_rebuild_by_text_not_row_number_and_refuse_overwrite(archives, tmp_path):
    write, pair, votes = archives
    files = write("train", pair), write("individual", votes)
    out = tmp_path / "out"
    source.prepare(*files, out)
    assert _rows(out / "helpsteer2.jsonl") == [
        {"id": "short", "input": pair[0]["prompt"], "responses": {"a": "Thank you! 🌻", "b": "No."}}
    ]
    for file, indices, original in (("human", [1, 2], pair), ("individual", [3, 1], votes)):
        expected = []
        for candidate, index in zip(("a", "b"), indices, strict=True):
            row = original[index - 1]
            expected.append(
                {
                    "id": "short",
                    "row": index,
                    "candidate": candidate,
                    "input_output_sha": fingerprint([row["prompt"], row["response"]]),
                    "helpfulness": row["helpfulness"],
                    "coherence": row["coherence"],
                }
            )
        assert _rows(out / f"{file}.jsonl") == expected
    saved = {f.name: f.read_bytes() for f in out.iterdir()}
    with pytest.raises(FileExistsError):
        source.prepare(*files, out)
    assert saved == {f.name: f.read_bytes() for f in out.iterdir()}


@pytest.mark.parametrize("error", ["train", "individual", "duplicate", "missing", "bool", "score"])
def test_reject_corruption_before_creating_output(archives, tmp_path, error):
    write, pair, votes = archives
    if error == "duplicate":
        votes.append(votes[0])
    elif error == "missing":
        votes.pop()
    elif error == "bool":
        pair[1]["helpfulness"] = True
    elif error == "score":
        votes[0]["coherence"][0] = 5
    train, individual = write("train", pair), write("individual", votes)
    if error in ("train", "individual"):
        (tmp_path / f"{error}.jsonl.gz").write_bytes(b"bad checksum")
    with pytest.raises(ValueError):
        source.prepare(train, individual, tmp_path / "out")
    assert not (tmp_path / "out").exists()
