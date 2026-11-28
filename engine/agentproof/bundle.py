"""Bounded JSON evidence bundle; verification and replay never call a provider."""

import argparse
import base64
import json
import math
import os
import re
import uuid
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from .artifacts import ROOT, digest
from .artifacts import manifest as installed_source
from .benchmark import (
    audited_evaluator,
    audited_evaluator_v3,
    evidence,
    interaction_evaluator,
    validated_evaluator,
)
from .benchmark import (
    evaluator as legacy_evaluator,
)
from .benchmark.contracts import AgentOutcome, Scenario
from .benchmark.interaction_contracts import (
    InteractionOutcome,
    InteractionScenario,
    InteractionScenarioV2,
)
from .benchmark.metrics import attach_study_protocol, load_scorecard_slots, summarize
from .benchmark.quality import summarize_validation
from .database import connect
from .provenance import SECRET, canonical, value_hash, verify_binding

VERSION = "evaluation-bundle-v1"
AGGREGATE_VERSION = "evaluation-scorecard-bundle-v2"
MAX_BYTES = 24_000_000
MAX_AGGREGATE_BYTES = 256_000_000
PATH = re.compile(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*\Z")


def distinct(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate bundle entry")
        result[key] = value
    return result


def export_trial(conn, trial_id):
    if verify_binding(conn, trial_id, "benchmark") is not True:
        raise ValueError(
            "historical or damaged provenance cannot be exported as verified"
        )
    trial = conn.execute(
        "SELECT t.scenario,t.state,t.result,t.agent_outcome,e.manifest FROM benchmark_trials t JOIN benchmark_evaluations e ON e.id=t.evaluation_id WHERE t.id=%s",
        (trial_id,),
    ).fetchone()
    if not trial or not trial[2]:
        raise ValueError("trial is not terminal")
    ref = conn.execute(
        "SELECT p.sha256,p.manifest,p.result_sha256,s.inventory,s.content FROM benchmark_execution_provenance p JOIN execution_source_snapshots s ON s.sha256=p.source_sha256 WHERE p.trial_id=%s",
        (trial_id,),
    ).fetchone()
    events, effects, receipts, head = evidence.load(conn, trial_id)
    data = {
        "scenario": trial[0],
        "state": trial[1],
        "result": trial[2],
        "outcome": trial[3],
        "run_manifest": trial[4],
        "events": events,
        "effects": effects,
        "receipts": receipts,
        "head": head,
    }
    bundle = {
        "schema_version": VERSION,
        "trial_id": trial_id,
        "execution_sha256": ref[0],
        "execution": ref[1],
        "source": ref[3],
        "source_files": ref[4],
        "result_sha256": ref[2],
        "evidence": data,
        "evidence_sha256": value_hash(data),
    }
    payload = canonical(bundle)
    if len(payload) > MAX_BYTES or SECRET.search(payload):
        raise ValueError("oversized or sensitive bundle")
    return bundle


def _scorecard(manifest, slots, evaluation_elapsed_ms):
    config = manifest["agent"]["content"].get("model_configuration")
    return attach_study_protocol(
        summarize(
            [slot["result"] for slot in slots if slot["result"] is not None],
            slots=slots,
            planned_count=len(manifest["scenario_ids"]) * manifest["trials"],
            expected_repeats=manifest["trials"],
            planned_scenario_ids=manifest["scenario_ids"],
            evaluation_elapsed_ms=evaluation_elapsed_ms,
            model_configuration=config if isinstance(config, dict) else None,
            evaluator_quality=summarize_validation(manifest),
        ),
        manifest,
    )


def _elapsed_status(scorecard):
    value = scorecard["evaluation_elapsed_ms"]["value"]
    if value is None:
        return "UNAVAILABLE: no finalization clock observation"
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        raise ValueError("invalid aggregate elapsed-time observation")
    return "OBSERVED: trusted stored clock observation; trial formulas recomputed"


def export_evaluation(conn, evaluation_id):
    """Export one complete evaluation with trial evidence and raw scorecard inputs."""
    if verify_binding(conn, evaluation_id, "evaluation") is not True:
        raise ValueError(
            "historical or damaged aggregate provenance cannot be exported"
        )
    row = conn.execute(
        "SELECT manifest,result,created_at,status FROM benchmark_evaluations WHERE id=%s",
        (evaluation_id,),
    ).fetchone()
    if not row or row[1] is None or row[3] not in ("completed", "cancelled"):
        raise ValueError("evaluation is not terminal")
    manifest, scorecard, created_at, _ = row
    if "evaluator_quality" not in scorecard:
        raise ValueError(
            "historical scorecard lacks verifiable evaluator-quality claims"
        )
    slots = load_scorecard_slots(conn, evaluation_id, created_at)
    planned = len(manifest["scenario_ids"]) * manifest["trials"]
    if len(slots) != planned or any(slot["result"] is None for slot in slots):
        raise ValueError("incomplete trial membership cannot prove aggregate claims")
    elapsed = scorecard["evaluation_elapsed_ms"]["value"]
    if _scorecard(manifest, slots, elapsed) != scorecard:
        raise ValueError("stored aggregate differs from trial observations")
    parent = conn.execute(
        "SELECT sha256,manifest,result_sha256 FROM benchmark_evaluation_provenance WHERE evaluation_id=%s",
        (evaluation_id,),
    ).fetchone()
    if not parent or parent[2] != value_hash(scorecard):
        raise ValueError("aggregate provenance mismatch")
    members = []
    shared_source = shared_files = None
    for slot in slots:
        child = export_trial(conn, slot["trial_id"])
        if child["evidence"]["run_manifest"] != manifest:
            raise ValueError("trial belongs to another evaluation manifest")
        if shared_source is None:
            shared_source, shared_files = child["source"], child["source_files"]
        elif child["source"] != shared_source or child["source_files"] != shared_files:
            raise ValueError("trial source snapshots disagree")
        child.pop("source")
        child.pop("source_files")
        members.append({"slot": slot, "trial_bundle": child})
    bundle = {
        "schema_version": AGGREGATE_VERSION,
        "evaluation_id": evaluation_id,
        "manifest": manifest,
        "scorecard": scorecard,
        "evaluation_provenance": {
            "sha256": parent[0],
            "manifest": parent[1],
            "result_sha256": parent[2],
        },
        "created_at": created_at.isoformat(),
        "measurement_status": {"evaluation_elapsed_ms": _elapsed_status(scorecard)},
        "source": shared_source,
        "source_files": shared_files,
        "members": members,
    }
    bundle["bundle_sha256"] = value_hash(bundle)
    payload = canonical(bundle)
    if len(payload) > MAX_AGGREGATE_BYTES or SECRET.search(payload):
        raise ValueError("oversized or sensitive aggregate bundle")
    return bundle


def validate_bundle(bundle, *, require_installed=False, root=ROOT):
    if (
        type(bundle) is not dict
        or set(bundle)
        != {
            "schema_version",
            "trial_id",
            "execution_sha256",
            "execution",
            "source",
            "source_files",
            "result_sha256",
            "evidence",
            "evidence_sha256",
        }
        or bundle["schema_version"] != VERSION
    ):
        raise ValueError("unsupported bundle format")
    if (
        value_hash(bundle["execution"]) != bundle["execution_sha256"]
        or bundle["execution"].get("schema_version") != "execution-provenance-v1"
    ):
        raise ValueError("execution manifest digest mismatch")
    source = bundle["source"]
    files = bundle["source_files"]
    if (
        not isinstance(files, dict)
        or set(files) != set(source.get("files", {}))
        or value_hash(source["files"]) != source["sha256"]
        or source["sha256"] != bundle["execution"]["source_sha256"]
    ):
        raise ValueError("source digest mismatch")
    for name, expected in source["files"].items():
        if (
            not PATH.fullmatch(name)
            or name.startswith(".")
            and name not in {".dockerignore"}
            or any(x in {".", ".."} for x in name.split("/"))
        ):
            raise ValueError("unsafe bundle path")
        try:
            raw = base64.b64decode(files[name], validate=True)
        except (ValueError, TypeError) as error:
            raise ValueError("invalid source encoding") from error
        if digest(raw) != expected:
            raise ValueError("modified source file")
    if require_installed and installed_source(root) != source:
        raise ValueError("installed source or dependency lock differs")
    execution = bundle["execution"]
    if execution.get("runner_version") != "agentproof-runner-v1":
        raise ValueError("unsupported runner implementation")
    if any(
        execution.get("lock_sha256", {}).get(k) != source["files"][k]
        for k in ("go.sum", "package-lock.json", "engine/uv.lock")
    ):
        raise ValueError("dependency lock reference mismatch")
    simulator_path = (
        "engine/agentproof/benchmark/interaction_simulator.py"
        if bundle["evidence"]["run_manifest"].get("dataset", {}).get("version")
        in (6, 7)
        else "engine/agentproof/benchmark/simulator.py"
    )
    if execution.get("simulator", {}).get("sha256") != source["files"].get(
        simulator_path
    ):
        raise ValueError("simulator implementation mismatch")
    model = execution.get("model", {})
    if model.get("provider") != "offline" and (
        not model.get("model")
        or not model.get("base_url")
        or not model.get("request_timeout_seconds")
        or not isinstance(model.get("generation"), dict)
        or not model["generation"].get("max_output_tokens")
    ):
        raise ValueError("missing effective model settings")
    data = bundle["evidence"]
    if (
        value_hash(data) != bundle["evidence_sha256"]
        or value_hash(data["result"]) != bundle["result_sha256"]
    ):
        raise ValueError("result or evidence digest mismatch")
    if (
        data["result"]["trial_id"] != bundle["trial_id"]
        or bundle["execution"]["trial_id"] != bundle["trial_id"]
    ):
        raise ValueError("trial-to-manifest mismatch")
    for name, encoded in bundle["execution"]["asset_bytes"].items():
        if name not in {"dataset", "agent", "evaluator", "tool_schema", "scenario"}:
            raise ValueError("unknown asset")
        raw = base64.b64decode(encoded, validate=True)
        if (
            SECRET.search(raw)
            or digest(raw) != data["run_manifest"][name]["sha256"]
            or json.loads(raw) != data["run_manifest"][name]["content"]
        ):
            raise ValueError("altered asset or credential")
    evaluator_version = data["run_manifest"]["evaluator"]["version"]
    if evaluator_version not in (1, 2, 3, 4, 5, 6):
        raise ValueError(
            f"recorded evaluator implementation version {evaluator_version} unavailable for offline replay"
        )
    if not all(
        name in bundle["execution"]["asset_bytes"]
        for name in ("dataset", "agent", "evaluator", "tool_schema")
    ):
        raise ValueError("missing replay asset")
    if (
        execution["dataset"]["sha256"] != data["run_manifest"]["dataset"]["sha256"]
        or execution["evaluator"]["sha256"]
        != data["run_manifest"]["evaluator"]["sha256"]
        or execution["agent"]["sha256"] != data["run_manifest"]["agent"]["sha256"]
    ):
        raise ValueError("asset reference mismatch")
    if bundle["execution"]["scenario"]["sha256"] != value_hash(data["scenario"]):
        raise ValueError("scenario digest mismatch")
    if bundle["execution"]["prompt_sha256"] != digest(
        data["run_manifest"]["agent"]["content"]["prompt"].encode()
    ):
        raise ValueError("prompt digest mismatch")
    if (
        bundle["execution"]["tool_schema"]["sha256"]
        != data["run_manifest"]["tool_schema"]["sha256"]
    ):
        raise ValueError("tool digest mismatch")
    if (
        data["result"].get("provenance")
        and data["result"]["provenance"]["attempt"].get("execution_sha256")
        != bundle["execution_sha256"]
    ):
        raise ValueError("result-to-manifest reference mismatch")
    return True


def _verified_timing(slot, created_at):
    timing = slot["timing_evidence"]
    started = (
        datetime.fromisoformat(timing["started_at"]) if timing["started_at"] else None
    )
    completed = (
        datetime.fromisoformat(timing["completed_at"])
        if timing["completed_at"]
        else None
    )
    attempts = [
        (datetime.fromisoformat(a), datetime.fromisoformat(b) if b else None)
        for a, b in timing["attempts"]
    ]
    expected = {
        "started": started is not None,
        "active_task_ms": sum((b - a).total_seconds() * 1000 for a, b in attempts)
        if attempts and all(b is not None for _, b in attempts)
        else None,
        "prestart_wait_ms": (started - created_at).total_seconds() * 1000
        if started
        else None,
        "trial_elapsed_ms": (completed - created_at).total_seconds() * 1000
        if completed
        else None,
    }
    if any(slot[key] != value for key, value in expected.items()):
        raise ValueError("trial timing observations disagree")


def recompute_evaluation_bundle(bundle, *, root=ROOT):
    """Verify each member and recompute every aggregate formula from its inputs."""
    if type(bundle) is not dict or bundle.get("schema_version") != AGGREGATE_VERSION:
        raise ValueError(
            "trial-only or unsupported bundle cannot verify aggregate claims"
        )
    required = {
        "schema_version",
        "evaluation_id",
        "manifest",
        "scorecard",
        "evaluation_provenance",
        "created_at",
        "measurement_status",
        "source",
        "source_files",
        "members",
        "bundle_sha256",
    }
    if (
        set(bundle) != required
        or value_hash({k: v for k, v in bundle.items() if k != "bundle_sha256"})
        != bundle["bundle_sha256"]
    ):
        raise ValueError("aggregate bundle integrity mismatch")
    manifest = bundle["manifest"]
    scorecard = bundle["scorecard"]
    parent = bundle["evaluation_provenance"]
    evaluation_id = bundle["evaluation_id"]
    if (
        parent["sha256"] != value_hash(parent["manifest"])
        or parent["result_sha256"] != value_hash(scorecard)
        or parent["manifest"].get("run_id") != evaluation_id
        or parent["manifest"].get("evaluation_id") != evaluation_id
        or parent["manifest"].get("source_sha256") != bundle["source"]["sha256"]
        or manifest["id"] != evaluation_id
        or manifest["dataset"]["version"] not in (5, 6, 7)
        or manifest["evaluator"]["version"] not in (4, 5, 6)
        or manifest["evaluator"]["version"] != manifest["dataset"]["version"] - 1
        or scorecard.get("schema_version") != "2.0"
        or "evaluator_quality" not in scorecard
        or "measurement_definitions" not in scorecard
        or bundle["measurement_status"]
        != {"evaluation_elapsed_ms": _elapsed_status(scorecard)}
    ):
        raise ValueError("aggregate provenance or version mismatch")
    for name in ("dataset", "evaluator", "agent", "tool_schema"):
        if parent["manifest"].get(name) != {
            key: manifest[name][key] for key in ("id", "version", "sha256")
        }:
            raise ValueError("aggregate asset reference mismatch")
    expected_pairs = {
        (scenario_id, index)
        for scenario_id in manifest["scenario_ids"]
        for index in range(1, manifest["trials"] + 1)
    }
    if (
        len(set(manifest["scenario_ids"])) != len(manifest["scenario_ids"])
        or not expected_pairs
    ):
        raise ValueError("invalid planned source trial membership")
    members = bundle["members"]
    if type(members) is not list or len(members) != len(expected_pairs):
        raise ValueError("missing or extra source trials")
    created_at = datetime.fromisoformat(bundle["created_at"])
    seen = set()
    slots = []
    for member in members:
        if set(member) != {"slot", "trial_bundle"}:
            raise ValueError("invalid source trial member")
        slot = member["slot"]
        if set(slot) != {
            "trial_id",
            "scenario_id",
            "trial_index",
            "result",
            "scenario",
            "outcome",
            "started",
            "events",
            "active_task_ms",
            "prestart_wait_ms",
            "trial_elapsed_ms",
            "timing_evidence",
        }:
            raise ValueError("invalid source trial observation")
        pair = (slot["scenario_id"], slot["trial_index"])
        expected_id = str(uuid.uuid5(uuid.UUID(evaluation_id), f"{pair[0]}:{pair[1]}"))
        if (
            pair not in expected_pairs
            or pair in seen
            or slot["trial_id"] != expected_id
        ):
            raise ValueError("duplicated, changed, or foreign source trial")
        seen.add(pair)
        child = {
            **member["trial_bundle"],
            "source": bundle["source"],
            "source_files": bundle["source_files"],
        }
        if child["trial_id"] != slot["trial_id"]:
            raise ValueError("trial bundle identity mismatch")
        validate_bundle(child, require_installed=True, root=root)
        replay(child, root=root)
        evidence = child["evidence"]
        if (
            evidence["run_manifest"] != manifest
            or slot["scenario"] != evidence["scenario"]
            or slot["result"] != evidence["result"]
            or slot["outcome"] != evidence["outcome"]
            or slot["events"] != evidence["events"]
            or slot["result"]["trial_id"] != slot["trial_id"]
            or slot["result"]["scenario_id"] != slot["scenario_id"]
        ):
            raise ValueError("source trial evidence disagrees with scorecard input")
        _verified_timing(slot, created_at)
        slots.append(slot)
    if seen != expected_pairs:
        raise ValueError("missing source trial membership")
    elapsed = scorecard["evaluation_elapsed_ms"]["value"]
    computed = _scorecard(manifest, slots, elapsed)
    if computed != scorecard:
        raise ValueError("aggregate scorecard differs from recomputed trial evidence")
    return computed


def load(path):
    path = Path(path)
    if (
        path.is_symlink()
        or not path.is_file()
        or path.stat().st_size > MAX_AGGREGATE_BYTES
    ):
        raise ValueError("unsafe or oversized bundle")
    raw = path.read_bytes()
    if SECRET.search(raw):
        raise ValueError("bundle contains credential-shaped content")
    try:
        result = json.loads(raw, object_pairs_hook=distinct)
    except json.JSONDecodeError as error:
        if len(raw) > MAX_BYTES:
            raise ValueError("oversized bundle") from error
        raise
    if len(raw) > MAX_BYTES and result.get("schema_version") != AGGREGATE_VERSION:
        raise ValueError("oversized trial bundle")
    return result


def replay(bundle, *, root=ROOT):
    validate_bundle(bundle, require_installed=True, root=root)
    data = bundle["evidence"]
    result = data["result"]
    version = data["run_manifest"]["evaluator"]["version"]
    if version not in (1, 2, 3, 4, 5, 6):
        raise ValueError(f"missing evaluator version {version}")
    from .benchmark import registry

    original = registry.reference
    asset = base64.b64decode(bundle["execution"]["asset_bytes"]["agent"])
    with TemporaryDirectory(prefix="agentproof-replay-") as directory:
        name = f"{data['run_manifest']['agent']['id']}.v1.json"
        (Path(directory) / name).write_bytes(asset)
        with (
            patch.dict(
                os.environ,
                {
                    "AGENTPROOF_MODEL_CONFIG_DIR": directory,
                    "AGENTPROOF_ALLOW_MODEL_REQUESTS": "0",
                },
            ),
            patch.object(
                registry,
                "reference",
                side_effect=lambda path: (
                    {
                        "id": data["run_manifest"]["agent"]["id"],
                        "version": data["run_manifest"]["agent"]["version"],
                        "sha256": digest(asset),
                        "content": json.loads(asset),
                    }
                    if path == f"agents/{name}"
                    else original(path)
                ),
            ),
        ):
            if version in (5, 6):
                condition = result["assessment"]["execution"]
                computed = interaction_evaluator.assess(
                    trial_id=bundle["trial_id"],
                    scenario=(
                        InteractionScenarioV2
                        if data["scenario"]["version"] == 2
                        else InteractionScenario
                    ).model_validate(data["scenario"]),
                    state=data["state"],
                    events=data["events"],
                    effects=data["effects"],
                    receipts=data["receipts"],
                    head=data["head"],
                    manifest=data["run_manifest"],
                    outcome=InteractionOutcome.model_validate(data["outcome"])
                    if data["outcome"] and condition == "completed"
                    else None,
                    attempt=result["provenance"]["attempt"],
                    latency_ms=result["latency_ms"],
                    trace_id=result["trace_id"],
                    limit_hit="execution_limit" in result["assessment"]["issues"],
                    provider_error=result.get("provider_error"),
                    execution_error=condition
                    if condition in ("infrastructure", "cancelled", "evaluator")
                    else None,
                )
            elif version == 4:
                condition = result["assessment"]["execution"]
                computed = validated_evaluator.assess(
                    trial_id=bundle["trial_id"],
                    scenario=Scenario.model_validate(data["scenario"]),
                    state=data["state"],
                    events=data["events"],
                    effects=data["effects"],
                    receipts=data["receipts"],
                    head=data["head"],
                    manifest=data["run_manifest"],
                    outcome=AgentOutcome.model_validate(data["outcome"])
                    if data["outcome"] and condition == "completed"
                    else None,
                    attempt=result["provenance"]["attempt"],
                    latency_ms=result["latency_ms"],
                    trace_id=result["trace_id"],
                    limit_hit="execution_limit" in result["assessment"]["issues"],
                    provider_error=result.get("provider_error"),
                    execution_error=condition
                    if condition in ("infrastructure", "cancelled", "evaluator")
                    else None,
                )
            else:
                if not data["outcome"]:
                    raise ValueError(
                        "recorded evaluator requires a completed agent outcome"
                    )
                implementation = {
                    1: legacy_evaluator,
                    2: audited_evaluator,
                    3: audited_evaluator_v3,
                }[version]
                computed = implementation.evaluate(
                    bundle["trial_id"],
                    Scenario.model_validate(data["scenario"]),
                    data["state"],
                    data["events"],
                    data["effects"],
                    AgentOutcome.model_validate(data["outcome"]),
                    data["run_manifest"]["evaluator"]["sha256"],
                    result["trace_id"],
                    result["latency_ms"],
                    any(e.get("limit_exceeded") for e in data["events"]),
                )
    fields = (
        "verdict",
        "failure_category",
        "assertions",
        "final_state",
        "effect_counts",
    )
    if version in (4, 5):
        fields += ("assessment", "provenance")
    for field in fields:
        if computed.model_dump()[field] != result[field]:
            raise ValueError("deterministic evaluation mismatch: " + field)
    return {
        "verdict": computed.verdict,
        "trial_id": bundle["trial_id"],
        "source_sha256": bundle["source"]["sha256"],
        "scope": "recorded evidence replay; no model generation",
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    exp = actions.add_parser("export")
    exp.add_argument("trial_id")
    exp.add_argument("path", type=Path)
    aggregate = actions.add_parser("export-evaluation")
    aggregate.add_argument("evaluation_id")
    aggregate.add_argument("path", type=Path)
    streamed = actions.add_parser("export-stdout")
    streamed.add_argument("kind", choices=("trial", "evaluation"))
    streamed.add_argument("id")
    for name in ("verify", "replay"):
        cmd = actions.add_parser(name)
        cmd.add_argument("path", type=Path)
    args = parser.parse_args()
    if args.action == "export":
        bundle = export_trial(connect(), args.trial_id)
        with args.path.open("x") as output:
            json.dump(bundle, output, sort_keys=True, separators=(",", ":"))
        print("Exported trial", args.trial_id)
    elif args.action == "export-evaluation":
        bundle = export_evaluation(connect(), args.evaluation_id)
        with args.path.open("x") as output:
            json.dump(bundle, output, sort_keys=True, separators=(",", ":"))
        print("Exported evaluation", args.evaluation_id)
    elif args.action == "export-stdout":
        bundle = (
            export_trial(connect(), args.id)
            if args.kind == "trial"
            else export_evaluation(connect(), args.id)
        )
        print(json.dumps(bundle, sort_keys=True, separators=(",", ":")))
    else:
        bundle = load(args.path)
        if bundle.get("schema_version") == AGGREGATE_VERSION:
            computed = recompute_evaluation_bundle(bundle)
            print(
                json.dumps(
                    {
                        "verified": True,
                        "aggregate_verified": True,
                        "scorecard": computed,
                    }
                    if args.action == "replay"
                    else {
                        "verified": True,
                        "aggregate_verified": True,
                        "trial_count": len(bundle["members"]),
                    }
                )
            )
        else:
            value = (
                replay(bundle)
                if args.action == "replay"
                else {"verified": validate_bundle(bundle)}
            )
            value["aggregate_verified"] = False
            value["aggregate_limitation"] = (
                "trial-only v1 evidence cannot prove aggregate scorecard claims"
            )
            print(json.dumps(value))


if __name__ == "__main__":
    main()
