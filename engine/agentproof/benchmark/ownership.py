"""Bind service activities to stored ownership and the parent workflow identity."""

import asyncio
import os
from functools import wraps

from temporalio import activity
from temporalio.exceptions import ApplicationError

from ..database import connect


def verify_binding(resource, is_trial, workflow_id, dsn=None):
    with connect(dsn) as conn:
        row = conn.execute(
            "SELECT evaluation_id,project_id FROM execution_ownership(%s,%s)",
            (resource, is_trial),
        ).fetchone()
    if not row or workflow_id != "benchmark-" + str(row[0]):
        raise ValueError("execution ownership mismatch")
    if os.getenv("AGENTPROOF_AUTH_MODE") == "oidc" and (
        row[1] is None or str(row[1]) == "00000000-0000-0000-0000-000000000002"
    ):
        raise ValueError("hosted execution requires owned evaluation")
    return str(row[1]) if row[1] else None


def ownership_guard(function):
    @wraps(function)
    async def guarded(value):
        if os.getenv("AGENTPROOF_AUTH_MODE") != "oidc":
            return await function(value)
        is_trial = function.__name__ not in {"benchmark_plan", "benchmark_finalize"}
        resource = value
        if isinstance(value, dict):
            resource = value.get("trial_id" if is_trial else "evaluation_id")
        try:
            await asyncio.to_thread(
                verify_binding, resource, is_trial, activity.info().workflow_id
            )
        except ValueError:
            raise ApplicationError(
                "execution ownership mismatch",
                type="OwnershipMismatch",
                non_retryable=True,
            ) from None
        return await function(value)

    return guarded
