"""First-page inference and pagination for generic API collections."""

from ..recipes import body_continuation, continuation, initial_body, learn_plan, query_set


def first_page_plan(plan, data, headers, body, template):
    plan = learn_plan(plan, data, headers, body=body)
    if plan["pagination"] != "cursor":
        return plan, None

    # A captured cursor may start in the middle. Learn its contract, then request the beginning.
    if body is not None:
        beginning = initial_body(plan, template)
        if beginning != body:
            return plan, {"next_body": beginning}
    else:
        beginning = query_set(plan["url"], plan["cursor_param"], None)
        if beginning != plan["url"]:
            plan["url"] = beginning
            return plan, {"next_url": beginning}
    return plan, None


def next_page(plan, data, observation, body, row_count, meta, *, collected):
    if body is None:
        next_url, terminal = continuation(plan, data, observation.headers, observation.url, row_count, meta)
        next_body = None
    else:
        next_url, next_body, terminal = body_continuation(plan, data, observation.url, body, row_count, meta)
    expected = plan["expected_count"] if plan["expected_count"] is not None else meta["total"]
    if expected is not None and collected > expected:
        raise ValueError("collected_records_exceed_expected_count")
    if expected is not None and collected == expected and plan["pagination"] in ("offset", "page"):
        if meta["has_more"] is True:
            raise ValueError("count_reached_but_source_reports_more")
        return None, None, "count_reached"
    return next_url, next_body, terminal
