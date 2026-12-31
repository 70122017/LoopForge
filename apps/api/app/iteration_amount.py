"""Money at the workbench transport boundary. Independent of optimization and scoring."""

from threading import Lock

from apps.api.app import evaluation_text as text
from apps.api.app import personal_models as personal
from apps.api.app.models import OptimizationTask
from packages.adapters.llm_classifier_adapter import classifier_messages
from packages.evaluation.comparison import fingerprint
from packages.loop_core.budget import ResourceBudgetExhausted


def last_approval(db, project_id, plan_hash, *, lock=False):
    """Do not spend the same approval again after unused acceptance cases are released."""
    task = OptimizationTask
    query = (
        db.query(task.id)
        .filter(
            task.project_id == project_id,
            task.config_snapshot["amount_plan"].as_string() == plan_hash,
        )
        .order_by(task.id.desc())
    )
    row = (query.with_for_update() if lock else query).first()
    return row[0] if row else None


def budget_fingerprint(config):
    return fingerprint(
        [config.get("business_iteration"), config.get("optimizer"), config.get("max_rounds")]
    )


def panel_amount(route, body, rows):
    """Reserve the classifier's actual message shape, without submitting an answer."""
    return sum(
        text.reserve_amount(
            classifier_messages(body, row.question),
            route["max_tokens"],
            route["input_cny"],
            route["output_cny"],
        )
        for row in rows
    )


def preview(route, seed, cases, limit):
    if route["input_cny"] is None or route["output_cny"] is None:
        if limit is not None:
            raise ValueError("请先补齐模型的输入和输出单价，再设置金额上限。")
        return {}
    # Before training the second body is unknown. Keep room for a pair of
    # seed-sized panels. Check the actual frozen pair again before either send.
    acceptance = 2 * panel_amount(route, seed, (c for c in cases if c.partition == "locked_test"))
    opening = acceptance + panel_amount(
        route, seed, (c for c in cases if c.partition == "validation")
    )
    if limit is not None and limit < opening:
        raise ValueError(
            f"首批验证与两稿验收预计需预留 ¥{opening / 1e6:.6f}，超过本次金额上限。"
            "请调整预算，尚未占用验收题。"
        )
    return {"acceptance_micro_cny": acceptance, "opening_micro_cny": opening}


class Spending:
    """One run, both clients. No network I/O under the lock."""

    def __init__(self, contract):
        self.limit = contract["max_micro_cny"]
        self.hold = contract["acceptance_micro_cny"]
        self.route = contract["api"]
        if self.route["input_cny"] is None or self.route["output_cny"] is None:
            raise ValueError("缺少计价配置")
        self.lock = Lock()
        self.pending = self.spent = self.targets = self.edits = 0
        self.stopped = False

    def _check(self, request):
        if self.stopped or self.spent + self.pending + self.hold + request > self.limit:
            self.stopped = True
            raise ResourceBudgetExhausted("max_micro_cny")

    def begin_acceptance(self, cases, bodies):
        total = sum(panel_amount(self.route, body, cases) for body in bodies)
        with self.lock:
            self.hold = 0
            self._check(total)

    def reserve(self, api, data, *, target, dispatch=None):
        amount = text.reserve(api, data)
        with self.lock:
            self._check(amount)
            if dispatch is not None:
                dispatch(data["messages"][-1]["content"])
            self.pending += amount
            if target:
                self.targets += 1
            else:
                self.edits += 1
        return amount

    def settle(self, reservation, usage, output_limit):
        cost = personal.estimate(
            usage.input_tokens,
            usage.output_tokens,
            self.route["input_cny"],
            self.route["output_cny"],
        )
        with self.lock:
            self.pending -= reservation
            self.spent += cost
            if cost > reservation or usage.output_tokens > output_limit:
                # A provider can report more than requested. Keep the true
                # charge and stop, even if the rest of the budget was ample.
                self.stopped = True
                raise ResourceBudgetExhausted("provider_over_reservation")

    def snapshot(self):
        with self.lock:
            return {
                "max_micro_cny": self.limit,
                "spent_micro_cny": self.spent,
                "pending_micro_cny": self.pending,
                "sent": self.targets + self.edits,
                "target_calls": self.targets,
                "optimizer_calls": self.edits,
            }
