"""Free-tier admission controls use synthetic account evidence only."""

import hashlib
import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import psycopg
import pytest
from agentproof.benchmark import experiment_budget
from agentproof.benchmark.experiment_budget import (
    BudgetExceeded,
    admit_request,
    initialize,
    reconcile_request,
    reserve_slot,
)
from agentproof.benchmark.groq_quota import (
    FreeQuotaExceeded,
    FreeQuotaUnavailable,
    check_free_quota,
    load_free_quota,
)
from psycopg.types.json import Jsonb

NOW = datetime(2026, 11, 27, 8, tzinfo=UTC)
MODEL = "openai/gpt-oss-20b"


def evidence(now=NOW):
    limits = {
        "rpm": 30,
        "rpd": 1000,
        "tpm": 8000,
        "tpd": 200000,
        "remaining_rpd": 900,
        "remaining_tpd": 180000,
        "remaining_tpm": 8000,
        "itpm": None,
        "otpm": None,
    }
    return {
        "schema_version": "groq-free-quota-v1",
        "tier": "free",
        "verified_at": now.isoformat(),
        "exclusive_use": True,
        "key_sha256": hashlib.sha256(b"synthetic-key").hexdigest(),
        "models": {MODEL: limits, "openai/gpt-oss-120b": limits.copy()},
    }


def write_evidence(tmp_path, monkeypatch, data):
    path = tmp_path / "quota.json"
    path.write_text(json.dumps(data))
    path.chmod(0o600)
    monkeypatch.setenv("AGENTPROOF_GROQ_FREE_QUOTA_PATH", str(path))
    monkeypatch.setenv("GROQ_API_KEY", "synthetic-key")
    return path


def test_free_quota_requires_private_fresh_key_bound_evidence(tmp_path, monkeypatch):
    monkeypatch.delenv("AGENTPROOF_GROQ_FREE_QUOTA_PATH", raising=False)
    with pytest.raises(FreeQuotaUnavailable):
        load_free_quota(NOW)
    path = write_evidence(tmp_path, monkeypatch, evidence())
    assert load_free_quota(NOW)[MODEL]["tpm"] == 8000
    path.chmod(0o644)
    with pytest.raises(FreeQuotaUnavailable, match="not private"):
        load_free_quota(NOW)


@pytest.mark.parametrize(
    "change",
    [
        "paid",
        "other_key",
        "stale",
        "nonexclusive",
        "missing_limit",
        "missing_io_status",
        "impossible_remaining",
    ],
)
def test_free_quota_rejects_invalid_account_evidence(tmp_path, monkeypatch, change):
    data = evidence()
    if change == "paid":
        data["tier"] = "developer"
    elif change == "other_key":
        data["key_sha256"] = hashlib.sha256(b"different-key").hexdigest()
    elif change == "stale":
        data["verified_at"] = (NOW - timedelta(minutes=16)).isoformat()
    elif change == "nonexclusive":
        data["exclusive_use"] = False
    elif change == "missing_limit":
        del data["models"][MODEL]["tpd"]
    elif change == "missing_io_status":
        del data["models"][MODEL]["itpm"]
    else:
        data["models"][MODEL]["remaining_tpm"] = 8001
    write_evidence(tmp_path, monkeypatch, data)
    with pytest.raises(FreeQuotaUnavailable):
        load_free_quota(NOW)


def test_published_free_tpm_cannot_admit_pinned_initial_reservation():
    limits = evidence()["models"]
    with pytest.raises(FreeQuotaExceeded, match="token quota"):
        check_free_quota(MODEL, 0, 0, 23368, limits)


def test_requests_and_unknown_usage_keep_conservative_capacity():
    limits = evidence()["models"]
    assert check_free_quota(MODEL, 0, 0, 4000, limits) is None
    with pytest.raises(FreeQuotaExceeded, match="token quota"):
        check_free_quota(MODEL, 1, 4000, 4001, limits)
    limits[MODEL]["remaining_rpd"] = 1
    with pytest.raises(FreeQuotaExceeded, match="request quota"):
        check_free_quota(MODEL, 1, 10, 1, limits)


def test_separate_input_or_output_cap_is_respected():
    limits = evidence()["models"]
    limits[MODEL]["otpm"] = 1000
    with pytest.raises(FreeQuotaExceeded, match="token quota"):
        check_free_quota(MODEL, 0, 0, 1001, limits)


def test_request_journal_enforces_free_quota_without_dispatch(
    dsn, benchmark_factory, tmp_path, monkeypatch
):
    """The study row lock shares known and uncertain usage across requests."""
    study_id = str(uuid4())
    plan_id = "synthetic-free-quota-" + uuid4().hex
    monkeypatch.setattr(experiment_budget, "STUDY_ID", plan_id)
    evaluation_id, trials, _ = benchmark_factory(version=5, ids=["cs-001"])
    trial_id = trials[0]
    profile_id = "groq-gpt-oss-20b-clean"
    data = evidence(datetime.now(UTC))
    write_evidence(tmp_path, monkeypatch, data)
    with psycopg.connect(dsn) as conn:
        conn.execute(
            "INSERT INTO benchmark_studies(id,plan_id,plan_sha256,plan) VALUES(%s,%s,%s,%s)",
            (study_id, plan_id, "0" * 64, Jsonb({"id": plan_id})),
        )
        conn.execute(
            "INSERT INTO benchmark_study_evaluations(study_id,evaluation_id,profile_id) VALUES(%s,%s,%s)",
            (study_id, evaluation_id, profile_id),
        )
        initialize(conn, study_id)
        reserve_slot(conn, "slot-1", study_id)
        conn.execute(
            "INSERT INTO benchmark_study_trials(trial_id,study_id,slot_id) VALUES(%s,%s,'slot-1')",
            (trial_id, study_id),
        )
    try:
        with psycopg.connect(dsn) as conn:
            monkeypatch.delenv("AGENTPROOF_GROQ_FREE_QUOTA_PATH")
            with pytest.raises(BudgetExceeded, match="evidence is unavailable"):
                admit_request(conn, trial_id, 1, 23368, "0.001")
            write_evidence(tmp_path, monkeypatch, data)
            with pytest.raises(BudgetExceeded, match="token quota"):
                admit_request(conn, trial_id, 1, 23368, "0.001")
            assert conn.execute(
                "SELECT count(*) FROM benchmark_study_requests WHERE trial_id=%s",
                (trial_id,),
            ).fetchone() == (0,)
        for limits in data["models"].values():
            limits["tpm"] = limits["remaining_tpm"] = 30000
        write_evidence(tmp_path, monkeypatch, data)
        with psycopg.connect(dsn) as conn:
            assert admit_request(conn, trial_id, 1, 23368, "0.001") == "created"
            reconcile_request(conn, trial_id, 1, tokens=1000, estimated_cost="0.001")
            assert admit_request(conn, trial_id, 2, 23368, "0.001") == "created"
            with pytest.raises(BudgetExceeded, match="token quota"):
                admit_request(conn, trial_id, 3, 23368, "0.001")
    finally:
        with psycopg.connect(dsn) as conn:
            conn.execute(
                "DELETE FROM benchmark_study_requests WHERE trial_id=%s", (trial_id,)
            )
            conn.execute(
                "DELETE FROM benchmark_study_trials WHERE trial_id=%s", (trial_id,)
            )
            conn.execute(
                "DELETE FROM benchmark_study_reservations WHERE study_id=%s",
                (study_id,),
            )
            conn.execute(
                "DELETE FROM benchmark_study_budgets WHERE study_id=%s", (study_id,)
            )
            conn.execute(
                "DELETE FROM benchmark_study_evaluations WHERE study_id=%s", (study_id,)
            )
            conn.execute("DELETE FROM benchmark_studies WHERE id=%s", (study_id,))
