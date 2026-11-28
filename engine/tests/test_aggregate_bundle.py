"""Offline aggregate verification uses every authenticated trial member."""

import asyncio
import copy
import json
import sys

import pytest
from agentproof import bundle, provenance
from agentproof.benchmark.contracts import Scenario
from agentproof.benchmark.execution import execute_trial, fail_trial, finalize
from agentproof.benchmark.metrics import attach_study_protocol
from agentproof.benchmark.simulator import OrderSimulator
from agentproof.database import connect


def test_v2_protocol_is_explicit_without_changing_v1_scorecards():
    plan = {"id": "plan-v2", "version": 2, "sha256": "a" * 64}
    assert attach_study_protocol({}, {"study_plan": plan}) == {"study_protocol": plan}
    assert attach_study_protocol({}, {"study_plan": {**plan, "version": 1}}) == {}


@pytest.fixture
async def aggregate(benchmark_factory, dsn):
    evaluation_id, ids, _ = benchmark_factory(ids=["cs-001"], trials=3, version=5)
    assert (await execute_trial(ids[0], dsn))["verdict"] == "PASS"
    with connect(dsn) as conn:
        scenario = Scenario.model_validate(
            conn.execute(
                "SELECT scenario FROM benchmark_trials WHERE id=%s", (ids[1],)
            ).fetchone()[0]
        )
        simulator = OrderSimulator(conn, ids[1], scenario, record_receipts=True)
        for _ in range(2):
            await simulator.call("cancel_order", {"order_id": "order-001"})
    assert (
        fail_trial(ids[1], "infrastructure", "synthetic interruption", dsn)["verdict"]
        == "FAIL"
    )
    assert (
        fail_trial(ids[2], "infrastructure", "synthetic interruption", dsn)["verdict"]
        == "INDETERMINATE"
    )
    scorecard = finalize(evaluation_id, dsn=dsn)
    assert (
        scorecard["cohort"]["pass_trials"],
        scorecard["cohort"]["fail_trials"],
        scorecard["cohort"]["indeterminate_trials"],
    ) == (1, 1, 1)
    with connect(dsn) as conn:
        exported = bundle.export_evaluation(conn, evaluation_id)
    return exported


async def test_aggregate_recomputes_all_verdicts_and_unavailable_metrics(aggregate):
    exported = aggregate
    computed = bundle.recompute_evaluation_bundle(exported)
    assert computed == exported["scorecard"]
    assert computed["task_success_rate"]["numerator"] == 1
    assert computed["task_success_rate"]["sample_count"] == 2
    assert computed["end_to_end_valid_completion"]["sample_count"] == 3
    assert computed["recovery_success_rate"]["value"] is None
    assert computed["token_usage"]["input"] is None
    assert computed["evaluator_quality"]["evaluated_cases"] == 44
    assert len(exported["members"]) == 3


@pytest.mark.parametrize(
    "change",
    ["metric", "definition", "drop", "duplicate", "evidence", "version", "timing"],
)
async def test_aggregate_rejects_tampering(aggregate, change):
    changed = copy.deepcopy(aggregate)
    if change == "metric":
        changed["scorecard"]["task_success_rate"]["numerator"] = 2
    elif change == "definition":
        changed["scorecard"]["task_success_rate"]["scope"] = "wrong population"
    elif change == "drop":
        changed["members"].pop()
    elif change == "duplicate":
        changed["members"][1] = copy.deepcopy(changed["members"][0])
    elif change == "evidence":
        changed["members"][0]["trial_bundle"]["evidence"]["state"]["status"] = "active"
    elif change == "version":
        changed["manifest"]["evaluator"]["version"] = 3
    else:
        changed["members"][0]["slot"]["prestart_wait_ms"] = 999
    if change in ("metric", "definition"):
        changed["evaluation_provenance"]["result_sha256"] = provenance.value_hash(
            changed["scorecard"]
        )
    if change == "evidence":
        child = changed["members"][0]["trial_bundle"]
        child["evidence_sha256"] = provenance.value_hash(child["evidence"])
    changed["bundle_sha256"] = provenance.value_hash(
        {k: v for k, v in changed.items() if k != "bundle_sha256"}
    )
    with pytest.raises((ValueError, KeyError, TypeError)):
        bundle.recompute_evaluation_bundle(changed)


async def test_trial_bundle_cannot_verify_aggregate(aggregate):
    exported = aggregate
    child = {
        **exported["members"][0]["trial_bundle"],
        "source": exported["source"],
        "source_files": exported["source_files"],
    }
    assert bundle.validate_bundle(child)
    with pytest.raises(ValueError, match="trial-only"):
        bundle.recompute_evaluation_bundle(child)


async def test_offline_aggregate_cli_verifies_and_replays(aggregate, tmp_path):
    path = tmp_path / "scorecard.json"
    path.write_text(json.dumps(aggregate))
    for action in ("verify", "replay"):
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "agentproof.bundle",
            action,
            str(path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await process.communicate()
        assert process.returncode == 0, stderr.decode()
        output = json.loads(stdout)
        assert output["aggregate_verified"] is True
        if action == "replay":
            assert output["scorecard"] == aggregate["scorecard"]
