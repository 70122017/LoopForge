"""Compare frozen answers across runtime versions, verifying both report seals."""

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from apps.api.app import evaluation_store as store
from packages.evaluation.comparison import fingerprint
from scripts.skill_eval import load


def assert_same_deliveries(out, archive):
    # The site seal includes the bytes of the sandbox and scoring modules. The
    # archived DB is intentionally not published. Check its committed summary
    # and verify today's seals against the actual re-opened site results.
    fresh = load(out / "report.json")["targets"]
    frozen = load(archive / "report.json")["targets"]
    assert fingerprint(fresh) == load(out / "summary.json")["targets_sha"]
    assert fingerprint(frozen) == load(archive / "summary.json")["targets_sha"]
    engine = create_engine(f"sqlite:///{out / 'simulation.sqlite'}")
    try:
        with Session(engine) as db:
            for target, row in fresh.items():
                for site, old in zip(
                    row["site_reports"], frozen[target]["site_reports"], strict=True
                ):
                    job = store.by_run(db, site["run_id"])
                    assert store.read(db, job).trials
                    assert job.id == site["plan_id"]
                    assert site.pop("seal") == job.seal == fingerprint(job.snapshot["context"])
                    assert site.pop("result_sha") == job.result_sha
                    old.pop("seal")
                    old.pop("result_sha")
    finally:
        engine.dispose()
    # Includes every trial, score, candidate body, site ID and source linkage.
    assert fingerprint(fresh) == fingerprint(frozen)
