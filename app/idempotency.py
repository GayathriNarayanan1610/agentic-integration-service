"""Server-side idempotency keys.

The key for a side-effecting action is derived from the *source event* (the
support request's external_id) and the action name. It is never taken from the
LLM: a model that hallucinates, varies or omits a key must not be able to
create a duplicate, and a prompt-injected key must not be able to collide with
another customer's ticket.
"""
from __future__ import annotations

import hashlib


def action_key(action: str, external_id: str) -> str:
    """Deterministic key for one action on one source event.

    Same (action, external_id) -> same key, across retries, resumes, restarts,
    replicas and repeated API submissions.
    """
    if not external_id:
        raise ValueError("external_id is required to derive an idempotency key")
    digest = hashlib.sha256(f"{action}\x1f{external_id}".encode()).hexdigest()[:40]
    return f"{action}:{digest}"
