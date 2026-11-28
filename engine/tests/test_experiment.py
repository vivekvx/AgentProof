"""Pre-spend matched experiment gates; no model calls or credentials."""

import copy
import hashlib
import json
import random
from pathlib import Path

import pytest
from agentproof.benchmark.experiment import (
    PLAN_V2_PATH,
    analyze,
    cluster_interval,
    load_plan,
    verify_plan,
)


def test_v2_plan_pins_eight_slots_and_rejects_changed_bounds():
    plan = load_plan(PLAN_V2_PATH)
    assert verify_plan(plan) == {"planned_slots": 8, "profile_bytes_checked": False}
    assert plan["scenario_ids"] == load_plan()["scenario_ids"]
    assert [p["model"] for p in plan["profiles"]] == [
        p["model"] for p in load_plan()["profiles"]
    ]
    for section, field, value in (
        ("effective_settings", "max_completion_tokens", 1024),
        ("per_trial_limits", "max_tokens", 64000),
        ("study_ceiling", "max_wall_seconds", 180),
        ("request_bound", "max_reserved_tokens", 8001),
    ):
        changed = copy.deepcopy(plan)
        changed[section][field] = value
        with pytest.raises(ValueError):
            verify_plan(changed)


def test_v2_review_proposal_preserves_pinned_coverage_without_activation():
    original = Path("packages/contracts/experiments/groq-gpt-oss-matched.v1.json")
    candidate = Path(
        "packages/contracts/experiments/groq-gpt-oss-matched.v2.proposal.json"
    )
    v1 = load_plan()
    v2 = json.loads(candidate.read_text())
    assert (
        hashlib.sha256(original.read_bytes()).hexdigest() == v2["original_plan_sha256"]
    )
    assert v2["status"] == "owner-review-only-not-executable"
    assert v2["version"] == 2
    with pytest.raises(ValueError, match="unsupported experiment plan"):
        verify_plan(v2)
    assert v1["study_ceiling"]["planned_slots"] == 8
    assert (
        len(v1["scenario_ids"]) * v1["trials_per_scenario"] * len(v1["profiles"]) == 8
    )
    limits = v2["proposed_limits"]
    assert limits["max_completion_tokens_per_request"] == 512
    assert 3310 + 1764 + 2048 + limits["max_completion_tokens_per_request"] == 7634
    projection = v2["context_projection"]
    assert projection["first_request_message_bytes"] == 1319
    assert projection["first_request_tool_schema_bytes"] == 1764
    assert projection["first_request_reserved_tokens"] == 5643
    assert (
        projection["first_request_message_bytes"]
        + projection["first_request_tool_schema_bytes"]
        + 2048
        + limits["max_completion_tokens_per_request"]
        == projection["first_request_reserved_tokens"]
    )
    assert (
        limits["max_serialized_input_bytes_per_request"]
        + 2048
        + limits["max_completion_tokens_per_request"]
        == limits["max_reserved_tokens_per_request"]
    )
    assert limits["max_reserved_tokens_per_request"] == 8000
    assert limits["max_tokens_per_study"] == 8 * limits["max_tokens_per_trial"]
    assert limits["max_tokens_per_study"] <= 200000
    assert limits["max_requests_per_study"] == 8 * limits["max_requests_per_trial"]


def test_published_plan_pins_assets_profiles_and_ceilings(tmp_path):
    plan = load_plan()
    assert verify_plan(plan) == {"planned_slots": 8, "profile_bytes_checked": False}
    changed = copy.deepcopy(plan)
    changed["dataset"]["sha256"] = "0" * 64
    with pytest.raises(ValueError, match="dataset reference"):
        verify_plan(changed)
    changed = copy.deepcopy(plan)
    changed["evaluator"]["version"] = "support-evaluator-v5"
    with pytest.raises(ValueError, match="unsupported experiment plan"):
        verify_plan(changed)
    changed = copy.deepcopy(plan)
    changed["scenario_sha256"]["cs-001"] = "0" * 64
    with pytest.raises(ValueError, match="scenario fixture"):
        verify_plan(changed)
    changed = copy.deepcopy(plan)
    changed["study_ceiling"]["max_requests"] -= 1
    with pytest.raises(ValueError, match="study ceiling"):
        verify_plan(changed)
    changed = copy.deepcopy(plan)
    changed["effective_settings"]["temperature"] = 0
    with pytest.raises(ValueError, match="ineffective"):
        verify_plan(changed)
    with pytest.raises(FileNotFoundError):
        verify_plan(plan, profile_dir=tmp_path)


def test_pairs_keep_missing_and_indeterminate_slots():
    plan = load_plan()
    baseline = {
        (scenario, trial): "PASS"
        for scenario in plan["scenario_ids"]
        for trial in (1, 2)
    }
    candidate = dict(baseline)
    candidate[("cs-001", 1)] = "FAIL"
    result = analyze(plan, baseline, candidate)
    assert result["planned_pairs"] == 4
    assert result["complete_pairs"] == 4
    assert result["complete_scenarios"] == 2
    assert result["decision"] == "descriptive_only"
    assert result["cluster_interval"] is not None
    assert result["fixed_seed_guarantees_provider_repeatability"] is False
    del candidate[("cs-001", 2)]
    candidate[("cs-016", 2)] = "INDETERMINATE"
    result = analyze(plan, baseline, candidate)
    assert (
        result["complete_pairs"],
        result["missing_pairs"],
        result["indeterminate_pairs"],
    ) == (2, 1, 1)
    assert result["paired_delta"] is None
    assert result["cluster_interval"] is None


def test_tiny_all_success_cannot_claim_certainty():
    plan = load_plan()
    values = {
        (scenario, trial): "PASS"
        for scenario in plan["scenario_ids"]
        for trial in (1, 2)
    }
    result = analyze(plan, values, values)
    assert result["paired_delta"] == 0
    assert result["cluster_interval"] == [-1.0, 1.0]
    assert result["decision"] == "descriptive_only"


@pytest.mark.parametrize("prevalence", [0.02, 0.3])
def test_cluster_interval_coverage_with_correlated_repeats_and_rare_events(prevalence):
    rng = random.Random(17)
    covered = 0
    for _ in range(1000):
        # Repeats within each scenario share one outcome. Only clusters count as samples.
        clusters = [int(rng.random() < prevalence) for _ in range(32)]
        low, high = cluster_interval(clusters, confidence=0.95, low=0, high=1)
        covered += low <= prevalence <= high
    assert covered >= 950
