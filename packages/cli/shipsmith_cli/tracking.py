"""Read-only deployment tracking. Never retries a deployment submission."""

import time
from typing import Callable

from .config import CliError


SUCCESS = {"success", "rolled_back"}
FAILURE = {"failed", "rollback_failed", "cancelled", "blocked"}
ACTIVE = {"queued", "running"}


class WaitTimeout(CliError):
    """The local wait expired; the remote task was not cancelled."""


def read(client, path, deployment_id, deadline, **kwargs):
    def remaining():
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            raise WaitTimeout(f"Wait timed out; deployment #{deployment_id} continues on the server.")
        return seconds

    budget = min(30.0, remaining())
    try:
        response = client.request("GET", path, timeout=budget, **kwargs)
    except CliError:
        remaining()  # Report the wait limit, not a generic network error, if expired.
        raise
    remaining()  # A terminal response after the deadline is not on-time success.
    return response


def terminal(deployment: dict) -> bool:
    if not isinstance(deployment, dict):
        raise CliError("Invalid deployment response from Core.")
    state = deployment.get("status")
    if not isinstance(state, str) or state not in SUCCESS | FAILURE | ACTIVE:
        raise CliError(f"Unknown deployment status: {state!r}; inspect it in the Web Panel.")
    return state not in ACTIVE


def supports_feed(detail: dict) -> bool:
    return type(detail.get("log_cursor_version")) is int and detail["log_cursor_version"] == 1


def drain_logs(client, deployment_id: int, cursor: int, emit: Callable[[dict], None],
               deadline: float | None = None) -> int:
    """Single-target seq cursor. Multi-target must be rejected by caller."""
    while True:
        if deadline is not None and time.monotonic() >= deadline:
            raise WaitTimeout(f"Wait timed out; deployment #{deployment_id} continues on the server.")
        params = {"limit": 1000}
        if cursor >= 0:
            params["after_seq"] = cursor
        if deadline is None:
            rows = client.request("GET", f"/deployments/{deployment_id}/logs", params=params)
        else:
            rows = read(client, f"/deployments/{deployment_id}/logs", deployment_id, deadline, params=params)
        if not isinstance(rows, list):
            raise CliError("Invalid log response from Core.")
        previous = cursor
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("seq"), int):
                raise CliError("Invalid log entry from Core.")
            if row["seq"] > cursor:
                emit(row)
                cursor = row["seq"]
        if len(rows) < 1000:
            return cursor
        if cursor <= previous:
            raise CliError("Log cursor did not advance; use the Web Panel to inspect logs.")


def drain_feed(client, deployment_id: int, cursor: int, emit: Callable[[dict], None],
               deadline: float) -> int:
    """Consume immutable, per-deployment ingestion events, never Agent seq."""
    while True:
        page = read(client, f"/deployments/{deployment_id}/logs/feed", deployment_id, deadline,
                    params={"after_cursor": cursor, "limit": 1000})
        if not isinstance(page, dict) or not isinstance(page.get("items"), list):
            raise CliError("Invalid log feed response from Core.")
        next_cursor = page.get("next_cursor")
        more = page.get("has_more")
        if type(next_cursor) is not int or type(more) is not bool:
            raise CliError("Invalid log feed cursor from Core.")
        previous = cursor
        for row in page["items"]:
            if (not isinstance(row, dict) or type(row.get("cursor")) is not int
                    or row["cursor"] <= cursor or type(row.get("seq")) is not int):
                raise CliError("Invalid or non-advancing log feed entry from Core.")
            cursor = row["cursor"]
        if next_cursor != cursor or (more and cursor <= previous):
            raise CliError("Invalid or non-advancing log feed cursor from Core.")
        for row in page["items"]:
            emit(row)
        if not more:
            return cursor


def track(client, deployment_id: int, *, follow: bool, timeout: float, interval: float,
          emit_log: Callable[[dict], None], emit_state: Callable[[dict], None],
          logs: bool = True, allow_multi: bool = False, after_cursor: int = 0) -> dict:
    deadline = time.monotonic() + timeout
    detail = read(client, f"/deployments/{deployment_id}/detail", deployment_id, deadline)
    terminal(detail)
    if not isinstance(detail.get("targets"), list):
        raise CliError("Invalid deployment targets response from Core.")
    event_feed = supports_feed(detail)
    if after_cursor and not event_feed:
        raise CliError("This Core has no ingestion cursor support; upgrade Core before using --after-cursor.")
    if len(detail.get("targets", [])) != 1 and logs and not event_feed:
        if not allow_multi:
            raise CliError("Log cursors require exactly one target; use logs --download for a complete snapshot.")
        logs = False
    cursor = after_cursor if event_feed else -1
    drain = drain_feed if event_feed else drain_logs
    last_state = None
    while True:
        if time.monotonic() >= deadline:
            raise WaitTimeout(f"Wait timed out; deployment #{deployment_id} continues on the server.")
        done = terminal(detail)
        if logs:
            cursor = drain(client, deployment_id, cursor, emit_log, deadline)
        state = detail.get("status")
        if state != last_state:
            emit_state(detail)
            last_state = state
        if done:
            # Read again after observing final state, for logs delivered with the result.
            if logs:
                cursor = drain(client, deployment_id, cursor, emit_log, deadline)
            return dict(detail, log_cursor=cursor) if event_feed else detail
        if not follow:
            return dict(detail, log_cursor=cursor) if event_feed else detail
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise WaitTimeout(f"Wait timed out; deployment #{deployment_id} continues on the server.")
        time.sleep(min(interval, remaining))
        detail = read(client, f"/deployments/{deployment_id}/detail", deployment_id, deadline)
