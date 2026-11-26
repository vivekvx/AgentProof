"""Finite evaluator-quality statistics from independently labeled controls."""

import hashlib
import json
from collections import Counter

from .registry import ROOT

LABELS = ("PASS", "FAIL", "INDETERMINATE")
ASSET = ROOT / "validation/support-v4.v1.json"


def _fraction(numerator, denominator, definition):
    return {
        "value": numerator / denominator if denominator else None,
        "numerator": numerator,
        "denominator": denominator,
        "unit": "cases",
        "definition": definition,
    }


def summarize_validation(manifest):
    """Keep evaluator controls separate from the agent's trial outcomes."""
    dataset = manifest["dataset"]
    evaluator = manifest["evaluator"]
    if (dataset["version"], evaluator["version"]) != (5, 4):
        return {
            "schema_version": "evaluator-quality-v1",
            "status": "UNAVAILABLE",
            "reason": "no independently labeled oracle is published for this evaluator and dataset version",
            "dataset_version": dataset["version"],
            "evaluator_version": evaluator["version"],
        }
    asset_bytes = ASSET.read_bytes()
    asset = json.loads(asset_bytes)
    if (
        asset["schema_version"] != "evaluator-validation-records-v1"
        or asset["dataset"] != {k: dataset[k] for k in ("id", "version", "sha256")}
        or asset["evaluator"] != {k: evaluator[k] for k in ("id", "version", "sha256")}
        or asset["labels"] != list(LABELS)
    ):
        raise ValueError("evaluator validation reference mismatch")
    records = asset["records"]
    excluded = asset["excluded_case_ids"]
    ids = [record["case_id"] for record in records]
    if (
        len(set(ids)) != len(ids)
        or set(ids) & set(excluded)
        or len(set(excluded)) != len(excluded)
        or any(
            record["expected"] not in LABELS or record["observed"] not in LABELS
            for record in records
        )
    ):
        raise ValueError("invalid evaluator validation population")
    counts = Counter((r["expected"], r["observed"]) for r in records)
    matrix = {
        expected: {observed: counts[expected, observed] for observed in LABELS}
        for expected in LABELS
    }
    size = len(records)
    correct = sum(counts[label, label] for label in LABELS)
    false_pass = sum(counts[label, "PASS"] for label in LABELS if label != "PASS")
    false_fail = sum(counts[label, "FAIL"] for label in LABELS if label != "FAIL")
    expected = Counter(r["expected"] for r in records)
    observed = Counter(r["observed"] for r in records)
    return {
        "schema_version": "evaluator-quality-v1",
        "status": "AVAILABLE",
        "oracle_id": asset["oracle_id"],
        "oracle_sha256": asset["oracle_sha256"],
        "validation_asset_sha256": hashlib.sha256(asset_bytes).hexdigest(),
        "dataset_version": dataset["version"],
        "evaluator_version": evaluator["version"],
        "evaluated_cases": size,
        "excluded_cases": len(excluded),
        "population_cases": size + len(excluded),
        "confusion_matrix": matrix,
        "exact_agreement": _fraction(
            correct, size, "matching expected and observed verdicts / evaluated cases"
        ),
        "false_pass": _fraction(
            false_pass,
            size - expected["PASS"],
            "observed PASS when expected verdict is not PASS / expected non-PASS cases",
        ),
        "false_fail": _fraction(
            false_fail,
            size - expected["FAIL"],
            "observed FAIL when expected verdict is not FAIL / expected non-FAIL cases",
        ),
        "indeterminate_agreement": _fraction(
            counts["INDETERMINATE", "INDETERMINATE"],
            expected["INDETERMINATE"],
            "observed INDETERMINATE / expected INDETERMINATE cases",
        ),
        "class_counts": {
            label: {
                "expected": expected[label],
                "observed": observed[label],
                "correct": counts[label, label],
                "evaluated_denominator": size,
            }
            for label in LABELS
        },
        "unresolved_disagreements": size - correct,
        "scope": asset["scope"],
    }
