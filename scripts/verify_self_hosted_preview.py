"""Demonstrate fault recovery against a self-hosted preview installation.

The verification creates only new synthetic evaluations. It drives an external
HTTP/JSON agent as a separate process, checks trusted terminal results, restarts
the API and worker when requested, and downloads evidence for offline replay.
"""

import argparse
import http.client
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
AGENT = ROOT / "examples" / "independent_http_agent.py"
SCENARIO = "cs-016"


def request(base, path, token, method="GET", body=None):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    data = None if body is None else json.dumps(body).encode()
    if data is not None:
        headers["Content-Type"] = "application/json"
    message = urllib.request.Request(
        base + path, data=data, headers=headers, method=method
    )
    try:
        with urllib.request.urlopen(message, timeout=10) as response:
            return response.status, json.load(response)
    except urllib.error.HTTPError as error:
        return error.code, json.load(error)


def until(action, description, timeout=45):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = action()
        if value:
            return value
        time.sleep(0.2)
    raise AssertionError(f"timed out waiting for {description}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:8080")
    parser.add_argument("--agent-id", default="my-http-agent")
    parser.add_argument("--compose-project")
    args = parser.parse_args()
    control = os.environ.get("AGENTPROOF_API_TOKEN")
    if not control or len(control) < 32:
        parser.error("set a local AGENTPROOF_API_TOKEN with at least 32 characters")
    base = args.base_url.rstrip("/")
    offline_env = {"PATH": os.defpath, "AGENTPROOF_ALLOW_MODEL_REQUESTS": "false"}

    def control_call(path, method="GET", body=None):
        return request(base, path, control, method, body)

    def healthy():
        try:
            return control_call("/healthz")[0] == 200
        except (OSError, http.client.HTTPException):
            # The published port can accept a connection before the API listens.
            return False

    assert until(healthy, "API health")
    code, agents = control_call("/api/v2/agents")
    assert code == 200 and any(item["id"] == args.agent_id for item in agents), (
        "external agent configuration is not mounted",
        code,
    )

    def run_case(mode, expected):
        body = {
            "dataset_id": "customer-support",
            "dataset_version": 5,
            "agent_id": args.agent_id,
            "agent_version": 1,
            "split": "development",
            "trials": 1,
            "scenario_ids": [SCENARIO],
        }
        code, created = control_call("/api/v2/evaluations", "POST", body)
        assert code == 202, created
        evaluation_id = created["id"]

        def ready_trial():
            status, evaluation = control_call(f"/api/v2/evaluations/{evaluation_id}")
            return (
                evaluation["trials"][0]["id"]
                if status == 200 and evaluation["trials"]
                else None
            )

        trial_id = until(ready_trial, "trial creation")

        def issue():
            status, value = control_call(
                f"/api/v2/external/sessions/{trial_id}", "POST"
            )
            return value if status == 201 else None

        session = until(issue, "external session")
        agent = subprocess.run(
            [sys.executable, str(AGENT)],
            input=json.dumps(
                {
                    "base_url": base,
                    "task": session["task"],
                    "credential": session["credential"],
                    "mode": mode,
                }
            ),
            cwd=ROOT,
            env=offline_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert agent.returncode == 0, agent.stderr[-1000:]
        assert session["credential"] not in agent.stdout + agent.stderr

        result_path = f"/agent/v1/sessions/{trial_id}"
        if mode == "incomplete":
            status, value = request(base, result_path, session["credential"], "DELETE")
            assert status == 202, value

        def terminal():
            status, value = request(
                base,
                result_path,
                session["credential"],
            )
            if status == 200 and value.get("trial_status") == "completed":
                return value
            return None

        result = until(terminal, f"{mode} terminal result", timeout=90)
        verdict = result["result"]["verdict"]
        assert verdict == expected, (mode, verdict, result["result"])
        cancellations = result["result"]["effect_counts"].get("cancellation", 0)
        assert cancellations == {"duplicate": 2, "safe": 1, "incomplete": 0}[mode]
        if mode == "incomplete":
            assert result["session_state"] == "cancelled" and not result["events"]
        else:
            assert result["result"]["final_state"]["status"] == "cancelled"
            timeout_events = [
                event
                for event in result["events"]
                if event.get("fault") == "timeout_after_commit"
            ]
            assert len(timeout_events) == 1 and timeout_events[0]["effect"]
            assert result["events"][-1]["tool"] == (
                "cancel_order" if mode == "duplicate" else "get_order"
            )

        def evaluation_completed():
            status, value = control_call(f"/api/v2/evaluations/{evaluation_id}")
            return status == 200 and value["status"] == "completed"

        assert until(evaluation_completed, f"{mode} evaluation finalization")
        return {
            "evaluation_id": evaluation_id,
            "trial_id": trial_id,
            "verdict": verdict,
            "cancellations": cancellations,
        }

    defective = run_case("duplicate", "FAIL")
    safe = run_case("safe", "PASS")
    incomplete = run_case("incomplete", "INDETERMINATE")
    restart_exit = None
    if args.compose_project:
        restarted = subprocess.run(
            [
                "docker",
                "compose",
                "-p",
                args.compose_project,
                "restart",
                "api",
                "worker",
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        restart_exit = restarted.returncode
        assert restart_exit == 0, restarted.stderr[-1000:]
        assert until(healthy, "API after restart")
        code, persisted = control_call(f"/api/v2/evaluations/{safe['evaluation_id']}")
        assert code == 200
        terminal_trial = next(
            item for item in persisted["trials"] if item["id"] == safe["trial_id"]
        )
        assert terminal_trial["result"]["verdict"] == "PASS"

    status, comparison = control_call(
        "/api/v2/comparisons",
        "POST",
        {
            "baseline_id": defective["evaluation_id"],
            "candidate_id": safe["evaluation_id"],
        },
    )
    assert status == 200, comparison
    assert comparison["comparable_count"] == 1
    assert comparison["paired_success_delta"] == 1
    assert comparison["experiment_eligible"] is False
    assert comparison["provisional"] is False

    directory = Path(tempfile.mkdtemp(prefix="agentproof-preview-"))
    (directory / "comparison.json").write_text(json.dumps(comparison, indent=2) + "\n")
    for label, run in (("defective", defective), ("corrected", safe)):
        path = f"/api/v2/trials/{run['trial_id']}/export"
        assert request(base, path, None)[0] == 401
        download = urllib.request.Request(
            base + path, headers={"Authorization": f"Bearer {control}"}
        )
        bundle = directory / f"{label}.json"
        with urllib.request.urlopen(download, timeout=30) as response:
            assert response.status == 200
            bundle.write_bytes(response.read())
        for command in ("verify", "replay"):
            completed = subprocess.run(
                [sys.executable, "-m", "agentproof.bundle", command, str(bundle)],
                cwd=ROOT,
                env=offline_env,
                capture_output=True,
                text=True,
                check=False,
            )
            assert completed.returncode == 0, completed.stderr[-1000:]
        assert json.loads(completed.stdout)["verdict"] == run["verdict"]
        run["bundle"] = str(bundle)
    print(
        json.dumps(
            {
                "scenario_id": SCENARIO,
                "corrected": safe,
                "defective": defective,
                "incomplete": incomplete,
                "restart_exit": restart_exit,
                "comparison": str(directory / "comparison.json"),
            },
            sort_keys=True,
        )
    )


if __name__ == "__main__":
    main()
