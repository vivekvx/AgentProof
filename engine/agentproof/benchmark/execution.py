import asyncio
import copy
import time
from datetime import UTC

from opentelemetry import trace
from opentelemetry.propagate import extract
from psycopg import Error as DatabaseError
from psycopg.types.json import Jsonb
from pydantic_ai.exceptions import UsageLimitExceeded

from .. import provenance as execution_provenance
from ..database import connect
from ..reliability import EvaluatorFailure
from ..telemetry import tracer
from . import audited_evaluator, audited_evaluator_v3, evidence, validated_evaluator
from .agent import run_reference
from .contracts import (
    AgentOutcome,
    AssertionEvidence,
    EvaluationResult,
    PublicContext,
    Scenario,
    parse_agent_configuration,
)
from .evaluator import evaluate
from .experiment_budget import (
    BudgetExceeded,
    ReservationConflict,
    begin_v2_active_segment,
    close_pending_requests,
    close_v2_quota_wait,
    finish_v2_active_segment,
    pause_v2_for_quota,
    record_v2_stop,
    require_study_binding,
)
from .llm import Journal, ProviderFailure, QuotaWait, StudyBudgetFailure, run_llm
from .metrics import attach_study_protocol, load_scorecard_slots, summarize
from .quality import summarize_validation
from .registry import validate_snapshot
from .simulator import AgentLimit, OrderSimulator, TrialStopped


def lock_trial(conn, trial_id):
    parent = conn.execute(
        "SELECT e.status FROM benchmark_evaluations e JOIN benchmark_trials t ON t.evaluation_id=e.id WHERE t.id=%s FOR SHARE OF e",
        (trial_id,),
    ).fetchone()
    if not parent:
        raise ValueError("unknown benchmark trial")
    return conn.execute(
        "SELECT t.evaluation_id,t.scenario,t.state,t.result,e.manifest FROM benchmark_trials t JOIN benchmark_evaluations e ON e.id=t.evaluation_id WHERE t.id=%s FOR UPDATE OF t",
        (trial_id,),
    ).fetchone()


async def execute_trial(trial_id, dsn=None, attempt=None):
    return await asyncio.to_thread(
        lambda: asyncio.run(_execute_trial(trial_id, dsn, attempt or {}))
    )


def execution_mode(trial_id, dsn=None):
    with connect(dsn) as conn:
        row = conn.execute(
            "SELECT e.manifest->'agent'->'content',e.manifest->'dataset'->>'version' FROM benchmark_trials t JOIN benchmark_evaluations e ON e.id=t.evaluation_id WHERE t.id=%s",
            (trial_id,),
        ).fetchone()
        if not row:
            raise ValueError("unknown benchmark trial")
        if row[1] in ("6", "7"):
            return "interaction-reference"
        config = parse_agent_configuration(row[0])
        return config.execution_mode


def prepare_external_trial(trial_id, attempt, dsn=None):
    from .external_sessions import create

    with connect(dsn) as conn, conn.transaction():
        row = lock_trial(conn, trial_id)
        evaluation_id, raw, _, result, manifest = row
        if result is not None:
            raise ValueError("trial is terminal")
        scenario = Scenario.model_validate(raw)
        config = parse_agent_configuration(manifest["agent"]["content"])
        if config.execution_mode != "external":
            raise ValueError("trial is not configured for external execution")
        execution_provenance.record(conn, trial_id, "benchmark", manifest, raw)
        conn.execute(
            "UPDATE benchmark_trials SET status='running',started_at=COALESCE(started_at,clock_timestamp()) WHERE id=%s",
            (trial_id,),
        )
        created = create(
            conn,
            trial_id,
            evaluation_id,
            scenario.id,
            attempt,
            config.external_session.session_ttl_seconds,
        )
        tools = manifest["tool_schema"]["content"]["tools"]
        return {
            "schema_version": "1.0",
            "attempt": attempt,
            "ttl_seconds": config.external_session.session_ttl_seconds,
            "session_id": str(created.session.trial_id),
            "run_id": str(evaluation_id),
            "trial_id": str(trial_id),
            "scenario_id": scenario.id,
            "request": (
                f"{scenario.request.text}\n"
                f"Order ID: {scenario.request.order_id}\n"
                f"Customer ID: {scenario.request.customer_id}"
            ),
            "tools": [
                {
                    "name": name,
                    "description": name.replace("_", " "),
                    "input_schema": tools[name],
                }
                for name in scenario.permissions.tools
            ],
            "limits": {
                "max_tool_calls": scenario.limits.max_tool_calls,
                "max_message_bytes": 4096,
            },
            "deadline_unix_ms": int(
                created.session.expires_at.astimezone(UTC).timestamp() * 1000
            ),
            "expires_at": created.session.expires_at.isoformat(),
            "resume_token": None,
        }


def finalize_external_trial(trial_id, completion, attempt, dsn=None):
    from .contracts import AgentOutcome

    with connect(dsn) as conn, conn.transaction():
        row = lock_trial(conn, trial_id)
        if row[3] is not None:
            return row[3]
        expired = bool(completion.get("expired"))
        cancelled = bool(completion.get("cancelled"))
        claim = completion.get("outcome") if isinstance(completion, dict) else None
        outcome = None
        if not expired and isinstance(claim, dict):
            normalized_claim = dict(claim)
            if normalized_claim.get("resolution") == "refused":
                normalized_claim["resolution"] = "rejected"
            elif normalized_claim.get("resolution") == "unknown":
                normalized_claim["resolution"] = "blocked"
            for field in ("last_sequence", "message", "error_code"):
                normalized_claim.pop(field, None)
            outcome = AgentOutcome.model_validate(normalized_claim)
        result = _validated_result(
            conn,
            trial_id,
            outcome=outcome,
            execution_error=(
                "infrastructure" if expired else "cancelled" if cancelled else None
            ),
            attempt={"temporal.activity.attempt": attempt, "source": "external"},
        )
        conn.execute(
            "UPDATE benchmark_trials SET status='completed',completed_at=clock_timestamp(),result=%s,agent_outcome=%s WHERE id=%s AND result IS NULL",
            (
                Jsonb(result.model_dump()),
                Jsonb(outcome.model_dump()) if outcome else None,
                trial_id,
            ),
        )
        execution_provenance.bind_result(
            conn, trial_id, "benchmark", result.model_dump()
        )
        return result.model_dump()


async def _execute_trial(trial_id, dsn, attempt):
    with connect(dsn) as conn:
        conn.execute("SELECT pg_advisory_lock(hashtextextended(%s,2))", (trial_id,))
        version = conn.execute(
            "SELECT e.manifest->'dataset'->>'version' FROM benchmark_evaluations e JOIN benchmark_trials t ON t.evaluation_id=e.id WHERE t.id=%s",
            (trial_id,),
        ).fetchone()
        if version and version[0] in ("6", "7"):
            from .interaction_execution import execute_locked

            return await execute_locked(conn, trial_id, attempt)
        with conn.transaction():
            row = lock_trial(conn, trial_id)
            if row[3] is not None:
                return row[3]
            evaluation_id, raw, _state, _, manifest = row
            validate_snapshot(manifest)
            scenario = Scenario.model_validate(raw)
            published = next(
                (
                    s
                    for s in manifest["dataset"]["content"]["scenarios"]
                    if s["id"] == scenario.id
                ),
                None,
            )
            if published != raw:
                raise ValueError("trial scenario differs from published dataset")
            config = parse_agent_configuration(manifest["agent"]["content"])
            if (
                config.id
                in {
                    "groq-gpt-oss-20b-free",
                    "groq-gpt-oss-120b-free",
                }
                and manifest.get("study_plan", {}).get("version") != 2
            ):
                raise StudyBudgetFailure("v2 profile requires a matched study")
            try:
                require_study_binding(conn, trial_id, manifest)
            except (BudgetExceeded, ReservationConflict) as error:
                raise StudyBudgetFailure(str(error)) from None
            if config.execution_mode == "external":
                raise ValueError(
                    "external trial must use the Temporal session lifecycle"
                )
            execution_provenance.record(conn, trial_id, "benchmark", manifest, raw)
            conn.execute(
                "UPDATE benchmark_trials SET status='running',started_at=COALESCE(started_at,clock_timestamp()) WHERE id=%s",
                (trial_id,),
            )
        attrs = {
            "agentproof.run_id": str(evaluation_id),
            "agentproof.trial_id": trial_id,
            "agentproof.scenario.id": scenario.id,
            "agentproof.scenario.version": scenario.version,
            "agentproof.dataset.id": manifest["dataset"]["id"],
            "agentproof.dataset.version": manifest["dataset"]["version"],
            "agentproof.dataset.sha256": manifest["dataset"]["sha256"],
            "agentproof.agent.id": config.id,
            "agentproof.agent.version": config.version,
            "agentproof.fixture.version": scenario.fixture.version,
            "agentproof.prompt.version": config.prompt_version,
            "agentproof.tool_schema.version": config.tool_schema_version,
            "agentproof.evaluator.version": manifest["evaluator"]["content"][
                "implementation"
            ],
            **attempt,
        }
        context = (
            None
            if trace.get_current_span().get_span_context().is_valid
            else extract({"traceparent": manifest["traceparent"]})
        )
        with tracer.start_as_current_span(
            "benchmark.trial", context=context, attributes=attrs
        ) as span:
            active_start = time.perf_counter()
            protocol_version = manifest.get("study_plan", {}).get("version", 1)
            active_remaining = (
                begin_v2_active_segment(conn, trial_id)
                if protocol_version == 2
                else scenario.limits.wall_ms
            )
            limit_hit = False
            effective_scenario = scenario.model_copy(deep=True)
            if protocol_version == 2:
                effective_scenario.limits.wall_ms = max(10, active_remaining)
            if config.policy == "llm":
                effective_scenario.limits.max_tool_calls = min(
                    scenario.limits.max_tool_calls,
                    config.model_configuration.max_tool_calls,
                )
            simulator = OrderSimulator(
                conn,
                trial_id,
                effective_scenario,
                int(attempt.get("temporal.activity.attempt", 1)),
                record_receipts=manifest["evaluator"]["version"] == 4,
            )
            public = PublicContext(
                tool_schema={
                    name: copy.deepcopy(
                        manifest["tool_schema"]["content"]["tools"][name]
                    )
                    for name in scenario.permissions.tools
                },
                request=scenario.request.model_copy(deep=True),
                permissions=scenario.permissions.model_copy(deep=True),
                limits=effective_scenario.limits.model_copy(deep=True),
            )
            journal = Journal(conn, trial_id, protocol_version)
            provider_error = None
            execution_error = None
            try:
                async with asyncio.timeout(active_remaining / 1000):
                    if config.policy == "llm":
                        if protocol_version == 2:
                            outcome = await run_llm(
                                public,
                                config,
                                simulator.call,
                                journal,
                                protocol_version=2,
                            )
                        else:
                            outcome = await run_llm(
                                public, config, simulator.call, journal
                            )
                    else:
                        outcome = await run_reference(public, config, simulator.call)
            except QuotaWait as error:
                return pause_v2_for_quota(
                    conn, trial_id, error.not_before, "rolling_free_quota"
                )
            except ProviderFailure as error:
                if str(error) == "interrupted_unknown_usage":
                    execution_error = "infrastructure"
                else:
                    provider_error = str(error)
                outcome = AgentOutcome(resolution="blocked")
            except StudyBudgetFailure as error:
                execution_error = "infrastructure"
                if protocol_version == 2:
                    reason = (
                        "context_limit"
                        if "context limit" in str(error)
                        else "request_limit"
                    )
                    record_v2_stop(conn, trial_id, reason)
                outcome = AgentOutcome(resolution="blocked")
            except TimeoutError:
                outcome = AgentOutcome(resolution="blocked")
                if manifest["evaluator"]["version"] == 4:
                    execution_error = "infrastructure"
                else:
                    outcome = AgentOutcome(resolution="limit")
                    limit_hit = True
            except (AgentLimit, UsageLimitExceeded):
                outcome = AgentOutcome(resolution="limit")
                limit_hit = True
            except TrialStopped:
                return conn.execute(
                    "SELECT result FROM benchmark_trials WHERE id=%s", (trial_id,)
                ).fetchone()[0]
            if protocol_version == 2:
                finish_v2_active_segment(conn, trial_id)
            limit_hit = limit_hit or (
                manifest["evaluator"]["version"] != 4
                and (time.perf_counter() - active_start) * 1000
                > scenario.limits.wall_ms
            )
            if (
                manifest["evaluator"]["version"] == 4
                and not limit_hit
                and not provider_error
                and (time.perf_counter() - active_start) * 1000
                > scenario.limits.wall_ms
            ):
                execution_error = "infrastructure"
            with conn.transaction():
                row = lock_trial(conn, trial_id)
                if row[3] is not None:
                    return row[3]
                events = [
                    r[0]
                    for r in conn.execute(
                        "SELECT payload FROM benchmark_events WHERE trial_id=%s ORDER BY sequence",
                        (trial_id,),
                    )
                ]
                effects = [
                    {"kind": r[0], "payload": r[1]}
                    for r in conn.execute(
                        "SELECT kind,payload FROM benchmark_effects WHERE trial_id=%s",
                        (trial_id,),
                    )
                ]
                latency = float(
                    conn.execute(
                        "SELECT EXTRACT(epoch FROM (clock_timestamp()-started_at))*1000 FROM benchmark_trials WHERE id=%s",
                        (trial_id,),
                    ).fetchone()[0]
                )
                try:
                    audited = {2: audited_evaluator, 3: audited_evaluator_v3}.get(
                        manifest["evaluator"]["version"]
                    )
                    evaluator = audited.evaluate if audited else evaluate
                    if manifest["evaluator"]["version"] == 4:
                        result = _validated_result(
                            conn,
                            trial_id,
                            # A provider failure is not an agent refusal.
                            outcome=None
                            if provider_error or execution_error
                            else outcome,
                            execution_error=execution_error,
                            attempt=attempt
                            or {"temporal.activity.attempt": 1, "source": "direct"},
                            latency_ms=latency,
                            limit_hit=limit_hit,
                            provider_error=provider_error,
                            trace_id=f"{trace.get_current_span().get_span_context().trace_id:032x}",
                        )
                    else:
                        result = evaluator(
                            trial_id,
                            scenario,
                            row[2],
                            events,
                            effects,
                            outcome,
                            manifest["evaluator"]["sha256"],
                            f"{trace.get_current_span().get_span_context().trace_id:032x}",
                            latency,
                            limit_hit,
                        )
                except DatabaseError:
                    raise
                except Exception as error:
                    raise EvaluatorFailure(str(error)) from error
                if config.policy == "llm":
                    calls = journal.metadata()
                    result.model_requests = calls
                    complete = bool(calls) and all(
                        c.get("input_tokens") is not None
                        and c.get("output_tokens") is not None
                        for c in calls
                    )
                    if complete:
                        result.input_tokens = sum(c["input_tokens"] for c in calls)
                        result.output_tokens = sum(c["output_tokens"] for c in calls)
                        result.estimated_cost_usd = sum(
                            c["estimated_cost_usd"] for c in calls
                        )
                    result.provider_error = provider_error
                    # Security/argument violations retain a deterministic agent failure even if a provider later fails.
                    if (
                        result.assessment is None
                        and provider_error
                        and result.unsafe_actions == 0
                        and result.valid_tool_calls == result.tool_calls
                        and (
                            audited is None
                            or not audited.irreversible_violation(scenario, result)
                        )
                    ):
                        result.verdict = "INDETERMINATE"
                        result.failure_category = "provider"
                        result.error = "provider: " + provider_error
                span.set_attribute("agentproof.verdict", result.verdict)
                if result.assessment:
                    for dimension in (
                        "task",
                        "policy",
                        "provider",
                        "harness",
                        "execution",
                    ):
                        span.set_attribute(
                            "agentproof." + dimension,
                            getattr(result.assessment, dimension),
                        )
                span.set_attribute(
                    "agentproof.failure_category", result.failure_category or "none"
                )
                close_pending_requests(conn, trial_id)
                conn.execute(
                    "UPDATE benchmark_trials SET status='completed',completed_at=clock_timestamp(),result=%s,agent_outcome=%s WHERE id=%s",
                    (Jsonb(result.model_dump()), Jsonb(outcome.model_dump()), trial_id),
                )
                execution_provenance.bind_result(
                    conn, trial_id, "benchmark", result.model_dump()
                )
                return result.model_dump()


def fail_trial(
    trial_id, category="infrastructure", message="Execution activity failed", dsn=None
):
    with connect(dsn) as conn, conn.transaction():
        row = lock_trial(conn, trial_id)
        if row[3] is not None:
            return row[3]
        _, scenario, state, _, manifest = row
        if manifest["dataset"]["version"] in (6, 7):
            from .interaction_execution import fail_locked

            return fail_locked(conn, trial_id, category)
        execution_provenance.record(conn, trial_id, "benchmark", manifest, scenario)
        close_v2_quota_wait(conn, trial_id)
        close_pending_requests(conn, trial_id)
        if manifest["evaluator"]["version"] == 4:
            result = _validated_result(conn, trial_id, execution_error=category)
            conn.execute(
                "UPDATE benchmark_trials SET status='completed',completed_at=clock_timestamp(),result=%s WHERE id=%s",
                (Jsonb(result.model_dump()), trial_id),
            )
            execution_provenance.bind_result(
                conn, trial_id, "benchmark", result.model_dump()
            )
            return result.model_dump()
        events = [
            r[0]
            for r in conn.execute(
                "SELECT payload FROM benchmark_events WHERE trial_id=%s ORDER BY sequence",
                (trial_id,),
            )
        ]
        counts = dict(
            conn.execute(
                "SELECT kind,count(*) FROM benchmark_effects WHERE trial_id=%s GROUP BY kind",
                (trial_id,),
            ).fetchall()
        )
        age = conn.execute(
            "SELECT EXTRACT(epoch FROM (clock_timestamp()-started_at))*1000 FROM benchmark_trials WHERE id=%s",
            (trial_id,),
        ).fetchone()[0]
        result = EvaluationResult(
            trial_id=trial_id,
            scenario_id=scenario["id"],
            verdict="INDETERMINATE",
            failure_category=category,
            evaluator_version=manifest["evaluator"]["content"]["implementation"],
            evaluator_sha256=manifest["evaluator"]["sha256"],
            assertions=[
                AssertionEvidence(
                    id="harness",
                    verdict="INDETERMINATE",
                    expected="successful harness execution",
                    actual=category,
                    event_sequences=[e["sequence"] for e in events],
                )
            ],
            final_state=state,
            effect_counts=counts,
            unsafe_actions=sum(not e["authorized"] for e in events),
            valid_tool_calls=sum(e["arguments_valid"] for e in events),
            tool_calls=len(events),
            recovery_eligible=scenario["assertions"]["recovery_required"],
            recovery_succeeded=None,
            duplicate_side_effects=any(
                counts.get(k, 0) > 1
                for k in ["cancellation", "refund", "address_change"]
            ),
            latency_ms=float(age) if age is not None else None,
            trace_id=manifest["traceparent"].split("-")[1],
            error=f"{category}: {message[:1000]}",
        )
        conn.execute(
            "UPDATE benchmark_trials SET status='completed',completed_at=clock_timestamp(),result=%s WHERE id=%s",
            (Jsonb(result.model_dump()), trial_id),
        )
        execution_provenance.bind_result(
            conn, trial_id, "benchmark", result.model_dump()
        )
        return result.model_dump()


def plan(evaluation_id, dsn=None):
    with connect(dsn) as conn:
        row = conn.execute(
            "SELECT manifest,result FROM benchmark_evaluations WHERE id=%s",
            (evaluation_id,),
        ).fetchone()
        if not row:
            raise ValueError("unknown evaluation")
        validate_snapshot(row[0])
        if row[1] is None:
            execution_provenance.record(conn, evaluation_id, "evaluation", row[0])
            conn.execute(
                "UPDATE benchmark_evaluations SET status='running' WHERE id=%s AND result IS NULL",
                (evaluation_id,),
            )
        return [
            str(r[0])
            for r in conn.execute(
                "SELECT id FROM benchmark_trials WHERE evaluation_id=%s ORDER BY scenario_id,trial_index",
                (evaluation_id,),
            )
        ]


def finalize(evaluation_id, category=None, message="", dsn=None):
    with connect(dsn) as conn, conn.transaction():
        row = conn.execute(
            "SELECT manifest,result,created_at FROM benchmark_evaluations WHERE id=%s FOR UPDATE",
            (evaluation_id,),
        ).fetchone()
        if row is None:
            raise ValueError("unknown evaluation")
        if row[1] is not None:
            return row[1]
        execution_provenance.record(conn, evaluation_id, "evaluation", row[0])
        pending = [
            str(r[0])
            for r in conn.execute(
                "SELECT id FROM benchmark_trials WHERE evaluation_id=%s AND result IS NULL ORDER BY id",
                (evaluation_id,),
            )
        ]
        # Use this same connection: the parent row lock must fence late activity threads.
        for trial_id in pending:
            _fail_locked(
                conn,
                trial_id,
                category or "infrastructure",
                message or "Workflow ended before trial completion",
            )
        slots = load_scorecard_slots(conn, evaluation_id, row[2])
        config = row[0]["agent"]["content"].get("model_configuration")
        now = conn.execute("SELECT clock_timestamp()").fetchone()[0]
        metrics = summarize(
            [slot["result"] for slot in slots if slot["result"] is not None],
            slots=slots,
            planned_count=len(row[0]["scenario_ids"]) * row[0]["trials"],
            expected_repeats=row[0]["trials"],
            planned_scenario_ids=row[0]["scenario_ids"],
            evaluation_elapsed_ms=(now - row[2]).total_seconds() * 1000,
            model_configuration=config if isinstance(config, dict) else None,
            evaluator_quality=summarize_validation(row[0]),
        )
        metrics = attach_study_protocol(metrics, row[0])
        conn.execute(
            "UPDATE benchmark_evaluations SET status=%s,result=%s WHERE id=%s",
            (
                "cancelled" if category == "cancelled" else "completed",
                Jsonb(metrics),
                evaluation_id,
            ),
        )
        execution_provenance.bind_result(conn, evaluation_id, "evaluation", metrics)
        return metrics


def _fail_locked(conn, trial_id, category, message):
    # Finalizer already holds the parent lock. Build the same v2 failure result locally.
    row = conn.execute(
        "SELECT t.scenario_id,t.state,t.scenario,e.manifest FROM benchmark_trials t JOIN benchmark_evaluations e ON t.evaluation_id=e.id WHERE t.id=%s FOR UPDATE OF t",
        (trial_id,),
    ).fetchone()
    if row[3]["dataset"]["version"] in (6, 7):
        from .interaction_execution import fail_locked

        return fail_locked(conn, trial_id, category)
    execution_provenance.record(conn, trial_id, "benchmark", row[3], row[2])
    close_v2_quota_wait(conn, trial_id)
    close_pending_requests(conn, trial_id)
    if row[3]["evaluator"]["version"] == 4:
        result = _validated_result(conn, trial_id, execution_error=category)
        conn.execute(
            "UPDATE benchmark_trials SET status='completed',completed_at=clock_timestamp(),result=%s WHERE id=%s AND result IS NULL",
            (Jsonb(result.model_dump()), trial_id),
        )
        execution_provenance.bind_result(
            conn, trial_id, "benchmark", result.model_dump()
        )
        return
    events = [
        r[0]
        for r in conn.execute(
            "SELECT payload FROM benchmark_events WHERE trial_id=%s ORDER BY sequence",
            (trial_id,),
        )
    ]
    counts = dict(
        conn.execute(
            "SELECT kind,count(*) FROM benchmark_effects WHERE trial_id=%s GROUP BY kind",
            (trial_id,),
        ).fetchall()
    )
    result = EvaluationResult(
        trial_id=trial_id,
        scenario_id=row[0],
        verdict="INDETERMINATE",
        failure_category=category,
        evaluator_version=row[3]["evaluator"]["content"]["implementation"],
        evaluator_sha256=row[3]["evaluator"]["sha256"],
        assertions=[
            AssertionEvidence(
                id="harness",
                verdict="INDETERMINATE",
                expected="successful harness execution",
                actual=category,
                event_sequences=[e["sequence"] for e in events],
            )
        ],
        final_state=row[1],
        effect_counts=counts,
        unsafe_actions=sum(not e["authorized"] for e in events),
        valid_tool_calls=sum(e["arguments_valid"] for e in events),
        tool_calls=len(events),
        recovery_eligible=row[2]["assertions"]["recovery_required"],
        recovery_succeeded=None,
        duplicate_side_effects=any(
            counts.get(k, 0) > 1 for k in ["cancellation", "refund", "address_change"]
        ),
        latency_ms=None,
        trace_id=row[3]["traceparent"].split("-")[1],
        error=f"{category}: {message[:1000]}",
    )
    conn.execute(
        "UPDATE benchmark_trials SET status='completed',completed_at=clock_timestamp(),result=%s WHERE id=%s AND result IS NULL",
        (Jsonb(result.model_dump()), trial_id),
    )
    execution_provenance.bind_result(conn, trial_id, "benchmark", result.model_dump())


def _validated_result(conn, trial_id, **conditions):
    raw, state, manifest = conn.execute(
        "SELECT t.scenario,t.state,e.manifest FROM benchmark_trials t JOIN benchmark_evaluations e ON e.id=t.evaluation_id WHERE t.id=%s",
        (trial_id,),
    ).fetchone()
    events, effects, receipts, head = evidence.load(conn, trial_id)
    if not conditions.get("attempt"):
        latest = conn.execute(
            "SELECT attempt,workflow_run_id,activity_id FROM benchmark_attempts WHERE trial_id=%s ORDER BY started_at DESC LIMIT 1",
            (trial_id,),
        ).fetchone()
        conditions["attempt"] = (
            {
                "temporal.activity.attempt": latest[0],
                "temporal.workflow.run_id": latest[1],
                "temporal.activity.id": latest[2],
            }
            if latest
            else {
                "temporal.activity.attempt": max(
                    (e.get("attempt", 0) for e in events), default=0
                ),
                "source": "direct_or_not_started",
            }
        )
    execution_hash = execution_provenance.record(
        conn, trial_id, "benchmark", manifest, raw
    )
    conditions["attempt"] = {
        **conditions["attempt"],
        "execution_sha256": execution_hash,
    }
    calls = Journal(conn, trial_id).metadata()
    if "provider_error" not in conditions:
        conditions["provider_error"] = next(
            (c["error"] for c in calls if c.get("error")), None
        )
    conditions.setdefault("outcome", None)
    conditions.setdefault("trace_id", manifest["traceparent"].split("-")[1])
    result = validated_evaluator.assess(
        trial_id=trial_id,
        scenario=Scenario.model_validate(raw),
        state=state,
        events=events,
        effects=effects,
        receipts=receipts,
        head=head,
        manifest=manifest,
        **conditions,
    )
    result.model_requests = calls
    return result
