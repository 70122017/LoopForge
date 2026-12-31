import pytest
from pydantic import ValidationError

from packages.optimizers.instruction_rules import (
    Observation,
    Proposals,
    Rule,
    Vocabulary,
    match,
    observations,
    screen,
)


def proposal(**changes):
    return {
        "field": "route",
        "from": "standard",
        "to": "forward",
        "all_of": {"a": "on", "b": "on"},
        "otherwise": "keep_parent",
        "evidence_ids": ["a", "b"],
        "preserve_ids": ["other"],
        **changes,
    }


def packet():
    data = [
        ("a", "on", "on", "standard", "forward"),
        ("b", "on", "on", "standard", "forward"),
        ("other", "off", "on", "standard", "standard"),
        ("uncited", "on", "off", "standard", "standard"),
        ("priority", "on", "on", "cancel", "cancel"),
    ]
    cases = []
    for i, a, b, actual, expected in data:
        cases.append(
            {
                "id": i,
                "source": i,
                "rule_quote": None,
                "facts": {"a": {"value": a}, "b": {"value": b}},
                "actual": {"route": actual},
                "expected": {"route": expected},
                "wrong": [] if actual == expected else ["route"],
                "passed": actual == expected,
            }
        )
    return {
        "cases": cases,
        "groups": [{"field": "route", "ids": ["a", "b"]}],
        "vocabulary": {
            "facts": {"a": ["on", "off"], "b": ["on", "off"]},
            "actions": {"route": ["standard", "forward", "cancel"]},
        },
    }


def check(data, *items):
    return screen(Proposals.model_validate({"rules": list(items)}), data)


def test_three_valued_match_and_verified_quotes():
    rule = Rule.model_validate(proposal())
    assert match(rule, {"a": {"value": "off"}}) is False
    assert match(rule, {"a": {"value": "on"}}) is None
    assert match(rule, {"a": {"value": "on"}, "b": {"value": "on"}}) is True
    vocab = Vocabulary(facts={"a": ("on", "off")}, actions={"result": ("move", "keep")})
    assert observations(vocab, "a on", lambda q: {}) == {}
    for name, value, quote in (("a", "on", "missing"), ("a", "x", "on"), ("label", "on", "on")):
        with pytest.raises(ValueError, match="题面引文"):
            obs = {name: Observation(value=value, quote=quote)}
            observations(vocab, "a on", lambda q, data=obs: data)


def test_filter_checks_uncited_cases_priorities_and_equivalent_rules():
    data = packet()
    result = check(data, proposal(all_of={"a": "on"}), proposal(), proposal())
    first, second, third = result["trials"]
    assert first["reason"] == "counterexample" and first["lost"] == ["uncited"]
    assert second["other_branches"] == ["priority"] and second["fixed"] == ["a", "b"]
    assert third["reason"] == "equivalent" and result["selected"] == [second]
    del data["cases"][3]["facts"]["b"]
    result = check(data, proposal())
    assert not result["selected"] and result["trials"][0]["unknown"] == ["uncited"]


def test_support_by_independent_sources_and_public_contract():
    data = packet()
    data["cases"][1]["source"] = "a"
    assert check(data, proposal())["trials"][0]["reason"] == "insufficient_evidence"
    data["cases"][1]["rule_quote"] = "public rule"
    assert check(data, proposal())["selected"]
    with pytest.raises(ValidationError):
        check(data, *[proposal()] * 4)
    with pytest.raises(ValidationError):
        check(data, proposal(code="do something"))
    for rule in [
        proposal(all_of={"expected": "on"}),
        proposal(to="typo"),
        proposal(evidence_ids=["other"]),
        proposal(preserve_ids=["missing"]),
        proposal(evidence_ids=["a", "a"]),
    ]:
        assert not check(data, rule)["selected"]


def test_opposite_actions_for_an_unseen_intersection_are_both_rejected():
    data = packet()
    data["vocabulary"]["facts"]["c"] = ["on", "off"]
    for c in data["cases"]:
        c["facts"]["c"] = {"value": "off"}
    for ident in ("e", "f"):
        data["cases"].append(
            {
                **data["cases"][0],
                "id": ident,
                "source": ident,
                "facts": {"a": {"value": "off"}, "c": {"value": "on"}},
                "expected": {"route": "cancel"},
            }
        )
    data["groups"].append({"field": "route", "ids": ["e", "f"]})
    result = check(
        data, proposal(), proposal(all_of={"c": "on"}, to="cancel", evidence_ids=["e", "f"])
    )
    assert [r["reason"] for r in result["trials"]] == ["conflict", "conflict"]
    assert not result["selected"]
