"""Local, one-turn subscription transport. No access to a bundle, labels or optimizer state."""

from collections import Counter, defaultdict, deque
from pathlib import Path
from threading import Lock

from packages.evaluation.comparison import fingerprint
from packages.evaluation.skill_bundle import encode, parse
from packages.loop_core.budget import BudgetConfig, BudgetTracker, ResourceBudgetExhausted
from scripts import codex_probe as cli

PREFIX = cli.PREFIX


def serialize(messages):
    """The CLI takes a single stdin string. Keep role-bearing logical hashes separately."""
    if isinstance(messages, str):
        messages = [messages]
    if not isinstance(messages, (tuple, list)) or not messages:
        raise ValueError("missing Codex messages")
    parts = []
    for message in messages:
        if isinstance(message, dict):
            if set(message) != {"role", "content"} or message["role"] not in {
                "system",
                "user",
                "assistant",
                "developer",
            }:
                raise ValueError("unsupported Codex message")
            message = message["content"]
        if not isinstance(message, str):
            raise ValueError("non-text Codex message")  # noqa: TRY004 - invalid payload
        parts.append(message)
    prompt = PREFIX + "\n".join(parts)
    cli.validate_text(prompt)
    return prompt


def _lane(ticket):
    return ticket["target"], ticket.get("arm", ticket["engine"])


def _block(ticket):
    return _lane(ticket), ticket["stage"], ticket["round"]


def _common(identity):
    """Strip only the group label, never the underlying engine or sampling coordinates."""
    return {k: v for k, v in identity.items() if k != "arm"}


def skillopt_peers(arms):
    """Pair opposite feedback settings in requested order; first arm owns the prefix."""
    unpaired = defaultdict(deque)
    peers = {}
    for arm in arms:
        if arm["engine"] != "skillopt":
            continue
        flag, target, name = arm["progress_feedback"], arm["target"], arm["id"]
        if unpaired[target, not flag]:
            peers[name] = unpaired[target, not flag].popleft()
        else:
            unpaired[target, flag].append(name)
    return peers


class SharedPrefix:
    """One ordered occurrence per observation. Parallel analysts may exchange order."""

    def __init__(self, source):
        self.source = source
        self.remaining = []
        self.fork = None
        self.shared_calls = 0
        self.pinned = None
        self.shared_analysts = defaultdict(list)

    def append(self, identity, baseline, row):
        # Equal analyst inputs may produce different answers. Completion order
        # is not stable across a restart, so bind occurrences in dispatch order.
        i = len(self.remaining)
        if identity["stage"] == "analyst":
            while (
                i
                and _block(self.remaining[i - 1][0]) == _block(identity)
                and self.remaining[i - 1][2]["ticket"]["n"] > row["ticket"]["n"]
            ):
                i -= 1
        self.remaining.insert(i, (identity, baseline, row))

    def consume(self, identity, baseline):
        block = _block(identity)
        # An unchanged sibling can arrive on either side of a changed analyst
        # when training resumes. Restore its original physical/shared assignment.
        pinned = self.pinned if self.pinned and _block(self.pinned["fork"]) == block else None
        if self.fork is not None and not pinned:
            return None
        for i, (old, base, receipt) in enumerate(self.remaining):
            if _block(old) != block or (i and identity["stage"] != "analyst"):
                break
            n = receipt["ticket"]["n"]
            if old == identity and (not pinned or n in pinned["shared"]):
                self.shared_calls += 1
                self.remaining.pop(i)
                if identity["stage"] == "analyst":
                    self.shared_analysts[block].append(n)
                return receipt
            if identity["stage"] == "analyst" and base == baseline:
                # The two logical messages and the actual CLI inputs differ only
                # by development deltas rendered in the official trajectory.
                fork = {
                    **identity,
                    "source_request_sha": old["request_sha"],
                    "source_prompt_sha256": old["prompt_sha256"],
                    "source_ticket": n,
                    "without_progress_sha": base["request_sha"],
                }
                if pinned and pinned["fork"] != fork:
                    continue
                self.fork = fork
                self.pinned = pinned or {
                    "fork": fork,
                    "shared": sorted(self.shared_analysts[block]),
                }
                self.remaining = [
                    slot
                    for slot in self.remaining
                    if slot[2]["ticket"]["n"] in self.pinned["shared"]
                ]
                return None
        if pinned:
            return None
        raise ValueError("unexpected difference before SkillOpt feedback intervention")

    def status(self):
        if self.remaining or (self.pinned and not self.fork):
            raise ValueError("incomplete SkillOpt shared prefix")
        return {
            "observed": self.fork is not None,
            "source": self.source,
            "shared_calls": self.shared_calls,
            "fork": self.fork,
        }


class Sessions:
    """Dispatch and audit independent turns, seed sharing and paired observations."""

    def __init__(
        self,
        folder,
        *,
        limit,
        reserve,
        invoke,
        resume=False,
        per_lane=None,
        study=None,
        arms=None,
        seed_sha=None,
    ):
        self.path = Path(folder) / "turns"
        self.journal = self.path.parent / "dispatch.log"
        self.seed_sha = seed_sha
        self.scope = fingerprint(
            [study, limit, reserve, per_lane, invoke is not None, arms, seed_sha]
        )
        self.sources, self.followers = {}, {}
        self.feedback_tracked = {
            (a["target"], a["id"]) for a in arms or () if a["engine"] in ("skillopt", "direct")
        }
        self.feedback_seen = set()
        self.shared_usage = defaultdict(Counter)
        for name, source in skillopt_peers(arms or ()).items():
            self.followers[name] = self.sources[source] = SharedPrefix(source)
        self.invoke = invoke
        self.lock = Lock()
        self.budget = BudgetTracker(BudgetConfig(max_target_calls=limit))
        self.budget.reserve_targets(reserve)
        self.per_lane = per_lane
        self.reserve = reserve
        self.opened = False
        self.dispatched = set()
        self.threads = set()
        self.shared = {}
        self.reuses = []
        self.usage = Counter()
        self.by_lane = {}
        self.unknown_usage = 0
        self.charged = Counter()
        self.pending = []
        self.replayed = 0
        self.count = 0
        if resume:
            self._restore()
        else:
            self.path.mkdir(mode=0o700)
            with self.journal.open("x") as log:
                print(self.scope, file=log)

    def _restore(self):
        # A failed or interrupted attempt still consumed its slot. A completed
        # observation is replayed once, at its original stage and batch only.
        if (
            not self.path.is_dir()
            or self.path.is_symlink()
            or self.journal.is_symlink()
            or not self.journal.is_file()
        ):
            raise ValueError("missing Codex dispatch ledger")
        log = self.journal.read_text().splitlines()
        turns = sorted(self.path.glob("*.json"))
        stopped = self.path.parent / "interrupted.json"
        if stopped.exists() and (
            stopped.is_symlink() or parse(stopped.read_text())["sessions"]["attempts"] > len(turns)
        ):
            raise ValueError("missing recorded attempts")
        if len(log) != len(turns) + 1 or log[0] != self.scope:
            raise ValueError("changed or incomplete Codex dispatch ledger")
        retry = {}
        for path, digest in zip(turns, log[1:], strict=True):
            if path.is_symlink():
                raise ValueError("invalid Codex receipt")
            row = parse(path.read_text())
            if row.pop("receipt_sha") != fingerprint(row) or row.get("scope") != self.scope:
                raise ValueError("invalid Codex receipt")
            self.count += 1
            ticket = row["ticket"]
            if (
                ticket["n"] != self.count
                or path != self._file(self.count)
                or fingerprint([self.scope, ticket]) != digest
            ):
                raise ValueError("gap in Codex reservations")
            if ticket["stage"] == "locked_test":
                raise ValueError("cannot resume an opened acceptance")
            if "prefix_boundary" in ticket:
                self.followers[ticket["arm"]].pinned = ticket["prefix_boundary"]
            self.budget.record_call("target")
            if row["status"] not in ("started", "failed", "completed"):
                raise ValueError("unexpected Codex receipt state")
            self._observe(row)
            key = fingerprint({k: v for k, v in ticket.items() if k != "n"})
            # A failed turn still binds the next request. Repeated failures cost
            # one slot each, but only the eventual success is an observation.
            if key in retry:
                self.pending[retry[key]] = row
            else:
                self.pending.append(row)
            if row["status"] != "completed":
                retry.setdefault(key, len(self.pending) - 1)
                self._charge_lane(ticket)
            else:
                retry.pop(key, None)

    def _file(self, n):
        return self.path / f"{n:08d}.json"

    def _persist(self, row, *, start=False):
        path = self._file(row["ticket"]["n"])
        dest = path if start else path.with_suffix(".tmp")
        with dest.open("x", encoding="utf-8") as f:
            f.write(encode({**row, "receipt_sha": fingerprint(row)}))
        if start:
            with self.journal.open("a") as log:
                print(fingerprint([self.scope, row["ticket"]]), file=log)
        else:
            dest.replace(path)

    def _observe(self, row):
        t = row["ticket"]
        counts = self.by_lane.setdefault(_lane(t), Counter())
        counts["attempts"] += 1
        counts["completed"] += int(row["status"] == "completed")
        if row.get("usage") is None:
            self.unknown_usage += 1
        else:
            usage = cli.validate_usage(row["usage"])
            self.usage.update(usage)
            counts.update(usage)
        if row["status"] == "completed":
            thread = row["thread_sha256"]
            if not thread or thread in self.threads or row["usage"] is None:
                raise ValueError("invalid or repeated Codex thread")
            cli.validate_text(row["answer"])
            self.threads.add(thread)

    def _charge_lane(self, ticket):
        if not self.per_lane or ticket["engine"] == "acceptance":
            return
        kind = (
            "target" if ticket["case"] is not None or ticket["stage"] == "answer" else "optimizer"
        )
        key = (*_lane(ticket), kind)
        if self.charged[key] >= self.per_lane[kind]:
            raise ResourceBudgetExhausted(f"max_{kind}_calls")
        self.charged[key] += 1

    def model(self, target, engine, *, arm=None):
        return Subscription(self, target, engine, arm)

    def open_acceptance(self, count):
        if self.pending or self.opened or count > self.reserve:
            raise ValueError("incomplete training replay or invalid acceptance reservation")
        self.budget.reserve_targets(0)
        self.budget.require_batch(targets=count)
        self.opened = True

    def _match(self, identity):
        if not self.pending:
            return None
        for i, row in enumerate(self.pending):
            ticket = row["ticket"]
            if _block(ticket) != _block(identity) or (i and identity["stage"] != "analyst"):
                break
            if ticket == {**identity, "n": ticket["n"]}:
                self.pending.pop(i)
                if row["status"] != "completed":
                    return None
                self.replayed += 1
                return row
        raise ValueError("Codex replay diverged before end of prefix")

    def request(
        self,
        target,
        engine,
        stage,
        logical,
        messages,
        *,
        step=None,
        case=None,
        body_sha=None,
        batch=None,
        repeat=None,
        fresh=False,
        initial=False,
        arm_id=None,
        context=None,
        without_progress=None,
        feedback_observed=False,
    ):
        if (stage == "locked_test") != self.opened:
            raise ValueError("wrong Codex execution partition")
        prompt = serialize(messages)
        identity = {
            "target": target,
            "engine": engine,
            "stage": stage,
            "round": step,
            "case": case,
            "repeat": repeat,
            "body_sha": body_sha,
            "batch": batch,
            "fresh": fresh,
            "request_sha": fingerprint(logical),
            "prompt_sha256": cli.digest(prompt),
        }
        original = self.sources.get(arm_id)
        follower = self.followers.get(arm_id)
        if arm_id is not None:
            identity["arm"] = arm_id
        if context is not None:
            identity["history_sha"] = context
        common = _common(identity)
        baseline = common
        if without_progress is not None:
            baseline = {
                **common,
                "request_sha": fingerprint(without_progress),
                "prompt_sha256": cli.digest(serialize(without_progress)),
            }

        def record(row):
            if original is not None:
                original.append(common, baseline, row)
            if initial and follower is None:
                self.shared[key] = row
            return row["answer"]

        # Allocate tickets in dispatch order. Never hold the ledger lock
        # during a model call, as analysts can finish out of order.
        with self.lock:
            self._charge_lane(identity)
            key = stage, case, body_sha, repeat, identity["request_sha"], identity["prompt_sha256"]
            if feedback_observed or baseline != common:
                self.feedback_seen.add(_lane(identity))
            shared = None
            if follower is not None:
                shared = follower.consume(common, baseline)
                if (
                    not shared
                    and follower.pinned
                    and _block(follower.pinned["fork"]) == _block(common)
                ):
                    identity["prefix_boundary"] = follower.pinned
            elif initial:
                shared = self.shared.get(key)
            if shared is not None:
                self.reuses.append(
                    {
                        **identity,
                        "source": shared["ticket"]["n"],
                        "via": "prefix" if follower else "seed",
                    }
                )
                self.shared_usage[_lane(identity)].update(shared["usage"])
                return record(shared)
            row = self._match(identity)
            if row is not None:
                return record(row)
            self.budget.record_call("target")
            self.count += 1
            ticket = {**identity, "n": self.count}
            row = {"ticket": ticket, "status": "started", "scope": self.scope}
            self._persist(row, start=True)
            if stage == "locked_test":
                self.dispatched.add(case)
        usage = None
        try:
            thread, counts, answer = (
                self.invoke(dict(ticket), prompt) if self.invoke is not None else cli.answer(prompt)
            )
            usage = cli.validate_usage(counts)
            cli.validate_text(answer)
            if not isinstance(thread, str) or not thread.strip():
                raise ValueError("missing thread")
        except Exception as exc:  # noqa: BLE001 - fail closed without provider text
            if isinstance(exc, cli.TurnError) and exc.usage is not None:
                try:
                    usage = cli.validate_usage(exc.usage)
                except cli.TurnError:
                    usage = None
            row.update(status="failed", error=type(exc).__name__, usage=usage)
        else:
            row.update(status="completed", thread_sha256=thread, usage=usage, answer=answer)
        with self.lock:
            if row["status"] == "completed" and row["thread_sha256"] in self.threads:
                row = {
                    "ticket": ticket,
                    "scope": self.scope,
                    "status": "failed",
                    "error": "duplicate_thread",
                    "usage": usage,
                }
            self._persist(row)
            self._observe(row)
            if row["status"] == "failed":
                raise RuntimeError(f"Codex turn {ticket['n']} failed ({row['error']})")
            return record(row)

    def summary(self):
        return {
            "attempts": self.count,
            "completed": len(self.threads),
            "without_receipt": self.count - len(self.threads),
            "usage": dict(self.usage),
            "unknown_usage": self.unknown_usage,
            "prefix_replays": self.replayed,
            "reserved": self.reserve,
            "unused_reserve": self.reserve
            - sum(
                c["attempts"] for (_, engine), c in self.by_lane.items() if engine == "acceptance"
            ),
            "shared_reuses": len(self.reuses),
            "unused": self.budget.config.max_target_calls - self.count,
        }

    def meter(self, target, engine):
        lane = (target, engine)
        return {
            "source": "fixture" if self.invoke is not None else "codex-subscription",
            "attempts": 0,
            "completed": 0,
            **self.by_lane.get(lane, {}),
            "shared_reuses": sum(_lane(r) == lane for r in self.reuses),
            "shared_usage": dict(self.shared_usage[lane]),
            **(
                {"feedback_observed": lane in self.feedback_seen}
                if lane in self.feedback_tracked
                else {}
            ),
            **({"prefix": self.followers[engine].status()} if engine in self.followers else {}),
        }

    def report(self, frozen, total):
        lanes = [run for group in frozen.values() for run in group.values()]
        for run in lanes:
            meter = run["meter"]
            if meter.get("completed", 0) + meter["shared_reuses"] != sum(run["calls"].values()):
                raise ValueError("training sessions do not match the lane ledger")
        if (
            sum(c["completed"] for (_, engine), c in self.by_lane.items() if engine == "acceptance")
            != total
        ):
            raise ValueError("unbalanced acceptance")
        mock = self.invoke is not None
        return {
            "mode": "codex_fixture" if mock else "codex_subscription",
            "external_calls": 0 if mock else self.count,
            "sessions": self.summary(),
        }


class Subscription:
    """Lane owns caching, grading, feedback and selection. No speculative dispatch."""

    @property
    def parallel_analysts(self):
        # The pinned trainer accumulates same-kind patches in completion order.
        # Paired runs and receipt replay need the prior ordered transport for
        # byte-identical downstream prompts. Never relax Merge hash checks.
        return not (
            self.sessions.pending
            or self.arm_id in self.sessions.sources
            or self.arm_id in self.sessions.followers
        )

    def __init__(self, sessions, target, engine, arm=None):
        self.arm_id = arm["id"] if arm else None
        self.include = arm["progress_feedback"] if arm else True
        self.context = None
        self.deltas = []
        self.sessions = sessions
        self.target = target
        self.engine = engine
        self.seen = set()

    def record_feedback(self, step, progress, history):
        if self.arm_id is None:
            return
        # The goal and scored batch remain identical in both arms. Check past
        # parent and gate decisions too, even when two versions have the same text.
        self.context = fingerprint(
            [
                step,
                progress,
                [
                    [
                        row[k]
                        for k in (
                            "round",
                            "parent",
                            "parent_sha",
                            "proposal",
                            "decision",
                            "retained",
                            "retained_sha",
                            "batch_sha",
                        )
                    ]
                    for row in history
                ],
            ]
        )
        self.deltas = [encode(v) for v in (progress or {}).get("by_case", {}).values()]

    def _baseline(self, messages):
        # Reconstruct hashes for comparison only. Never mutate or send the stripped copy.
        if not self.deltas or not self.include:
            return None
        system, text = messages
        for value in self.deltas:
            text = text.replace(
                "\ndevelopment_progress " + value + "\nTask type: ", "\nTask type: "
            )
            text = text.replace(', "development_progress": ' + value + "}\nSteps: ", "}\nSteps: ")
        return [system, text] if text != messages[1] else None

    def answer_at(self, request, *, partition, case, repeat, body_sha, batch, fresh):
        key = partition, case
        first = key not in self.seen and partition in ("development", "validation")
        self.seen.add(key)
        return self.sessions.request(
            self.target,
            self.engine,
            partition,
            request,
            request["messages"],
            case=case,
            body_sha=body_sha,
            batch=batch,
            repeat=repeat,
            fresh=fresh,
            initial=first and not fresh and self.sessions.seed_sha in (None, body_sha),
            arm_id=self.arm_id,
        )

    def answer(self, request):
        return self.sessions.request(
            self.target, self.engine, "answer", request, request["messages"], arm_id=self.arm_id
        )

    def fresh_answer(self, request):
        return self.sessions.request(
            self.target,
            self.engine,
            "answer",
            request,
            request["messages"],
            arm_id=self.arm_id,
            fresh=True,
        )

    def edit(self, step, stage, messages, parent):
        observed = False
        if stage == "direct" and self.arm_id:
            observed = any(
                "development_progress" in row for row in parse(messages[1])["development"]
            )
        return self.sessions.request(
            self.target,
            self.engine,
            stage,
            messages,
            messages,
            step=step,
            body_sha=fingerprint(parent),
            arm_id=self.arm_id,
            context=self.context,
            without_progress=self._baseline(messages) if stage == "analyst" else None,
            feedback_observed=observed,
        )
