"""Fail-closed admission for an owner-confirmed Free-tier Groq study.

The account limits are private operator input. A model-list API response cannot
establish billing tier or organization quota. This deliberately spends no quota
again during the three-minute study, even when a minute window resets.
"""

import hashlib
import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path


class FreeQuotaUnavailable(ValueError):
    pass


class FreeQuotaExceeded(ValueError):
    pass


MODELS = frozenset({"openai/gpt-oss-20b", "openai/gpt-oss-120b"})
LIMITS = ("rpm", "rpd", "tpm", "tpd")


def load_free_quota_v2(now=None):
    """Read private Free-tier evidence including mandatory shared limits."""
    path = os.environ.get("AGENTPROOF_GROQ_FREE_QUOTA_PATH")
    key = os.environ.get("GROQ_API_KEY")
    if not path or not key:
        raise FreeQuotaUnavailable("Free-tier quota evidence is unavailable")
    try:
        source = Path(path)
        if source.stat().st_mode & 0o077:
            raise FreeQuotaUnavailable("Free-tier quota file is not private")
        data = json.loads(source.read_text())
        checked = datetime.fromisoformat(data["verified_at"])
        current = now or datetime.now(UTC)
        if checked.tzinfo is None or not timedelta(0) <= current - checked <= timedelta(
            minutes=15
        ):
            raise FreeQuotaUnavailable("Free-tier quota evidence is stale")
        if (
            data.get("schema_version") != "groq-free-quota-v2"
            or data.get("tier") != "free"
            or data.get("exclusive_use") is not True
            or data.get("key_sha256") != hashlib.sha256(key.encode()).hexdigest()
            or set(data.get("models", {})) != MODELS
            or type(data.get("shared")) is not dict
        ):
            raise FreeQuotaUnavailable(
                "Free-tier quota evidence does not match the key"
            )
        for cap in (*data["models"].values(), data["shared"]):
            for field in LIMITS:
                value = cap.get(field)
                remaining = cap.get("remaining_" + field)
                if (
                    type(value) is not int
                    or value <= 0
                    or type(remaining) is not int
                    or not 0 <= remaining <= value
                ):
                    raise FreeQuotaUnavailable("Free-tier quota limits are incomplete")
            for field in ("itpm", "otpm"):
                if field not in cap or (
                    cap[field] is not None
                    and (type(cap[field]) is not int or cap[field] <= 0)
                ):
                    raise FreeQuotaUnavailable(
                        "Free-tier split quota status is missing"
                    )
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        if isinstance(error, FreeQuotaUnavailable):
            raise
        raise FreeQuotaUnavailable("Free-tier quota evidence is unavailable") from None
    return {"models": data["models"], "shared": data["shared"], "verified_at": checked}


def rolling_admission(
    model, request_tokens, events, limits, now, deadline, cooldown=None
):
    """Compute the earliest safe v2 admission from durable request rows.

    This pure calculation never dispatches or sleeps. Callers must load events
    and reserve under the same study row lock, then use a workflow timer for a
    returned future time. Every request counts against model and shared caps.
    """
    if (
        model not in MODELS
        or type(request_tokens) is not int
        or request_tokens < 0
        or now.tzinfo is None
        or deadline.tzinfo is None
        or set(limits) != {"models", "shared", "verified_at"}
        or set(limits["models"]) != MODELS
    ):
        raise FreeQuotaUnavailable("invalid rolling quota input")
    checked = limits["verified_at"]
    if checked.tzinfo is None or checked > now:
        raise FreeQuotaUnavailable("invalid quota observation time")
    ready = max(now, cooldown) if cooldown is not None else now

    def earliest(cap, selected, field, interval, quantity):
        nonlocal ready
        maximum = cap[field]
        if type(maximum) is not int or maximum <= 0 or quantity > maximum:
            raise FreeQuotaExceeded("request exceeds a Free-tier quota limit")
        remaining = cap.get("remaining_" + field)
        if type(remaining) is not int or not 0 <= remaining <= maximum:
            raise FreeQuotaUnavailable("remaining Free-tier quota is unavailable")
        debt = maximum - remaining
        charges = [(checked + interval, debt)] if debt else []
        for event in selected:
            when = event["created_at"]
            if when.tzinfo is None or when > now:
                raise FreeQuotaUnavailable("invalid request journal time")
            amount = (
                1
                if field in ("rpm", "rpd")
                else event["observed_tokens"]
                if event["state"] in ("known", "rejected")
                else event["reserved_tokens"]
            )
            if type(amount) is not int or amount < 0:
                raise FreeQuotaUnavailable("invalid request journal usage")
            charges.append((when + interval, amount))
        cursor = ready
        for expiry, amount in sorted(charges):
            if expiry <= cursor:
                continue
            total = sum(value for end, value in charges if end > cursor)
            if total + quantity <= maximum:
                break
            cursor = expiry
        if sum(value for end, value in charges if end > cursor) + quantity > maximum:
            raise FreeQuotaExceeded("Free-tier quota cannot admit request")
        ready = max(ready, cursor)

    for name, cap in ((model, limits["models"][model]), (None, limits["shared"])):
        selected = [e for e in events if name is None or e["model"] == name]
        for field, interval, quantity in (
            ("rpm", timedelta(seconds=60), 1),
            ("rpd", timedelta(days=1), 1),
            ("tpm", timedelta(seconds=60), request_tokens),
            ("tpd", timedelta(days=1), request_tokens),
        ):
            earliest(cap, selected, field, interval, quantity)
        for field in ("itpm", "otpm"):
            separate = cap.get(field)
            if separate is not None and request_tokens > separate:
                raise FreeQuotaExceeded("request exceeds a Free-tier split token limit")
    if ready >= deadline:
        raise FreeQuotaExceeded("study deadline cannot accommodate quota wait")
    return ready


def load_free_quota(now=None):
    """Require fresh, key-bound owner evidence before a real study dispatch."""
    path = os.environ.get("AGENTPROOF_GROQ_FREE_QUOTA_PATH")
    key = os.environ.get("GROQ_API_KEY")
    if not path or not key:
        raise FreeQuotaUnavailable("Free-tier quota evidence is unavailable")
    source = Path(path)
    try:
        if source.stat().st_mode & 0o077:
            raise FreeQuotaUnavailable("Free-tier quota file is not private")
        data = json.loads(source.read_text())
        checked = datetime.fromisoformat(data["verified_at"])
        current = now or datetime.now(UTC)
        if checked.tzinfo is None or not timedelta(0) <= current - checked <= timedelta(
            minutes=15
        ):
            raise FreeQuotaUnavailable("Free-tier quota evidence is stale")
        if (
            data.get("schema_version") != "groq-free-quota-v1"
            or data.get("tier") != "free"
            or data.get("exclusive_use") is not True
            or data.get("key_sha256") != hashlib.sha256(key.encode()).hexdigest()
            or set(data.get("models", {})) != MODELS
        ):
            raise FreeQuotaUnavailable(
                "Free-tier quota evidence does not match the key"
            )
        for limits in data["models"].values():
            for field in (*LIMITS, "remaining_rpd", "remaining_tpd", "remaining_tpm"):
                value = limits.get(field)
                if (
                    type(value) is not int
                    or value < 0
                    or (field in LIMITS and value == 0)
                ):
                    raise FreeQuotaUnavailable("Free-tier quota limits are incomplete")
            for field in ("itpm", "otpm"):
                if field not in limits:
                    raise FreeQuotaUnavailable(
                        "Free-tier input/output limit status is missing"
                    )
                value = limits.get(field)
                if value is not None and (type(value) is not int or value <= 0):
                    raise FreeQuotaUnavailable(
                        "Free-tier input/output limit is invalid"
                    )
            if any(
                limits["remaining_" + field] > limits[field]
                for field in ("rpd", "tpd", "tpm")
            ):
                raise FreeQuotaUnavailable(
                    "Free-tier remaining quota exceeds its limit"
                )
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        if isinstance(error, FreeQuotaUnavailable):
            raise
        raise FreeQuotaUnavailable("Free-tier quota evidence is unavailable") from None
    return data["models"]


def check_free_quota(model, used_requests, used_tokens, request_tokens, limits):
    """Use the lesser of account limits and remaining quota for this study.

    Total reserved tokens also bound input and output independently. Known
    usage may release only the difference between its reservation and actual
    total; unknown usage keeps the full reservation.
    """
    if (
        model not in MODELS
        or type(used_requests) is not int
        or type(used_tokens) is not int
        or type(request_tokens) is not int
        or min(used_requests, used_tokens, request_tokens) < 0
    ):
        raise FreeQuotaUnavailable("invalid Free-tier quota admission input")
    cap = limits[model]
    next_requests = used_requests + 1
    next_tokens = used_tokens + request_tokens
    if next_requests > min(cap["rpm"], cap["rpd"], cap["remaining_rpd"]):
        raise FreeQuotaExceeded("Free-tier request quota would be exceeded")
    token_caps = [cap["tpm"], cap["tpd"], cap["remaining_tpm"], cap["remaining_tpd"]]
    token_caps += [cap[k] for k in ("itpm", "otpm") if cap.get(k) is not None]
    if next_tokens > min(token_caps):
        raise FreeQuotaExceeded("Free-tier token quota would be exceeded")
