"""Independent arithmetic, scope and replay checks for three-way matching."""

import json

import httpx
import pytest

from packages.benchmark import skillopt_matching as trial
from packages.benchmark.materials import canonical, digest, load
from packages.benchmark.three_way_match import DATA, SPLITS, audit, cases, manifest, oracle


def test_hand_calculated():
    rows = load(DATA / "train.json")
    hand = {
        1: [(3, 80, "qty")],
        2: [(4, 0, "ok")],
        4: [(8, 24, "price"), (5, 122, "both")],
        5: [(4, 28, "qty"), (12, 24, "price"), (2, 63, "qty")],
        7: [(13, 0, "ok"), (2, 182, "both")],
        9: [(0, 90, "both")],
    }
    for n, lines in hand.items():
        assert oracle(rows[n - 1]) == {
            f"F{i}": {"units": u, "gap": g, "reason": r} for i, (u, g, r) in enumerate(lines, 1)
        }


def test_all_documents_reconcile():
    # Simulate chronologically, reversing postings, then add shortages and price variances.
    assert digest(manifest()) == trial.MATERIALS
    assert audit() == (55, 56)
    for split in SPLITS:
        for raw in load(DATA / f"{split}.json"):
            _, cutoff, orders, ledger, invoice = raw
            po = {k: (qty, rate, size) for k, qty, rate, size in orders}

            def count(k, q, po=po):
                return int(q[:-1]) * po[k][2] if isinstance(q, str) else q

            net = {k: 0 for k in po}
            past = net.copy()
            entries = {}
            for day, ref, action, k, q in sorted(ledger):
                if day > cutoff or action == "草":
                    continue
                if ref in entries:
                    account, owner, movement = entries.pop(ref)
                    account[owner] -= movement
                if action != "撤":
                    account = past if action == "核" else net
                    movement = count(k, q) * (-1 if action == "退" else 1)
                    account[k] += movement
                    entries[ref] = account, k, movement
            result = oracle(raw)
            for i, (k, q, rate) in enumerate(invoice, 1):
                requested = count(k, q)
                if k in po:
                    limit, price, _ = po[k]
                    units = max(0, min(requested, limit - past[k], net[k] - past[k]))
                    past[k] += units
                    variance = max(0, rate - price)
                    reason = ("ok", "price", "qty", "both")[
                        2 * int(units < requested) + int(variance > 0)
                    ]
                else:
                    units, variance, reason = 0, 0, "missing"
                gap = (requested - units) * rate + variance * units
                assert result[f"F{i}"] == {"units": units, "gap": gap, "reason": reason}


@pytest.mark.asyncio
@pytest.mark.parametrize("retry", [False, True])
async def test_study_offline(tmp_path, monkeypatch, retry):
    pytest.importorskip("skillopt")
    by_question = {row["question"]: row for split in SPLITS for row in cases(split)}
    count = 0

    async def simulate(self, request):
        nonlocal count
        data = json.loads(request.content)
        system, user = [m["content"] for m in data["messages"]]
        assert data["model"] == "deepseek-flash"
        if user in by_question:
            row = by_question[user]
            index = 2 if "## Fix 2" in system else 1 if "## Fix 1" in system else 0
            if index == 2:
                assert ("## Fix 1" in system) != retry
            mistakes = (("01", "04"), ("04", "05") if retry else ("04",), ())[index]
            reply = {} if row["id"][-2:] in mistakes else json.loads(row["expected_answer"])
        else:
            assert not any(
                r["family"] in user for r in by_question.values() if r["partition"] != "train"
            )
            if "Failed Trajectories" in user:
                count += 1
                reply = {
                    "patch": {
                        "edits": [
                            {"op": "append", "content": f"## Fix {count}\nFirst read the order."}
                        ]
                    }
                }
            elif "Successful Trajectories" in user:
                reply = {"patch": {"edits": []}}
            elif "Patches to merge" in user:
                reply = {
                    "edits": [{"op": "append", "content": f"## Fix {count}\nFirst read the order."}]
                }
            else:
                assert "update-size controller" in system
                reply = {"learning_rate": 1, "reasoning": "test"}
        return httpx.Response(
            200,
            request=request,
            json={
                "model": data["model"],
                "usage": {"prompt_tokens": 100, "completion_tokens": 40},
                "choices": [{"message": {"content": canonical(reply)}, "finish_reason": "stop"}],
            },
        )

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", simulate)
    previous = None
    for phase in trial.CAPS:
        directory = tmp_path / phase
        directory.mkdir()
        plan = trial.protocol(phase, previous)
        previous = await trial.conduct(directory, plan, key="offline")
        await trial.review(previous, plan)
    assert previous["plan"]["retained"] == ["original", "original" if retry else "round1", "round2"]
    assert previous["result"]["deliver"] == "round2"
    assert len(previous["receipts"]) == 72


@pytest.mark.asyncio
async def test_archived_study_without_deepseek(monkeypatch):
    pytest.importorskip("skillopt")

    async def offline(*args, **kwargs):
        pytest.fail("replay contacted network")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", offline)
    pilot = load(trial.archive("pilot"))
    plan = await trial.prepare("search")
    saved = load(trial.archive("search"))
    await trial.review(saved, plan)
    assert saved["result"]["trace"]["review_protocol"] == "autonomous_patch_v2"
    versions = saved["result"]["versions"]
    for n, text in versions.items():
        path = trial.ARCHIVE / f"skillopt-matching-candidate{n}.txt"
        assert path.read_text(encoding="utf-8") == text
        assert all(lock in text for lock in plan["protected"])
    baseline = {r["case"]: r for r in pilot["receipts"]}
    refs = {r["id"]: r for r in plan["cases"]}
    rows = [r for r in saved["receipts"] if r["role"] == "target"]
    diffs = set()
    for r in rows:
        case = r["case"]
        step = saved["rounds"][r["round"]]
        source = versions[str(step["candidate_id"])] if r["round"] else plan["seed"]
        assert r["request_sha256"] == digest(trial.body(source, refs[case]["question"]))
        if not r["round"] and case in baseline:
            assert baseline[case]["request_sha256"] == r["request_sha256"]
            if json.loads(baseline[case]["content"]) != json.loads(r["content"]):
                diffs.add(case)
    assert diffs == {"D07", "D08"}
    assert pilot["result"]["correct"] == {"original": 4}
    first, second = saved["result"]["trace"]["attempts"]
    assert first["decision"] == "regression"
    assert second["parent_candidate_id"] is None
    assert first["feedback_sent_next"] == second["feedback_received"]
    examples = second["feedback_received"]["counterexamples"]
    assert {x["question"] for x in examples} == {
        refs[i]["question"] for i in ("D01", "D07", "D11", "D13", "D14")
    }
    assert second["decision"] == "regression"
    assert saved["result"]["selected"] is None
    assert saved["result"]["stop"] == "max_rounds_reached"
    for step, proposals, applied in [(first, 6, 4), (second, 5, 2)]:
        assert step["upstream_action"] == "accept_new_best"
        assert len(step["merged_edits"]) == proposals
        assert len(step["edits"]) == applied == step["lr_decision"]["raw_learning_rate"]
        assert not step["lr_decision"]["clamped"] and not step["lr_decision"]["fallback"]
    assert len(saved["receipts"]) == 110
    assert saved["peak_uncached_micro_cny"] + pilot["peak_uncached_micro_cny"] == 397518
    with pytest.raises(trial.StopSearch, match="no candidate retained"):
        trial.protocol("acceptance", saved)
    for split, correct, fields in [
        ("train", [4, 5, 5], [61, 57, 62]),
        ("validation", [2, 4, 3], [63, 68, 63]),
    ]:
        filtered = [r for r in rows if refs[r["case"]]["partition"] == split]
        totals, checks = [0] * 3, [0] * 3
        for r in filtered:
            i = r["round"]
            ref = json.loads(refs[r["case"]]["expected_answer"])
            got = json.loads(r["content"])
            totals[i] += got == ref
            checks[i] += sum(
                got[k][name] == value for k, row in ref.items() for name, value in row.items()
            )
        assert totals == correct
        assert checks == fields
    reports = trial.diagnostics(saved)
    for split, linked, units, gaps, inconsistent in [
        ("train", 7, [1, 0, 0], [0, 0, 0], [7, 4, 5]),
        ("validation", 8, [4, 6, 4], [2, 3, 3], [10, 9, 9]),
    ]:
        for i, report in reports[split].items():
            assert report["linked_rows"] == linked
            assert report["linked_units_correct"] == units[i]
            assert report["linked_gap_correct"] == gaps[i]
            assert report["fields"] == 96 and report["priced_rows"] == 31
            assert report["inconsistent_gap"] == inconsistent[i]


@pytest.mark.asyncio
@pytest.mark.parametrize("validation_gain", [False, True])
async def test_official_gate_continuation(tmp_path, monkeypatch, validation_gain):
    """Only the new step may call the transport. A loss must not override the gate."""
    pytest.importorskip("skillopt")
    plan = await trial.prepare("search", official=True)
    prefix, first_text = trial.first_step()
    refs = {c["question"]: c for c in plan["cases"]}
    sent = []
    edit = {"op": "append", "content": "## Continuation\nCheck each posting."}

    async def simulate(self, request):
        data = json.loads(request.content)
        system, user = [m["content"] for m in data["messages"]]
        sent.append(data)
        if user in refs:
            assert first_text.strip() in system and edit["content"] in system
            item = refs[user]
            # Sacrifice development accuracy and some validation items. The official
            # decision must depend exclusively on whether the previous 4/16 is beaten.
            ok = item["id"].startswith("V") and int(item["id"][1:]) <= 4 + int(validation_gain)
            reply = json.loads(item["expected_answer"]) if ok else {}
        else:
            assert not any(
                c["family"] in user for c in refs.values() if c["partition"] == "validation"
            )
            if "Trajectories" in user:
                assert first_text.strip() in user
                assert json.loads(user.split("\n\n", 1)[0])["previous_rejection"] is None
                reply = {"patch": {"edits": [edit] if "Failed Trajectories" in user else []}}
            elif "Patches to merge" in user:
                reply = {"edits": [edit]}
            else:
                assert "update-size controller" in system
                reply = {"learning_rate": 1, "reasoning": "test"}
        return httpx.Response(
            200,
            request=request,
            json={
                "model": data["model"],
                "usage": {"prompt_tokens": 100, "completion_tokens": 40},
                "choices": [{"message": {"content": canonical(reply)}, "finish_reason": "stop"}],
            },
        )

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", simulate)
    record = await trial.conduct(tmp_path, plan, key="offline")
    assert record["receipts"][:71] == prefix
    assert len(sent) == record["new_calls"] <= 41
    assert record["new_micro_cny"] == 520 * len(sent)
    first, second = record["result"]["trace"]["attempts"]
    assert first["decision"] == "accepted" and first["site_regression_passed"] is False
    assert second["parent_candidate_id"] == first["candidate_id"]
    assert second["site_regression_passed"] is False
    assert second["upstream_action"] == ("accept_new_best" if validation_gain else "reject")
    assert record["result"]["selected"] == (2 if validation_gain else 1)
    assert "feedback_received" not in second
    held = trial.protocol("acceptance", record, official=True)
    assert held["selected"] == ("round2" if validation_gain else "round1")
    assert set(held["texts"]) == {"original", "round1", "round2"}
    await trial.review(record, plan)
    assert len(sent) == record["new_calls"]


@pytest.mark.asyncio
async def test_official_archives(monkeypatch):
    pytest.importorskip("skillopt")

    async def offline(*args, **kwargs):
        pytest.fail("official replay contacted network")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", offline)
    search = load(trial.archive("search", True))
    assert digest(search) == "9ce27677d4f161010800b97cd54f2b0bab6bf200e7bba19f52a08d3985290851"
    assert search["new_calls"] == 39 and search["new_micro_cny"] == 170688
    prefix, first = trial.first_step()
    assert search["receipts"][:71] == prefix
    assert search["result"]["versions"]["1"] == first
    assert search["result"]["versions"]["2"] == (
        trial.ARCHIVE / "skillopt-matching-official-candidate2.txt"
    ).read_text(encoding="utf-8")
    trace = search["result"]["trace"]
    assert trace["selection"] == "skillopt.evaluate_gate:hard"
    assert trace["upstream"]["best"] == 1
    a, b = trace["attempts"]
    assert (a["upstream_action"], b["upstream_action"]) == ("accept_new_best", "reject")
    assert b["parent_candidate_id"] == 1 and "feedback_received" not in b
    assert b["lr_decision"]["available_update_items"] == 8
    assert b["lr_decision"]["raw_learning_rate"] == len(b["edits"]) == 2
    assert b["edit_statuses"] == ["applied_insert_after"] * 2
    assert search["rounds"][2]["versus_parent"]["validation"] == {
        "fixed": [],
        "regressed": ["V05", "V08"],
    }
    assert search["rounds"][2]["retained_id"] == 1
    held_plan = await trial.prepare("acceptance", official=True)
    assert held_plan["retained"] == ["original", "round1", "round1"]
    assert held_plan["texts"]["round2"] == search["result"]["versions"]["2"]
    held = load(trial.archive("acceptance", True))
    await trial.review(held, held_plan)
    assert held["result"]["frozen"] == "round1" and "deliver" not in held["result"]
    assert len(held["receipts"]) == 72
    for arm, text in held_plan["texts"].items():
        rows = [r for r in held["receipts"] if r["arm"] == arm]
        for r, item in zip(rows, cases("acceptance"), strict=True):
            assert r["case"] == item["id"]
            assert digest(trial.body(text, item["question"])) == r["request_sha256"]
    assert digest(held) == "61719b3e8df5d345fa243fd78651c4bed646792034100992cef4cfbed164f48b"
    assert held["result"]["correct"] == {"original": 2, "round1": 5, "round2": 3}
    delta = held["result"]["changes"]["round2_vs_round1"]
    assert delta["fixed"] == [] and delta["regressed"] == ["H01", "H09"]
    assert held["peak_uncached_micro_cny"] + search["new_micro_cny"] == 321744
    # Tally leaf fields independently. Losing one field can fail an entire invoice.
    refs = {c["id"]: json.loads(c["expected_answer"]) for c in cases("acceptance")}
    assert sum(len(item) * 3 for item in refs.values()) == 159
    for arm, expected in [("original", 95), ("round1", 94), ("round2", 82)]:
        count = 0
        for r in held["receipts"]:
            if r["arm"] != arm:
                continue
            answer = json.loads(r["content"])
            for line, fields in refs[r["case"]].items():
                count += sum(answer[line][k] == v for k, v in fields.items())
        assert count == expected


@pytest.mark.asyncio
async def test_extend_from_rejection_through_skip_and_cached_candidate(tmp_path, monkeypatch):
    """Replay two official steps and simulate the remaining four. Never post archived requests."""
    pytest.importorskip("skillopt")
    plan = trial.extended_plan()
    refs = {r["question"]: r for r in plan["cases"]}
    prefix, first = trial.two_steps()
    second = load(trial.archive("search", True))["result"]["trace"]["attempts"][1]
    sent = []
    step = 2

    async def simulate(self, request):
        nonlocal step
        body = json.loads(request.content)
        system, user = [m["content"] for m in body["messages"]]
        sent.append(body)
        if user in refs:
            # The skipped and cached steps need no new work by the solver.
            assert "## Test 5" in system
            assert step in (5, 6)
            item = refs[user]
            reply = json.loads(item["expected_answer"]) if int(item["id"][1:]) <= 5 else {}
        else:
            assert first.strip() in user
            assert not any(
                row["family"] in user for row in refs.values() if row["partition"] == "validation"
            )
            if "Trajectories" in user:
                assert "### Step 2 — REJECT" in user
                assert "Rejected edits (score withheld → withheld)" in user
            if "Failed Trajectories" in user and (
                len(sent) == 1
                or "Trajectories" not in sent[-2]["messages"][1]["content"]
                or "Successful Trajectories" in sent[-2]["messages"][1]["content"]
            ):
                step += 1
            if step == 6 and "Trajectories" in user:
                assert "## Test 5" in user
            edits = (
                []
                if step == 3
                else second["edits"]
                if step == 4
                else [{"op": "append", "content": f"## Test {step}\nCheck the invoice."}]
            )
            if "Trajectories" in user:
                reply = {"patch": {"edits": edits if "Failed Trajectories" in user else []}}
            elif "Patches to merge" in user:
                reply = {"edits": edits}
            else:
                assert "update-size controller" in system
                reply = {"learning_rate": len(edits), "reasoning": "offline"}
        return httpx.Response(
            200,
            request=request,
            json={
                "model": body["model"],
                "usage": {"prompt_tokens": 100, "completion_tokens": 40},
                "choices": [{"message": {"content": canonical(reply)}, "finish_reason": "stop"}],
            },
        )

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", simulate)
    record = await trial.conduct(tmp_path, plan, key="offline")
    assert record["receipts"][:110] == prefix
    assert record["new_calls"] == len(sent)
    assert [r["decision"] for r in record["rounds"][3:]] == [
        "skip_no_patches",
        "duplicate",
        "accepted",
        "insufficient_gain",
    ]
    assert record["rounds"][6]["parent_id"] == record["rounds"][5]["candidate_id"]
    assert record["result"]["trace"]["upstream"]["best"] == 5
    assert record["history_seen"]["3"]["rejected_edits"] == 1
    assert record["history_seen"]["6"]["rejected_edits"] == 2
    await trial.review(record, plan)
    assert len(sent) == record["new_calls"]


@pytest.mark.asyncio
async def test_real_official_extension_offline(monkeypatch):
    pytest.importorskip("skillopt")

    async def offline(*args, **kwargs):
        pytest.fail("replay must not contact the model")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", offline)
    plan = trial.extended_plan()
    record = load(trial.archive("extend", True))
    await trial.review(record, plan)
    previous = load(trial.archive("search", True))
    prefix = previous["receipts"]
    assert record["receipts"][:110] == prefix
    assert record["rounds"][:3] == previous["rounds"]
    trace = record["result"]["trace"]
    assert trace["attempts"][:2] == previous["result"]["trace"]["attempts"]
    assert record["history_seen"]["3"]["steps"] == ["1 — ACCEPT_NEW_BEST", "2 — REJECT"]
    assert record["history_seen"]["3"]["rejected_edits"] == 1
    new = record["receipts"][110:]
    assert len(new) == record["new_calls"] <= 164
    assert (
        sum(2 * r["input"] + 8 * r["output"] for r in new) == record["new_micro_cny"] <= 1_200_000
    )
    by_id = {c["id"]: c for c in plan["cases"]}
    for step, summary in zip(trace["attempts"][2:], record["rounds"][3:], strict=True):
        n = step["round"]
        assert step["parent_candidate_id"] == record["rounds"][n - 1]["retained_id"]
        assert "feedback_received" not in step
        if "candidate" not in summary:
            continue
        assert (step["decision"] == "accepted") == (step["upstream_action"] == "accept_new_best")
        text = record["result"]["versions"][str(step["candidate_id"])]
        assert text == (
            trial.ARCHIVE / f"skillopt-matching-official-candidate{step['candidate_id']}.txt"
        ).read_text(encoding="utf-8")
        targets = [r for r in new if r["round"] == n and r["role"] == "target"]
        assert len(targets) == len(by_id)
        assert {r["case"] for r in targets} == set(by_id)
        for r in targets:
            q = by_id[r["case"]]["question"]
            assert digest(trial.body(text, q)) == r["request_sha256"]
    assert digest(record) == "2948d10b638c46925960f2934d95998d4068984c500e8b0aff9ef976ee3652a3"
    assert record["new_calls"] == 156 and record["new_micro_cny"] == 706028
    assert trace["upstream"] == {
        "event": "done",
        "steps": 6,
        "best": 1,
        "accepted": 1,
        "rejected": 5,
        "skipped": 0,
    }
    assert [r["candidate"]["validation"] for r in record["rounds"][1:]] == [4, 2, 4, 4, 3, 2]
    for i in range(3, 7):
        assert record["history_seen"][str(i)]["rejected_edits"] == i - 2
        assert record["rounds"][i]["parent_id"] == record["rounds"][i]["retained_id"] == 1
        assert record["rounds"][i]["versus_parent"]["train"] == {"fixed": [], "regressed": []}
    # Some invoices have no second application against the same order line.
    dev = load(DATA / "train.json")
    wrong_first = {
        r["case"]
        for r in prefix
        if r["round"] == 1
        and r["role"] == "target"
        and r["case"].startswith("D")
        and json.loads(r["content"]) != json.loads(by_id[r["case"]]["expected_answer"])
    }
    assert len(wrong_first) == 11
    unique = {
        f"D{i:02}"
        for i, (*_, invoice) in enumerate(dev, 1)
        if len({row[0] for row in invoice}) == len(invoice)
    }
    assert wrong_first & unique == {"D01", "D08", "D09", "D13"}
