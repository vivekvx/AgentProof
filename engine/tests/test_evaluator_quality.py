"""Finite evaluator-quality populations stay separate from agent outcomes."""

import json

import pytest
from agentproof.benchmark import quality
from agentproof.benchmark.registry import reference


def manifest():
    return {
        "dataset": reference("benchmarks/support.v5.json"),
        "evaluator": reference("evaluators/support.v4.json"),
    }


def test_all_verdict_cells_and_denominators(tmp_path, monkeypatch):
    source = json.loads(quality.ASSET.read_text())
    source["records"] = [
        {
            "case_id": f"case-{expected}-{observed}",
            "expected": expected,
            "observed": observed,
        }
        for expected in quality.LABELS
        for observed in quality.LABELS
    ]
    source["excluded_case_ids"] = ["unsupported-environment"]
    path = tmp_path / "controls.json"
    path.write_text(json.dumps(source))
    monkeypatch.setattr(quality, "ASSET", path)
    result = quality.summarize_validation(manifest())
    assert all(
        value == 1
        for row in result["confusion_matrix"].values()
        for value in row.values()
    )
    assert result["evaluated_cases"] == 9
    assert result["population_cases"] == 10
    assert result["excluded_cases"] == 1
    assert result["exact_agreement"]["numerator"] == 3
    assert result["exact_agreement"]["denominator"] == 9
    assert (result["false_pass"]["numerator"], result["false_pass"]["denominator"]) == (
        2,
        6,
    )
    assert (result["false_fail"]["numerator"], result["false_fail"]["denominator"]) == (
        2,
        6,
    )
    assert (
        result["indeterminate_agreement"]["numerator"],
        result["indeterminate_agreement"]["denominator"],
    ) == (1, 3)
    assert result["unresolved_disagreements"] == 6


def test_empty_and_incompatible_validation_population(tmp_path, monkeypatch):
    source = json.loads(quality.ASSET.read_text())
    source["records"] = []
    path = tmp_path / "empty.json"
    path.write_text(json.dumps(source))
    monkeypatch.setattr(quality, "ASSET", path)
    result = quality.summarize_validation(manifest())
    assert result["exact_agreement"]["value"] is None
    assert result["false_pass"]["denominator"] == 0
    assert result["indeterminate_agreement"]["value"] is None
    wrong = manifest()
    wrong["dataset"]["version"] = 6
    assert quality.summarize_validation(wrong)["status"] == "UNAVAILABLE"
    wrong = manifest()
    wrong["evaluator"]["sha256"] = "0" * 64
    with pytest.raises(ValueError, match="reference mismatch"):
        quality.summarize_validation(wrong)
