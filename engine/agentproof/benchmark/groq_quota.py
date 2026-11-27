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
