"""V2: diagnostic versus feedback, both on the preconfigured Rewrite path."""

from packages.benchmark.skillopt_refund import ROOT, require
from packages.benchmark.skillopt_v1_study import LiveStudy, run_study
from packages.benchmark.skillopt_versions import REWRITE

OUT = ROOT / "benchmark_runs/skillopt-v2-01"
ARCHIVE = ROOT / "docs/checkpoints/2026-12-28/skillopt-v2-01"


class V2Study(LiveStudy):
    version = "v2"
    holdout = 5  # 4 was consumed by V1.

    def plan(self):
        require(self.editor == REWRITE, "V2 uses the preset Rewrite mode")
        spec = super().plan()
        for arm, mode in [("control", "diagnostic"), ("change", "feedback")]:
            require(
                spec["arms"][arm]
                == {
                    "update_mode": REWRITE,
                    "gate_appendix": True,
                    "repeat_mode": mode,
                    "history": False,
                },
                "V2 factor drift",
            )
        return spec


if __name__ == "__main__":
    run_study(V2Study("v2"), OUT, ARCHIVE)
