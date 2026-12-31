"""Use the pinned upstream evaluator with a bounded local client, never a provider."""

import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated, Literal

from pydantic import Field

from .comparison import fingerprint
from .skill_bundle import Strict, encode, parse

ENGINE = "openevals==0.2.6"
VENV = Path(__file__).resolve().parents[2] / "vendor-pkgs/openevals-0.2.6/venv/bin/python"
Rating = Annotated[int, Field(ge=0, le=4)]
SHA = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class Reply(Strict):
    subject_sha: SHA
    rubric: str
    request_sha: SHA
    finish_reason: Literal["stop"]
    score: Rating
    reasoning: str = Field(pattern=r"\S")


def _worker(jobs):
    python = VENV if VENV.is_file() else Path(sys.executable)
    with TemporaryDirectory() as home:
        proc = subprocess.run(
            [str(python), "-I", "-B", str(Path(__file__).with_name("openevals_worker.py"))],
            check=False,
            cwd=home,
            env={
                "HOME": home,
                "TMPDIR": home,
                "LANGSMITH_TRACING": "false",
                "LANGSMITH_TEST_TRACKING": "false",
                "LANGCHAIN_TRACING_V2": "false",
            },
            input=encode(jobs).encode(),
            capture_output=True,
            timeout=120,
        )
    if proc.returncode:
        if b"request mismatch" in proc.stderr:
            raise ValueError("OpenEvals request mismatch")
        raise RuntimeError(f"offline OpenEvals worker failed, check {ENGINE} and local environment")
    return parse(proc.stdout)


def judge(subjects, rubrics, replies=None):
    """Bind each response to the submitted text, criterion and actual upstream request."""
    recorded = {}
    if replies is not None:
        for item in replies:
            receipt = Reply.model_validate(item)
            key = (receipt.subject_sha, receipt.rubric)
            if key in recorded:
                raise ValueError("duplicate OpenEvals reply")
            recorded[key] = receipt
    keys = [(sha, name) for sha in subjects for name in rubrics]
    if replies is not None and recorded.keys() != set(keys):
        raise ValueError("missing or unmatched OpenEvals replies")
    jobs = []
    for sha, name in keys:
        receipt = recorded.get((sha, name))
        jobs.append(
            {
                "input": subjects[sha]["input"],
                "answer": subjects[sha]["answer"],
                "rubric": name,
                "description": rubrics[name],
                "request_sha": receipt.request_sha if receipt else None,
                "response": (
                    {"score": receipt.score, "reasoning": receipt.reasoning}
                    if receipt
                    else {
                        "score": 3,
                        "reasoning": "Fixed offline protocol fixture. Thus, the score should be: 3.",
                    }
                ),
            }
        )
    results = _worker(jobs)
    requests, responses = [], []
    for (sha, name), job, observation in zip(keys, jobs, results, strict=True):
        req, result = observation["request"], observation["result"]
        receipt = Reply(
            subject_sha=sha,
            rubric=name,
            request_sha=fingerprint(req),
            finish_reason="stop",
            score=result["score"],
            reasoning=result["comment"],
        )
        if result["key"] != name or job["response"] != {
            "score": receipt.score,
            "reasoning": receipt.reasoning,
        }:
            raise ValueError("unexpected OpenEvals result")
        requests.append(
            {"subject_sha": sha, "rubric": name, "request_sha": receipt.request_sha, "request": req}
        )
        responses.append(receipt.model_dump())
    return requests, responses
