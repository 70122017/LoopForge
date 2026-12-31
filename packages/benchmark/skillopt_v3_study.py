"""V3: historical suggestion probes on/off, both with Rewrite and repeat feedback."""

from packages.benchmark.skillopt_refund import ROOT, require
from packages.benchmark.skillopt_v1_study import LiveStudy, run_study
from packages.benchmark.skillopt_versions import REWRITE

OUT = ROOT / "benchmark_runs/skillopt-v3-01"
ARCHIVE = ROOT / "docs/checkpoints/2026-12-28/skillopt-v3-01"


class V3Study(LiveStudy):
    version = "v3"
    holdout = 6  # Exclude both earlier live studies and all three mock fixtures.

    def plan(self):
        require(self.editor == REWRITE, "V3 uses the preset Rewrite mode")
        spec = super().plan()
        for arm in self.VERSIONS:
            require(
                spec["arms"][arm]
                == {
                    "update_mode": REWRITE,
                    "gate_appendix": True,
                    "repeat_mode": "feedback",
                    "history": arm == "change",
                },
                "V3 factor drift",
            )
        return spec


if __name__ == "__main__":
    run_study(V3Study("v3"), OUT, ARCHIVE)
