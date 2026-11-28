import hashlib
import json
import os
from pathlib import Path

from .contracts import (
    Dataset,
    EvaluationManifest,
    StudyEvaluationManifest,
    parse_agent_configuration,
)
from .interaction_contracts import (
    InteractionAgentConfiguration,
    InteractionDataset,
    InteractionDatasetV7,
    InteractionManifest,
)

ROOT = Path(__file__).resolve().parents[3] / "packages/contracts"


def reference(path):
    candidate = ROOT / path
    if path.startswith("agents/") and not candidate.exists():
        directory = os.environ.get("AGENTPROOF_MODEL_CONFIG_DIR")
        if not directory:
            raise ValueError("model configuration directory is not set")
        candidate = Path(directory) / Path(path).name
    data = candidate.read_bytes()
    content = json.loads(data)
    return {
        "id": content["id"],
        "version": content["version"],
        "sha256": hashlib.sha256(data).hexdigest(),
        "content": content,
    }


def dataset(version=5):
    model = (
        InteractionDatasetV7
        if version == 7
        else InteractionDataset
        if version == 6
        else Dataset
    )
    return model.model_validate(
        reference(f"benchmarks/support.v{version}.json")["content"]
    )


def agent(agent_id):
    if not __import__("re").fullmatch(r"[a-z][a-z0-9-]{1,63}", agent_id):
        raise ValueError("unknown agent configuration")
    return parse_agent_configuration(reference(f"agents/{agent_id}.v1.json")["content"])


def validate_snapshot(manifest):
    if manifest.get("schema_version") == "5.0":
        StudyEvaluationManifest.model_validate(manifest)
        plan = manifest["study_plan"]
        content = plan["content"]
        if (
            content.get("schema_version") == "experiment-plan-v2"
            and content.get("id") != "agentproof-mocked-t11-v2"
        ):
            from .experiment import verify_plan

            verify_plan(content)
        if (
            plan["id"] != content.get("id")
            or plan["version"] != content.get("version")
            or content.get("schema_version")
            not in {"experiment-plan-v1", "experiment-plan-v2"}
            or manifest["dataset"]["sha256"] != content.get("dataset", {}).get("sha256")
            or manifest["evaluator"]["sha256"]
            != content.get("evaluator", {}).get("sha256")
            or manifest["tool_schema"]["sha256"]
            != content.get("tool_schema", {}).get("sha256")
            or not any(
                p.get("id") == manifest["agent"]["id"]
                and p.get("sha256") == manifest["agent"]["sha256"]
                for p in content.get("profiles", [])
            )
            or manifest["scenario_ids"] != content.get("scenario_ids")
            or manifest["trials"] != content.get("trials_per_scenario")
            or manifest["split"] != content.get("split")
        ):
            raise ValueError("study manifest differs from frozen plan")
        original = dict(manifest)
        original.pop("study_id")
        original.pop("study_plan")
        original["schema_version"] = "2.0"
        validate_snapshot(original)
        return
    if manifest.get("dataset", {}).get("version") in (6, 7):
        version = manifest["dataset"]["version"]
        InteractionManifest.model_validate(manifest)
        if manifest["dataset"]["id"] != "customer-support":
            raise ValueError("unsupported dataset identity")
        for key, path in [
            ("dataset", f"benchmarks/support.v{version}.json"),
            ("agent", "agents/support-interaction-safe.v1.json"),
            ("evaluator", f"evaluators/support.v{version - 1}.json"),
            ("tool_schema", "tools/support-tools.v2.json"),
        ]:
            if manifest[key] != reference(path):
                raise ValueError("unsupported immutable interaction reference")
        (InteractionDatasetV7 if version == 7 else InteractionDataset).model_validate(
            manifest["dataset"]["content"]
        )
        InteractionAgentConfiguration.model_validate(manifest["agent"]["content"])
        return
    EvaluationManifest.model_validate(manifest)
    agent(manifest["agent"]["id"])
    if manifest["dataset"]["version"] not in {1, 2, 3, 4, 5}:
        raise ValueError("unsupported dataset version")
    for key, path in [
        ("dataset", f"benchmarks/support.v{manifest['dataset']['version']}.json"),
        ("agent", f"agents/{manifest['agent']['id']}.v1.json"),
        (
            "evaluator",
            f"evaluators/support.v{max(1, manifest['dataset']['version'] - 1)}.json",
        ),
        ("tool_schema", "tools/support-tools.v1.json"),
    ]:
        if manifest[key] != reference(path):
            raise ValueError("unsupported immutable benchmark reference")
    Dataset.model_validate(manifest["dataset"]["content"])
    parse_agent_configuration(manifest["agent"]["content"])
