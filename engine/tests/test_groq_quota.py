"""Free-tier admission controls use synthetic account evidence only."""

import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import psycopg
import pytest
from agentproof.benchmark import experiment_budget
from agentproof.benchmark.execution import fail_trial
from agentproof.benchmark.experiment_budget import (
    BudgetExceeded,
    QuotaDeferred,
    admit_request,
    begin_v2_active_segment,
    bind_trial,
    close_v2_quota_wait,
    initialize,
    pause_v2_for_quota,
    reconcile_request,
    record_rate_limit,
    reserve_slot,
)
from agentproof.benchmark.groq_quota import (
    FreeQuotaExceeded,
    FreeQuotaUnavailable,
    check_free_quota,
    load_free_quota,
    load_free_quota_v2,
    rolling_admission,
)
from psycopg.types.json import Jsonb

NOW = datetime(2026, 11, 27, 8, tzinfo=UTC)
MODEL = "openai/gpt-oss-20b"
OTHER = "openai/gpt-oss-120b"


def rolling_limits():
    cap = {
        "rpm": 30,
        "rpd": 1000,
        "tpm": 8000,
        "tpd": 200000,
        "remaining_rpm": 30,
        "remaining_rpd": 1000,
        "remaining_tpm": 8000,
        "remaining_tpd": 200000,
        "itpm": None,
        "otpm": None,
    }
    return {
        "models": {MODEL: cap.copy(), OTHER: cap.copy()},
        "shared": cap.copy(),
        "verified_at": NOW,
    }


def quota_event(model=MODEL, tokens=5643, state="unknown", actual=None, at=NOW):
    return {
        "model": model,
        "created_at": at,
        "state": state,
        "reserved_tokens": tokens,
        "observed_tokens": actual,
    }


def test_rolling_admission_waits_for_minute_and_shared_usage():
    limits = rolling_limits()
    deadline = NOW + timedelta(hours=2)
    assert rolling_admission(MODEL, 5643, [], limits, NOW, deadline) == NOW
    prior = [quota_event()]
    assert rolling_admission(
        MODEL, 5643, prior, limits, NOW, deadline
    ) == NOW + timedelta(minutes=1)
    assert rolling_admission(
        OTHER, 5643, prior, limits, NOW, deadline
    ) == NOW + timedelta(minutes=1)
    assert rolling_admission(
        MODEL, 5643, prior, limits, NOW + timedelta(minutes=1), deadline
    ) == NOW + timedelta(minutes=1)


def test_rolling_admission_reconciles_known_but_holds_unknown_usage():
    limits = rolling_limits()
    deadline = NOW + timedelta(hours=2)
    known = [quota_event(state="known", actual=100)]
    assert rolling_admission(MODEL, 5643, known, limits, NOW, deadline) == NOW
    unknown = [quota_event()]
    assert rolling_admission(
        MODEL, 5643, unknown, limits, NOW, deadline
    ) == NOW + timedelta(minutes=1)
    # A concurrent in-flight reservation is counted before it is settled.
    reserved = [quota_event(state="reserved")]
    assert rolling_admission(
        OTHER, 5643, reserved, limits, NOW, deadline
    ) == NOW + timedelta(minutes=1)


def test_rolling_model_specific_exhaustion_does_not_block_other_model():
    limits = rolling_limits()
    limits["models"][MODEL]["tpm"] = 7000
    limits["models"][MODEL]["remaining_tpm"] = 7000
    prior = [quota_event(tokens=3000)]
    deadline = NOW + timedelta(hours=2)
    assert rolling_admission(
        MODEL, 5000, prior, limits, NOW, deadline
    ) == NOW + timedelta(minutes=1)
    assert rolling_admission(OTHER, 5000, prior, limits, NOW, deadline) == NOW


def test_rolling_admission_respects_daily_remaining_cooldown_and_deadline():
    limits = rolling_limits()
    deadline = NOW + timedelta(days=2)
    limits["shared"]["remaining_tpd"] = 5000
    assert rolling_admission(MODEL, 5643, [], limits, NOW, deadline) == NOW + timedelta(
        days=1
    )
    limits["shared"]["remaining_tpd"] = 200000
    cooldown = NOW + timedelta(minutes=3)
    assert (
        rolling_admission(MODEL, 5643, [], limits, NOW, deadline, cooldown) == cooldown
    )
    with pytest.raises(FreeQuotaExceeded, match="deadline"):
        rolling_admission(
            MODEL, 5643, [quota_event()], limits, NOW, NOW + timedelta(seconds=30)
        )


def test_rolling_admission_rejects_unavailable_or_impossible_limits():
    limits = rolling_limits()
    limits["models"][MODEL]["tpm"] = 5000
    with pytest.raises(FreeQuotaExceeded, match="request exceeds"):
        rolling_admission(MODEL, 5643, [], limits, NOW, NOW + timedelta(hours=2))
    limits = rolling_limits()
    del limits["shared"]["remaining_tpm"]
    with pytest.raises(FreeQuotaUnavailable, match="remaining"):
        rolling_admission(MODEL, 5643, [], limits, NOW, NOW + timedelta(hours=2))


def test_v2_account_evidence_requires_shared_free_limits(tmp_path, monkeypatch):
    limits = rolling_limits()
    data = {
        "schema_version": "groq-free-quota-v2",
        "tier": "free",
        "verified_at": NOW.isoformat(),
        "exclusive_use": True,
        "key_sha256": hashlib.sha256(b"synthetic-key").hexdigest(),
        "models": limits["models"],
        "shared": limits["shared"],
    }
    path = write_evidence(tmp_path, monkeypatch, data)
    assert load_free_quota_v2(NOW)["shared"]["tpm"] == 8000
    del data["shared"]
    path.write_text(json.dumps(data))
    with pytest.raises(FreeQuotaUnavailable):
        load_free_quota_v2(NOW)
    data["shared"] = limits["shared"]
    data["tier"] = "developer"
    path.write_text(json.dumps(data))
    with pytest.raises(FreeQuotaUnavailable):
        load_free_quota_v2(NOW)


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


def test_v2_journal_uses_rolling_shared_quota_and_known_usage(
    dsn, benchmark_factory, tmp_path, monkeypatch
):
    study_id = str(uuid4())
    evaluation_id, trials, _ = benchmark_factory(version=5, ids=["cs-001"])
    trial_id = trials[0]
    limits = rolling_limits()
    data = {
        "schema_version": "groq-free-quota-v2",
        "tier": "free",
        "verified_at": datetime.now(UTC).isoformat(),
        "exclusive_use": True,
        "key_sha256": hashlib.sha256(b"synthetic-key").hexdigest(),
        "models": limits["models"],
        "shared": limits["shared"],
    }
    write_evidence(tmp_path, monkeypatch, data)
    with psycopg.connect(dsn) as conn:
        conn.execute(
            "INSERT INTO benchmark_studies(id,plan_id,plan_sha256,plan) VALUES(%s,%s,%s,%s)",
            (
                study_id,
                experiment_budget.STUDY_ID_V2,
                "0" * 64,
                Jsonb({"version": 2, "schema_version": "experiment-plan-v2"}),
            ),
        )
        conn.execute(
            "INSERT INTO benchmark_study_evaluations(study_id,evaluation_id,profile_id) VALUES(%s,%s,%s)",
            (study_id, evaluation_id, "groq-gpt-oss-20b-free"),
        )
        initialize(conn, study_id)
        reserve_slot(conn, "slot-1", study_id)
        conn.execute(
            "INSERT INTO benchmark_study_trials(trial_id,study_id,slot_id) VALUES(%s,%s,'slot-1')",
            (trial_id, study_id),
        )
    try:
        with psycopg.connect(dsn) as conn:
            assert admit_request(conn, trial_id, 1, 5643, "0.001") == "created"
            assert admit_request(conn, trial_id, 1, 5643, "0.001") == "existing"
            with pytest.raises(QuotaDeferred) as wait:
                admit_request(conn, trial_id, 2, 5643, "0.001")
            assert wait.value.not_before is not None
            assert conn.execute(
                "SELECT count(*) FROM benchmark_study_requests WHERE trial_id=%s",
                (trial_id,),
            ).fetchone() == (1,)
            reconcile_request(conn, trial_id, 1, tokens=100, estimated_cost="0.001")
            record_rate_limit(conn, trial_id, 5)
            with pytest.raises(QuotaDeferred) as cooldown:
                admit_request(conn, trial_id, 2, 5643, "0.001")
            assert cooldown.value.not_before is not None
            conn.execute(
                "UPDATE benchmark_study_budgets SET provider_not_before=NULL WHERE study_id=%s",
                (study_id,),
            )
            assert admit_request(conn, trial_id, 2, 5643, "0.001") == "created"
            reconcile_request(conn, trial_id, 2)
            with pytest.raises(QuotaDeferred):
                admit_request(conn, trial_id, 3, 5643, "0.001")
            assert 0 < begin_v2_active_segment(conn, trial_id) <= 5000
            paused = pause_v2_for_quota(
                conn,
                trial_id,
                datetime.now(UTC) + timedelta(minutes=1),
                "rolling_free_quota",
            )
            assert paused["quota_wait_reason"] == "rolling_free_quota"
            conn.execute(
                "UPDATE benchmark_study_trial_clock SET waiting_since=clock_timestamp()-interval '60 seconds' WHERE trial_id=%s",
                (trial_id,),
            )
            assert 0 < begin_v2_active_segment(conn, trial_id) <= 5000
            active, waited = conn.execute(
                "SELECT active_ms,quota_wait_ms FROM benchmark_study_trial_clock WHERE trial_id=%s",
                (trial_id,),
            ).fetchone()
            assert active < 5000 and waited >= 60000
            pause_v2_for_quota(
                conn,
                trial_id,
                datetime.now(UTC) + timedelta(minutes=1),
                "rolling_free_quota",
            )
            conn.execute(
                """UPDATE benchmark_study_trial_clock SET
                   waiting_since=clock_timestamp()-interval '60 seconds',
                   not_before=clock_timestamp()-interval '10 seconds'
                   WHERE trial_id=%s""",
                (trial_id,),
            )
            begin_v2_active_segment(conn, trial_id)
            quota_after, resume_delay = conn.execute(
                "SELECT quota_wait_ms,resume_delay_ms FROM benchmark_study_trial_clock WHERE trial_id=%s",
                (trial_id,),
            ).fetchone()
            assert quota_after - waited >= 49000
            assert 10000 <= resume_delay < 12000
            waits = conn.execute(
                """SELECT wait_index,reason,quota_wait_ms,resume_delay_ms,resumed_at
                   FROM benchmark_study_quota_waits WHERE trial_id=%s ORDER BY wait_index""",
                (trial_id,),
            ).fetchall()
            assert len(waits) == 2
            assert [row[0] for row in waits] == [1, 2]
            assert all(row[1] == "rolling_free_quota" and row[4] for row in waits)
            assert sum(row[2] for row in waits) == quota_after
            assert sum(row[3] for row in waits) == resume_delay
            pause_v2_for_quota(
                conn,
                trial_id,
                datetime.now(UTC) + timedelta(minutes=1),
                "rolling_free_quota",
            )
            conn.execute(
                "UPDATE benchmark_study_trial_clock SET waiting_since=clock_timestamp()-interval '30 seconds' WHERE trial_id=%s",
                (trial_id,),
            )
            close_v2_quota_wait(conn, trial_id)
            assert conn.execute(
                "SELECT waiting_since,wait_reason FROM benchmark_study_trial_clock WHERE trial_id=%s",
                (trial_id,),
            ).fetchone() == (None, None)
            assert conn.execute(
                "SELECT count(*) FROM benchmark_study_quota_waits WHERE trial_id=%s AND resumed_at IS NULL",
                (trial_id,),
            ).fetchone() == (0,)
            begin_v2_active_segment(conn, trial_id)
            conn.execute(
                """UPDATE benchmark_study_trial_clock SET
                   active_started_at=clock_timestamp()-interval '6 seconds'
                   WHERE trial_id=%s""",
                (trial_id,),
            )
            with pytest.raises(BudgetExceeded, match="active trial budget"):
                begin_v2_active_segment(conn, trial_id)
            assert conn.execute(
                "SELECT active_ms,stop_reason FROM benchmark_study_trial_clock WHERE trial_id=%s",
                (trial_id,),
            ).fetchone() == (5000, "active_limit")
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


def test_terminal_failure_closes_open_v2_quota_wait(dsn, benchmark_factory):
    _, trials, _ = benchmark_factory(version=5, ids=["cs-001"])
    trial_id = trials[0]
    study_id = "quota-wait-test-" + uuid4().hex
    try:
        with psycopg.connect(dsn) as conn:
            initialize(conn, study_id)
            bind_trial(conn, trial_id, "slot-1", study_id)
            begin_v2_active_segment(conn, trial_id)
            pause_v2_for_quota(
                conn,
                trial_id,
                datetime.now(UTC) + timedelta(minutes=1),
                "rolling_free_quota",
            )
        assert (
            fail_trial(trial_id, "infrastructure", "synthetic stop", dsn)["verdict"]
            == "INDETERMINATE"
        )
        with psycopg.connect(dsn) as conn:
            assert conn.execute(
                "SELECT waiting_since,wait_reason FROM benchmark_study_trial_clock WHERE trial_id=%s",
                (trial_id,),
            ).fetchone() == (None, None)
            assert conn.execute(
                "SELECT resumed_at IS NOT NULL FROM benchmark_study_quota_waits WHERE trial_id=%s",
                (trial_id,),
            ).fetchone() == (True,)
    finally:
        with psycopg.connect(dsn) as conn:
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


def test_v2_concurrent_models_cannot_reserve_shared_minute_twice(
    dsn, benchmark_factory, tmp_path, monkeypatch
):
    study_id = str(uuid4())
    first_eval, first_trials, _ = benchmark_factory(version=5, ids=["cs-001"])
    second_eval, second_trials, _ = benchmark_factory(version=5, ids=["cs-001"])
    data = {
        "schema_version": "groq-free-quota-v2",
        "tier": "free",
        "verified_at": datetime.now(UTC).isoformat(),
        "exclusive_use": True,
        "key_sha256": hashlib.sha256(b"synthetic-key").hexdigest(),
        "models": rolling_limits()["models"],
        "shared": rolling_limits()["shared"],
    }
    write_evidence(tmp_path, monkeypatch, data)
    trials = (first_trials[0], second_trials[0])
    with psycopg.connect(dsn) as conn:
        conn.execute(
            "INSERT INTO benchmark_studies(id,plan_id,plan_sha256,plan) VALUES(%s,%s,%s,%s)",
            (
                study_id,
                experiment_budget.STUDY_ID_V2,
                "0" * 64,
                Jsonb({"schema_version": "experiment-plan-v2"}),
            ),
        )
        initialize(conn, study_id)
        for index, (evaluation_id, trial_id) in enumerate(
            zip((first_eval, second_eval), trials, strict=True)
        ):
            conn.execute(
                "INSERT INTO benchmark_study_evaluations(study_id,evaluation_id,profile_id) VALUES(%s,%s,%s)",
                (
                    study_id,
                    evaluation_id,
                    "groq-gpt-oss-20b-free" if index == 0 else "groq-gpt-oss-120b-free",
                ),
            )
            slot = f"slot-{index}"
            reserve_slot(conn, slot, study_id)
            conn.execute(
                "INSERT INTO benchmark_study_trials(trial_id,study_id,slot_id) VALUES(%s,%s,%s)",
                (trial_id, study_id, slot),
            )
    try:

        def attempt(trial_id):
            with psycopg.connect(dsn) as conn:
                try:
                    admit_request(conn, trial_id, 1, 5643, "0.001")
                    return "admitted"
                except QuotaDeferred:
                    return "deferred"

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = sorted(pool.map(attempt, trials))
        assert outcomes == ["admitted", "deferred"]
        with psycopg.connect(dsn) as conn:
            assert conn.execute(
                "SELECT count(*) FROM benchmark_study_requests r JOIN benchmark_study_trials t USING (trial_id) WHERE t.study_id=%s",
                (study_id,),
            ).fetchone() == (1,)
    finally:
        with psycopg.connect(dsn) as conn:
            conn.execute(
                "DELETE FROM benchmark_study_requests WHERE trial_id=ANY(%s)",
                (list(trials),),
            )
            conn.execute(
                "DELETE FROM benchmark_study_trials WHERE study_id=%s", (study_id,)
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
