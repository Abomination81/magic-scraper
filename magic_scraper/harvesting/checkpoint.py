"""Creation and validation of the persisted collection state."""

import math

from ..models import utcnow
from ..recipes import initial_body, initial_plan


def expected_count(state):
    expected = state["plan"]["expected_count"]
    return state["source_total"] if expected is None else expected


def initial_state(recipe, body, identity):
    plan = initial_plan(recipe, body)
    return dict(
        schema_version=1,
        recipe_hash=identity,
        plan=plan,
        next_url=plan["url"],
        next_body=initial_body(plan, body),
        status="partial",
        reason="not_started",
        row_count=0,
        records_bytes=0,
        page_count=0,
        duplicates=0,
        failure_count=0,
        source_total=None,
        snapshot=None,
        snapshot_initialized=False,
        retry_after_at=0,
        created_at=utcnow(),
        terminal_reason="",
        resume_anchor_checks=0,
    )


def validate_state(state):
    plan = state.get("plan")
    if (
        not isinstance(plan, dict)
        or not isinstance(plan.get("key_paths"), list)
        or not {"url", "pagination", "expected_count", "snapshot_path"} <= plan.keys()
    ):
        raise ValueError("Invalid collection checkpoint plan")
    retry_at = state.get("retry_after_at")
    if (
        not {"source_total", "snapshot", "snapshot_initialized", "next_url", "reason", "terminal_reason"}
        <= state.keys()
        or type(retry_at) not in (int, float)
        or not 0 <= retry_at < math.inf
        or any(
            type(state.get(k)) is not int or state[k] < 0 for k in ("failure_count", "resume_anchor_checks")
        )
    ):
        raise ValueError("Invalid collection checkpoint state")
    status = state.get("status")
    url = state.get("next_url")
    if status in ("complete", "incomplete"):
        expected = expected_count(state)
        mismatch = expected is not None and state.get("row_count") != expected
        if not state.get("page_count") or url is not None or (status == "incomplete") != mismatch:
            raise ValueError("Invalid terminal collection checkpoint")
    elif status not in ("partial", "failed") or not isinstance(url, str) or not url:
        raise ValueError("Invalid collection checkpoint status or continuation")
