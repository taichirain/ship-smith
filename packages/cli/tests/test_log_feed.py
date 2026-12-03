"""Ingestion-cursor contracts; all Core responses are local mocks."""

import importlib
import io
import json
from unittest.mock import ANY, MagicMock, call

import pytest

from shipsmith_cli import tracking
from shipsmith_cli.config import CliError


cli = importlib.import_module("shipsmith_cli.main")
ID = 123
DETAIL = f"/deployments/{ID}/detail"
FEED = f"/deployments/{ID}/logs/feed"
LEGACY = f"/deployments/{ID}/logs"


def detail(state="running", targets=2, version=1):
    return {"id": ID, "status": state,
            "targets": [{"id": i + 1} for i in range(targets)],
            "log_cursor_version": version}


def row(cursor, seq=0, target=1, log_id=None, **kwargs):
    return {"id": cursor if log_id is None else log_id, "cursor": cursor,
            "seq": seq, "deployment_target_id": target,
            "phase": "build", "content": f"event-{cursor}", **kwargs}


def page(items=(), *, cursor=None, more=False):
    items = list(items)
    return {"items": items,
            "next_cursor": items[-1]["cursor"] if cursor is None and items else (cursor or 0),
            "has_more": more}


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


def run_track(client, *, follow=False, **kwargs):
    logs, states = [], []
    result = tracking.track(client, ID, follow=follow, timeout=10, interval=1,
                            emit_log=logs.append, emit_state=states.append, **kwargs)
    return result, logs, states


@pytest.fixture
def harness(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.delenv("SHIPSMITH_URL", raising=False)
    monkeypatch.delenv("SHIPSMITH_TOKEN", raising=False)
    monkeypatch.setattr(cli.sys, "stdin", io.StringIO())
    monkeypatch.setattr(cli, "resolve_connection", lambda *a, **kw: (
        "https://core.example/api/v1", "test-token"))
    client = MagicMock()
    client.__enter__.return_value = client
    factory = MagicMock(return_value=client)
    monkeypatch.setattr(cli, "ApiClient", factory)
    return client, factory


def test_feed_paginates_by_cursor_not_seq_or_page_length(clock):
    client = MagicMock()
    first = [row(i + 1, seq=1000 - i, target=1 + i % 2) for i in range(1000)]
    second = [row(1001, seq=0), row(1003, seq=0, target=2)]
    client.request.side_effect = [detail(), page(first, more=True), page(second)]
    result, logs, states = run_track(client)
    assert logs == first + second
    assert result == dict(detail(), log_cursor=1003)
    assert states == [detail()]
    assert client.request.call_args_list == [
        call("GET", DETAIL, timeout=ANY),
        call("GET", FEED, params={"after_cursor": 0, "limit": 1000}, timeout=ANY),
        call("GET", FEED, params={"after_cursor": 1000, "limit": 1000}, timeout=ANY),
    ]


def test_short_page_with_has_more_is_drained_before_status_poll(clock):
    client = MagicMock()
    first, second = row(2), row(5)
    client.request.side_effect = [detail(), page([first], more=True), page([second]),
                                  detail("success"), page(cursor=5), page(cursor=5)]
    result, logs, states = run_track(client, follow=True)
    assert logs == [first, second] and result["log_cursor"] == 5
    assert [entry["status"] for entry in states] == ["running", "success"]
    assert [c.args[1] for c in client.request.call_args_list] == [
        DETAIL, FEED, FEED, DETAIL, FEED, FEED]


def test_full_page_without_has_more_does_not_guess_another_page(clock):
    client = MagicMock()
    client.request.side_effect = [detail(), page([row(i) for i in range(1, 1001)])]
    result, logs, _ = run_track(client)
    assert len(logs) == 1000 and result["log_cursor"] == 1000
    assert client.request.call_count == 2


@pytest.mark.parametrize("cursor", [0, 17])
def test_empty_feed_preserves_resume_cursor(clock, cursor):
    client = MagicMock()
    client.request.side_effect = [detail(), page(cursor=cursor)]
    result, logs, _ = run_track(client, after_cursor=cursor)
    assert result["log_cursor"] == cursor and logs == []
    assert client.request.call_args == call(
        "GET", FEED, params={"after_cursor": cursor, "limit": 1000}, timeout=ANY)


@pytest.mark.parametrize("targets", [0, 1, 2, 4])
@pytest.mark.parametrize("allow_multi", [False, True])
def test_supported_feed_does_not_reject_or_suppress_any_target_count(clock, targets, allow_multi):
    client = MagicMock()
    event = row(1)
    client.request.side_effect = [detail(targets=targets), page([event])]
    result, logs, _ = run_track(client, allow_multi=allow_multi)
    assert logs == [event] and result["log_cursor"] == 1
    assert client.request.call_args.args[1] == FEED


def test_duplicate_cross_target_seq_late_seq_and_same_log_revision_are_all_events(clock):
    client = MagicMock()
    events = [row(1, seq=50, target=1, log_id=101),
              row(2, seq=50, target=2, log_id=102),
              row(3, seq=0, target=1, log_id=103),
              row(4, seq=50, target=1, log_id=101, content="revised old log")]
    client.request.side_effect = [detail(), page(events[:2], more=True), page(events[2:])]
    result, logs, _ = run_track(client)
    assert logs == events and result["log_cursor"] == 4
    assert logs[0]["id"] == logs[-1]["id"] == 101


@pytest.mark.parametrize("state", ["success", "rolled_back", "failed", "rollback_failed", "cancelled", "blocked"])
def test_terminal_state_has_final_pull_for_new_cursor_even_with_low_seq(clock, state):
    client = MagicMock()
    first, late = row(10, seq=99), row(11, seq=0, target=2)
    client.request.side_effect = [detail(state), page([first]), page([late])]
    result, logs, states = run_track(client)
    assert result == dict(detail(state), log_cursor=11)
    assert logs == [first, late] and states == [detail(state)]
    assert clock.now == 0
    assert client.request.call_args_list[-1] == call(
        "GET", FEED, params={"after_cursor": 10, "limit": 1000}, timeout=ANY)


@pytest.mark.parametrize("bad_page", [
    None, [], {}, {"items": None, "next_cursor": 0, "has_more": False},
    {"items": [], "next_cursor": 0},
    page(cursor="0"), page(cursor=True), page(cursor=-1),
    {"items": [], "next_cursor": 0, "has_more": 0},
    {"items": [], "next_cursor": 0, "has_more": "false"},
    page(cursor=1), page(more=True),
    page([row(0)]), page([row(-1)]), page([row(True)]), page([row("1")]),
    page([row(1, seq=True)]), page([row(1, seq="0")]),
    page([row(1), row(1)]), page([row(2), row(1)]),
    page([row(1)], cursor=2),
    {"items": [None], "next_cursor": 1, "has_more": False},
    {"items": [{"cursor": 1}], "next_cursor": 1, "has_more": False},
])
def test_invalid_feed_page_is_rejected_before_emitting_any_rows(clock, bad_page):
    client = MagicMock()
    client.request.return_value = bad_page
    logs = []
    with pytest.raises(CliError, match="[Ii]nvalid|[Nn]on-advancing"):
        tracking.drain_feed(client, ID, 0, logs.append, 10)
    assert logs == []
    client.request.assert_called_once_with(
        "GET", FEED, params={"after_cursor": 0, "limit": 1000}, timeout=ANY)


@pytest.mark.parametrize("replay", [
    page([row(2)]), page([row(1), row(3)]), page(cursor=1), page(cursor=2, more=True),
])
def test_next_page_replay_or_nonadvancing_cursor_errors_instead_of_looping(clock, replay):
    client = MagicMock()
    first = row(2)
    client.request.side_effect = [page([first], more=True), replay]
    logs = []
    with pytest.raises(CliError, match="[Ii]nvalid|[Nn]on-advancing"):
        tracking.drain_feed(client, ID, 0, logs.append, 10)
    assert logs == [first]
    assert client.request.call_count == 2
    assert client.request.call_args.kwargs["params"]["after_cursor"] == 2


@pytest.mark.parametrize("version", [None, 0, 2, "1", True, 1.0])
def test_unknown_cursor_version_uses_legacy_endpoint_and_result(clock, version):
    client = MagicMock()
    legacy_detail = detail(targets=1, version=version)
    legacy_row = {"seq": 0, "phase": "build", "content": "legacy"}
    client.request.side_effect = [legacy_detail, [legacy_row]]
    result, logs, _ = run_track(client)
    assert result == legacy_detail and "log_cursor" not in result
    assert logs == [legacy_row]
    assert client.request.call_args == call("GET", LEGACY, params={"limit": 1000}, timeout=ANY)


@pytest.mark.parametrize("version", [None, 0, 2, "1", True])
def test_legacy_core_rejects_positive_resume_cursor_before_log_request(clock, version):
    client = MagicMock()
    client.request.return_value = detail(targets=1, version=version)
    with pytest.raises(CliError, match="ingestion cursor|after-cursor"):
        run_track(client, after_cursor=7)
    client.request.assert_called_once_with("GET", DETAIL, timeout=ANY)


def test_feed_response_after_local_deadline_is_not_emitted(clock):
    client = MagicMock()

    def request(*args, **kwargs):
        clock.now = 10
        return page([row(1)], more=True)

    client.request.side_effect = request
    logs = []
    with pytest.raises(tracking.WaitTimeout):
        tracking.drain_feed(client, ID, 0, logs.append, 10)
    assert logs == [] and client.request.call_count == 1


@pytest.mark.parametrize("follow", [False, True])
@pytest.mark.parametrize("cursor", [0, 42])
def test_after_cursor_is_forwarded_and_json_is_one_result(harness, monkeypatch, capsys, follow, cursor):
    client, _ = harness

    def fake_track(api, deployment_id, **kwargs):
        assert api is client and deployment_id == ID
        assert kwargs["after_cursor"] == cursor
        assert kwargs["follow"] is follow
        kwargs["emit_log"](row(cursor + 1, seq=0, target=2, content="unique-feed-line"))
        kwargs["emit_state"](detail("success"))
        return dict(detail("success"), log_cursor=cursor + 1, secret="do-not-print")

    track = MagicMock(side_effect=fake_track)
    monkeypatch.setattr(cli, "track", track)
    argv = ["--json", "logs", str(ID), "--after-cursor", str(cursor)]
    assert cli.main(argv + (["--follow"] if follow else [])) == 0
    track.assert_called_once()
    output = capsys.readouterr()
    assert json.loads(output.out) == {"id": ID, "status": "success", "log_cursor": cursor + 1}
    assert len(output.out.splitlines()) == 1
    assert f"target=2 seq=0 cursor={cursor + 1}" in output.err
    assert "unique-feed-line" in output.err and "unique-feed-line" not in output.out
    assert "do-not-print" not in output.out + output.err
    assert "best-effort" not in output.err and "status only" not in output.err


@pytest.mark.parametrize("value", ["-1", "-999", "1.5", "nan", "bad"])
def test_invalid_after_cursor_is_argument_error_before_client_creation(harness, capsys, value):
    client, factory = harness
    with pytest.raises(SystemExit) as caught:
        cli.main(["logs", str(ID), f"--after-cursor={value}"])
    assert caught.value.code == 2
    factory.assert_not_called()
    client.request.assert_not_called()
    assert "nonnegative integer" in capsys.readouterr().err


def test_download_does_not_silently_ignore_resume_cursor(harness, capsys):
    client, _ = harness
    assert cli.main(["--json", "logs", str(ID), "--download", "--after-cursor", "2"]) == 1
    client.request.assert_not_called()
    client.request_text.assert_not_called()
    assert "--download" in json.loads(capsys.readouterr().out)["error"]


@pytest.mark.parametrize("version", [None, 0, 2, "1", True, 1.0])
def test_cli_unknown_feed_version_retains_legacy_warning(harness, clock, capsys, version):
    client, _ = harness
    client.request.side_effect = [detail(targets=1, version=version), []]
    assert cli.main(["--json", "logs", str(ID)]) == 0
    output = capsys.readouterr()
    assert json.loads(output.out) == {"id": ID, "status": "running"}
    assert "best-effort" in output.err and "may be missing" in output.err
    assert client.request.call_args == call("GET", LEGACY, params={"limit": 1000}, timeout=ANY)


def test_cli_resume_against_legacy_core_returns_one_error_without_log_reads(harness, clock, capsys):
    client, _ = harness
    legacy = detail(targets=1)
    del legacy["log_cursor_version"]
    client.request.return_value = legacy
    assert cli.main(["--json", "logs", str(ID), "--after-cursor", "8"]) == 1
    output = capsys.readouterr()
    assert json.loads(output.out)["exit_code"] == 1
    assert "ingestion cursor" in json.loads(output.out)["error"]
    client.request.assert_called_once_with("GET", DETAIL, timeout=ANY)


@pytest.mark.parametrize("as_json", [False, True])
def test_feed_log_tags_and_content_strip_terminal_controls(harness, clock, capsys, as_json):
    client, _ = harness
    event = row(1, target="\x1b[31mworker-2\x1b[0m\x00",
                phase="\x1b]0;bad-phase-title\x07build",
                content="\x1b[32msafe-content\x1b[0m\x00")
    client.request.side_effect = [detail("success"), page([event]), page(cursor=1)]
    assert cli.main((["--json"] if as_json else []) + ["logs", str(ID)]) == 0
    output = capsys.readouterr()
    rendered = output.err if as_json else output.out
    assert "[build] [target=worker-2 seq=0 cursor=1] safe-content" in rendered
    assert "\x1b" not in output.out + output.err
    assert "\x00" not in output.out + output.err
    assert "bad-phase-title" not in output.out + output.err


def test_terminal_feed_resume_uses_real_tracker_and_does_not_claim_log_completeness(harness, clock, capsys):
    client, _ = harness
    client.request.side_effect = [detail("success", targets=0),
                                  page([row(9, seq=99)]), page([row(10, seq=0)])]
    assert cli.main(["--json", "logs", str(ID), "--after-cursor", "8"]) == 0
    output = capsys.readouterr()
    assert json.loads(output.out) == {"id": ID, "status": "success", "log_cursor": 10}
    assert "cursor=9" in output.err and "cursor=10" in output.err
    assert "may still arrive" in output.err
    assert "--download" in output.err
    assert "best-effort" not in output.err and "status only" not in output.err
    assert "all logs" not in output.err.lower() and "complete" not in output.err.lower()
    assert client.request.call_args_list == [
        call("GET", DETAIL, timeout=ANY),
        call("GET", FEED, params={"after_cursor": 8, "limit": 1000}, timeout=ANY),
        call("GET", FEED, params={"after_cursor": 9, "limit": 1000}, timeout=ANY),
    ]
