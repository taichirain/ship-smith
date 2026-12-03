"""Read-only tracking, target-safe cursor and local wait-limit contracts."""

from unittest.mock import ANY, MagicMock, call

import pytest

from shipsmith_cli import tracking
from shipsmith_cli.config import CliError


ID = 123
DETAIL = f"/deployments/{ID}/detail"
LOGS = f"/deployments/{ID}/logs"


def detail(state="running", targets=1):
    return {"id": ID, "status": state, "targets": [{"id": i} for i in range(targets)]}


def row(seq, content=None):
    return {"seq": seq, "phase": "build", "content": content or f"line-{seq}"}


@pytest.fixture
def clock(monkeypatch):
    class Clock:
        now = 0.0

        def monotonic(self):
            return self.now

        def sleep(self, seconds):
            self.now += seconds

    clock = Clock()
    monkeypatch.setattr(tracking.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(tracking.time, "sleep", clock.sleep)
    return clock


def run_track(client, *, follow=True, **kwargs):
    emitted_logs, emitted_states = [], []
    result = tracking.track(client, ID, follow=follow, timeout=10, interval=1,
                            emit_log=emitted_logs.append, emit_state=emitted_states.append, **kwargs)
    return result, emitted_logs, emitted_states


def test_paginate_more_than_one_thousand_including_seq_zero_and_deduplicate(clock):
    client = MagicMock()
    first = [row(i) for i in range(1000)]
    # A repeated boundary row is defensively ignored rather than emitted twice.
    second = [row(999), row(1000), row(1001)]
    client.request.side_effect = [first, second]
    emitted = []
    assert tracking.drain_logs(client, ID, -1, emitted.append, deadline=10) == 1001
    assert [entry["seq"] for entry in emitted] == list(range(1002))
    assert client.request.call_args_list == [
        call("GET", LOGS, params={"limit": 1000}, timeout=ANY),
        call("GET", LOGS, params={"limit": 1000, "after_seq": 999}, timeout=ANY),
    ]


def test_full_page_is_drained_before_next_status_poll_and_terminal_backfill(clock):
    client = MagicMock()
    running, success = detail(), detail("success")
    client.request.side_effect = [running, [row(i) for i in range(1000)], [row(1000)],
                                  success, [row(1001)], [row(1002, "late final log")]]
    result, logs, states = run_track(client)
    assert result == success
    assert [entry["seq"] for entry in logs] == list(range(1003))
    assert states == [running, success]
    assert client.request.call_args_list == [
        call("GET", DETAIL, timeout=ANY),
        call("GET", LOGS, params={"limit": 1000}, timeout=ANY),
        call("GET", LOGS, params={"limit": 1000, "after_seq": 999}, timeout=ANY),
        call("GET", DETAIL, timeout=ANY),
        call("GET", LOGS, params={"limit": 1000, "after_seq": 1000}, timeout=ANY),
        call("GET", LOGS, params={"limit": 1000, "after_seq": 1001}, timeout=ANY),
    ]


@pytest.mark.parametrize("state", ["success", "rolled_back", "failed", "rollback_failed", "cancelled", "blocked"])
def test_all_terminal_states_return_after_final_log_pull(clock, state):
    client = MagicMock()
    finished = detail(state)
    client.request.side_effect = [finished, [row(0)], [row(1)]]
    result, logs, states = run_track(client)
    assert result == finished
    assert logs == [row(0), row(1)]
    assert states == [finished]
    assert clock.now == 0
    assert all(c.args[0] == "GET" for c in client.request.call_args_list)


@pytest.mark.parametrize("state", ["queued", "running"])
def test_snapshot_does_not_wait_for_active_deployment(clock, state):
    client = MagicMock()
    active = detail(state)
    client.request.side_effect = [active, [row(0)]]
    result, logs, states = run_track(client, follow=False)
    assert result == active and logs == [row(0)] and states == [active]
    assert clock.now == 0
    assert client.request.call_count == 2


def test_repeated_state_is_emitted_only_once_but_logs_continue(clock):
    client = MagicMock()
    client.request.side_effect = [detail("queued"), [], detail("queued"), [],
                                  detail("running"), [row(0)], detail("success"), [], []]
    _, logs, states = run_track(client)
    assert [state["status"] for state in states] == ["queued", "running", "success"]
    assert logs == [row(0)]
    assert clock.now == 3


@pytest.mark.parametrize("state", [None, "future_status", "SUCCESS", "", 42])
def test_unknown_status_never_reports_success(clock, state):
    client = MagicMock()
    client.request.side_effect = [detail(state), []]
    with pytest.raises(CliError, match="Unknown deployment status"):
        run_track(client)
    assert all(c.args[0] == "GET" for c in client.request.call_args_list)


@pytest.mark.parametrize("targets", [0, 2, 3])
@pytest.mark.parametrize("follow", [False, True])
def test_logs_rejects_non_single_target_before_reading_cursor(clock, targets, follow):
    client = MagicMock()
    client.request.return_value = detail(targets=targets)
    with pytest.raises(CliError, match="exactly one target"):
        run_track(client, follow=follow)
    client.request.assert_called_once_with("GET", DETAIL, timeout=ANY)


@pytest.mark.parametrize("targets", [0, 2])
def test_deploy_multi_target_falls_back_to_status_only(clock, targets):
    client = MagicMock()
    running, success = detail(targets=targets), detail("success", targets=targets)
    client.request.side_effect = [running, success]
    result, logs, states = run_track(client, allow_multi=True)
    assert result == success and logs == [] and states == [running, success]
    assert client.request.call_args_list == [call("GET", DETAIL, timeout=ANY), call("GET", DETAIL, timeout=ANY)]


def test_explicit_status_only_tracking_never_fetches_logs(clock):
    client = MagicMock()
    client.request.side_effect = [detail(targets=2), detail("failed", targets=2)]
    result, logs, _ = run_track(client, logs=False)
    assert result["status"] == "failed" and logs == []
    assert all(c.args == ("GET", DETAIL) for c in client.request.call_args_list)


def test_timeout_uses_local_deadline_without_cancelling_remote_task(clock):
    client = MagicMock()
    client.request.side_effect = lambda method, path, **kwargs: detail() if path == DETAIL else []
    with pytest.raises(tracking.WaitTimeout, match=r"#123.*continues"):
        tracking.track(client, ID, follow=True, timeout=2.5, interval=2,
                       emit_log=lambda _: None, emit_state=lambda _: None)
    assert clock.now == 2.5
    assert all(c.args[0] == "GET" for c in client.request.call_args_list)


def test_timeout_is_checked_between_full_log_pages(clock):
    client = MagicMock()

    def page(*args, **kwargs):
        clock.now = 10
        return [row(i) for i in range(1000)]

    client.request.side_effect = page
    with pytest.raises(tracking.WaitTimeout):
        tracking.drain_logs(client, ID, -1, lambda _: None, deadline=1)
    client.request.assert_called_once()


def test_interrupt_propagates_without_remote_mutation(clock, monkeypatch):
    client = MagicMock()
    client.request.side_effect = [detail(), []]
    monkeypatch.setattr(tracking.time, "sleep", MagicMock(side_effect=KeyboardInterrupt))
    with pytest.raises(KeyboardInterrupt):
        run_track(client)
    assert client.request.call_count == 2
    assert all(c.args[0] == "GET" for c in client.request.call_args_list)


def test_transport_failure_is_not_swallowed_or_retried(clock):
    client = MagicMock()
    client.request.side_effect = [detail(), CliError("Core unavailable")]
    with pytest.raises(CliError, match="Core unavailable"):
        run_track(client)
    assert client.request.call_count == 2


@pytest.mark.parametrize("payload", [{}, None, [{"content": "no seq"}], [{"seq": "0"}]])
def test_invalid_log_response_is_a_cli_error(clock, payload):
    client = MagicMock()
    client.request.return_value = payload
    with pytest.raises(CliError, match="Invalid log"):
        tracking.drain_logs(client, ID, -1, lambda _: None)


def test_nonadvancing_full_page_fails_instead_of_looping(clock):
    client = MagicMock()
    client.request.return_value = [row(5)] * 1000
    with pytest.raises(CliError, match="cursor did not advance"):
        tracking.drain_logs(client, ID, 5, lambda _: None)
    client.request.assert_called_once()


@pytest.mark.parametrize("phase", ["initial_detail", "terminal_detail", "terminal_logs"])
@pytest.mark.parametrize("finish_time", [10, 11])
def test_http_response_at_or_after_deadline_is_timeout_even_if_terminal(clock, phase, finish_time):
    client = MagicMock()
    calls = []
    states = []

    def request(method, path, **kwargs):
        calls.append(path)
        if phase == "initial_detail":
            clock.now = finish_time
            return detail("success")
        if phase == "terminal_detail":
            if len(calls) == 1:
                return detail()
            clock.now = finish_time
            return detail("success")
        if len(calls) == 1:
            return detail("success")
        if len(calls) == 3:
            clock.now = finish_time
        return []

    client.request.side_effect = request
    with pytest.raises(tracking.WaitTimeout, match=r"#123.*continues"):
        tracking.track(client, ID, follow=True, timeout=10, interval=1,
                       logs=phase != "terminal_detail", emit_log=lambda _: None,
                       emit_state=states.append)
    assert len(calls) == {"initial_detail": 1, "terminal_detail": 2, "terminal_logs": 3}[phase]
    if phase != "terminal_logs":
        assert all(state["status"] != "success" for state in states)
    assert all(c.args[0] == "GET" for c in client.request.call_args_list)


@pytest.mark.parametrize("timeout", [0.5, 45])
def test_initial_http_timeout_is_capped_by_remaining_wait_budget(clock, timeout):
    client = MagicMock()
    client.request.return_value = detail("success")
    tracking.track(client, ID, follow=True, timeout=timeout, interval=1, logs=False,
                   emit_log=lambda _: None, emit_state=lambda _: None)
    client.request.assert_called_once_with("GET", DETAIL, timeout=min(30, timeout))


def test_each_http_request_receives_reduced_remaining_budget(clock):
    client = MagicMock()
    calls = []

    def request(method, path, **kwargs):
        calls.append(path)
        clock.now += 0.5
        return detail("success") if path == DETAIL else []

    client.request.side_effect = request
    run_track(client)
    assert calls == [DETAIL, LOGS, LOGS]
    assert [c.kwargs["timeout"] for c in client.request.call_args_list] == [10, 9.5, 9]


@pytest.mark.parametrize("finish_time,expected", [(0.5, CliError), (10, tracking.WaitTimeout)])
def test_http_failure_after_wait_expiry_is_reported_as_timeout(clock, finish_time, expected):
    client = MagicMock()

    def request(*args, **kwargs):
        clock.now = finish_time
        raise CliError("Network request timed out")

    client.request.side_effect = request
    with pytest.raises(expected) as caught:
        run_track(client)
    assert type(caught.value) is expected
    client.request.assert_called_once_with("GET", DETAIL, timeout=10)
