"""CLI contract tests: all API calls are local mocks, never live requests."""

import importlib
import io
import json
from unittest.mock import ANY, MagicMock, call

import pytest

from shipsmith_cli.config import CliError, ConfigStore
from shipsmith_cli.tracking import WaitTimeout


cli = importlib.import_module("shipsmith_cli.main")
URL = "https://core.example/api/v1"
COMMIT = "abcdef0123456789"


@pytest.fixture
def harness(monkeypatch, tmp_path):
    """Isolate credentials, stdin and the only HTTP boundary in every test."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.delenv("SHIPSMITH_URL", raising=False)
    monkeypatch.delenv("SHIPSMITH_TOKEN", raising=False)
    monkeypatch.setattr(cli.sys, "stdin", io.StringIO())
    resolve = MagicMock(return_value=(URL, "test-access-token"))
    client = MagicMock()
    client.__enter__.return_value = client
    factory = MagicMock(return_value=client)
    monkeypatch.setattr(cli, "resolve_connection", resolve)
    monkeypatch.setattr(cli, "ApiClient", factory)
    return client, factory, resolve


def queue_response(client):
    project = {"id": 7, "name": "demo", "environment": "production",
               "app_services": ["web"], "secret_env": "do-not-print-project-secret"}
    queued = {"id": 123, "project_id": 7, "status": "queued", "commit_hash": COMMIT}
    client.request.side_effect = [project, queued]
    return queued


def exit_code(argv):
    """argparse uses SystemExit while runtime failures return an integer."""
    try:
        return cli.main(argv)
    except SystemExit as exc:
        return exc.code


@pytest.mark.parametrize("argv", [
    [], ["unknown"], ["deploy", "7"],
    ["deploy", "7", "--commit", "abc123"],
    ["deploy", "7", "--commit", "g" * 40],
    ["deploy", "7", "--commit", "a" * 41],
    ["deploy", "0", "--commit", COMMIT],
    ["show", "-1"], ["status", "zero"], ["logs", "0"],
    ["deployments", "7", "--limit", "0"],
    ["deployments", "7", "--limit", "201"],
    ["deployments", "7", "--offset", "-1"],
    ["login", "--username", "admin", "--password", "unsafe"],
    ["logs", "123", "--follow", "--download"],
])
def test_argument_errors_exit_two_without_submitting(harness, argv):
    client, _, _ = harness
    assert exit_code(argv) == 2
    assert not any(item.args[0] == "POST" for item in client.request.call_args_list)


@pytest.mark.parametrize("command", ["deploy", "logs"])
@pytest.mark.parametrize("option", ["--timeout", "--poll-interval"])
@pytest.mark.parametrize("value", ["0", "-1", "nan", "inf", "-inf", "bad"])
def test_wait_options_are_finite_positive(harness, command, option, value):
    argv = [command, "7"]
    if command == "deploy":
        argv += ["--commit", COMMIT]
    assert exit_code(argv + [f"{option}={value}"]) == 2
    harness[0].request.assert_not_called()


def test_noninteractive_deploy_requires_yes(harness, capsys):
    client, _, _ = harness
    queue_response(client)
    assert cli.main(["deploy", "7", "--commit", COMMIT]) == 1
    assert client.request.call_args_list == [call("GET", "/projects/7")]
    output = capsys.readouterr()
    assert "--yes" in output.err
    assert "do-not-print-project-secret" not in output.out + output.err


@pytest.mark.parametrize("answer,submitted", [("yes", True), ("Y", True), ("", False), ("no", False)])
def test_interactive_confirmation(harness, monkeypatch, answer, submitted):
    client, _, _ = harness
    queue_response(client)
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda: answer)
    code = cli.main(["deploy", "7", "--commit", COMMIT, "--no-wait"])
    assert code == (0 if submitted else 1)
    assert sum(c.args[0] == "POST" for c in client.request.call_args_list) == int(submitted)


def test_deploy_exact_body_one_post_and_no_wait(harness, monkeypatch, capsys):
    client, factory, _ = harness
    queued = queue_response(client)
    track = MagicMock(side_effect=AssertionError("--no-wait must not track"))
    monkeypatch.setattr(cli, "track", track)
    assert cli.main(["--json", "deploy", "7", "--commit", COMMIT.upper(), "--yes", "--no-wait"]) == 0
    assert client.request.call_args_list == [
        call("GET", "/projects/7"),
        call("POST", "/projects/7/deploy", json={"commit_hash": COMMIT,
             "trigger_source": "cli", "deploy_mode": "all-at-once"}),
    ]
    track.assert_not_called()
    factory.assert_called_once_with(URL, "test-access-token")
    client.__exit__.assert_called_once()
    output = capsys.readouterr()
    assert json.loads(output.out) == queued
    assert "#123" in output.err and "does not cancel" in output.err
    assert "do-not-print-project-secret" not in output.out + output.err


def test_submission_error_is_not_retried(harness, capsys):
    client, _, _ = harness
    client.request.side_effect = [{"id": 7}, CliError("Submission failed; inspect history before retrying.")]
    assert cli.main(["deploy", "7", "--commit", COMMIT, "--yes"]) == 1
    assert sum(c.args[0] == "POST" for c in client.request.call_args_list) == 1
    assert "inspect history" in capsys.readouterr().err


@pytest.mark.parametrize("services", ["api", "api, web"])
def test_partial_deploy_sends_services_without_editing_project(harness, capsys, services):
    client, _, _ = harness
    client.request.side_effect = [
        {"id": 7, "service_scope": "app", "app_services": ["api", "web"]},
        {"id": 123, "status": "queued"},
    ]
    assert cli.main(["deploy", "7", "--commit", COMMIT, "--services", services,
                     "--yes", "--no-wait"]) == 0
    assert client.request.call_args_list == [
        call("GET", "/projects/7"),
        call("POST", "/projects/7/deploy", json={"commit_hash": COMMIT,
             "trigger_source": "cli", "deploy_mode": "all-at-once",
             "services": [s.strip() for s in services.split(",")]}),
    ]
    assert "migrations are skipped" in capsys.readouterr().err


@pytest.mark.parametrize("services", ["", "api,", "api,api", "--api", "api web", "api;web"])
def test_invalid_services_never_submit(harness, services):
    assert exit_code(["deploy", "7", "--commit", COMMIT, f"--services={services}", "--yes"]) == 2
    harness[0].request.assert_not_called()


def test_services_outside_app_scope_never_submit(harness, capsys):
    client, _, _ = harness
    client.request.return_value = {"id": 7, "service_scope": "app", "app_services": ["api"]}
    assert cli.main(["deploy", "7", "--commit", COMMIT, "--services", "db", "--yes"]) == 1
    client.request.assert_called_once_with("GET", "/projects/7")
    assert "subset" in capsys.readouterr().err


@pytest.mark.parametrize("state,expected", [
    ("success", 0), ("rolled_back", 0), ("failed", 1),
    ("rollback_failed", 1), ("cancelled", 1), ("blocked", 1),
])
def test_deploy_waits_by_default_and_json_stdout_has_no_logs(harness, monkeypatch, capsys, state, expected):
    client, _, _ = harness
    queue_response(client)

    def fake_track(api, deployment_id, **kwargs):
        assert api is client and deployment_id == 123
        assert kwargs["follow"] is True
        assert kwargs["allow_multi"] is True
        assert kwargs["timeout"] == 3600
        assert kwargs["interval"] == 2
        assert "Deployment #123 submitted" in capsys.readouterr().err
        kwargs["emit_log"]({"phase": "build", "content": "unique-build-log"})
        kwargs["emit_state"]({"status": state, "targets": [{}]})
        return {"id": 123, "status": state, "secret": "never-render-this"}

    track = MagicMock(side_effect=fake_track)
    monkeypatch.setattr(cli, "track", track)
    assert cli.main(["--json", "deploy", "7", "--commit", COMMIT, "--yes"]) == expected
    track.assert_called_once()
    output = capsys.readouterr()
    assert json.loads(output.out) == {"id": 123, "status": state}
    assert "unique-build-log" in output.err
    assert "unique-build-log" not in output.out
    assert "never-render-this" not in output.out + output.err


@pytest.mark.parametrize("error,expected", [(WaitTimeout("deployment #123 continues"), 3),
                                               (KeyboardInterrupt(), 130),
                                               (CliError("Core unavailable"), 1)])
def test_wait_errors_preserve_exit_codes_and_never_cancel(harness, monkeypatch, capsys, error, expected):
    client, _, _ = harness
    queue_response(client)
    monkeypatch.setattr(cli, "track", MagicMock(side_effect=error))
    assert cli.main(["--json", "deploy", "7", "--commit", COMMIT, "--yes"]) == expected
    output = capsys.readouterr()
    assert json.loads(output.out)["exit_code"] == expected
    assert "#123" in output.err
    assert len(client.request.call_args_list) == 2


def test_login_password_stdin_is_posted_but_never_saved_or_printed(harness, monkeypatch, tmp_path, capsys):
    client, factory, resolve = harness
    secret = "stdin-password-do-not-leak"
    monkeypatch.setattr(cli.sys, "stdin", io.StringIO(secret + "\n"))
    client.request.return_value = {"access_token": "new-user-token"}
    path = tmp_path / "login.json"
    assert cli.main(["--config", str(path), "--json", "login", "--url", URL,
                     "--username", "admin", "--password-stdin"]) == 0
    factory.assert_called_once_with(URL)
    client.request.assert_called_once_with("POST", "/auth/login",
                                           data={"username": "admin", "password": secret})
    assert resolve.call_args.args[1] == URL
    saved = json.loads(path.read_text())
    assert saved == {"url": URL, "token": "new-user-token"}
    output = capsys.readouterr()
    assert secret not in path.read_text() + output.out + output.err
    assert "new-user-token" not in output.out + output.err
    assert json.loads(output.out)["logged_in"] is True


@pytest.mark.parametrize("stdin_password", [False, True])
def test_login_noninteractive_requires_explicit_nonempty_stdin_password(harness, stdin_password, capsys):
    argv = ["login", "--username", "admin"]
    if stdin_password:
        argv.append("--password-stdin")
    assert cli.main(argv) == 1
    harness[0].request.assert_not_called()
    assert "Error:" in capsys.readouterr().err


def test_logout_is_local_and_removes_only_saved_credentials(harness, tmp_path, capsys):
    client, factory, resolve = harness
    path = tmp_path / "logout.json"
    ConfigStore(path).save(URL, "saved-token")
    assert cli.main(["--config", str(path), "--json", "logout"]) == 0
    assert not path.exists()
    factory.assert_not_called()
    resolve.assert_not_called()
    client.request.assert_not_called()
    assert json.loads(capsys.readouterr().out)["logged_out"] is True


@pytest.mark.parametrize("argv,path,params,payload,expected", [
    (["projects"], "/projects", None,
     [{"id": 7, "name": "demo", "secret_env": "hidden"}], [{"id": 7, "name": "demo"}]),
    (["status", "7"], "/projects/7/status", None,
     {"project_id": 7, "health_status": "healthy", "password": "hidden"},
     {"project_id": 7, "health_status": "healthy"}),
    (["deployments", "7", "--limit", "5", "--offset", "10"], "/projects/7/deployments",
     {"limit": 5, "offset": 10}, [{"id": 123, "status": "failed", "secret": "hidden"}],
     [{"id": 123, "status": "failed"}]),
    (["show", "123"], "/deployments/123", None,
     {"id": 123, "status": "success", "secret": "hidden"}, {"id": 123, "status": "success"}),
])
def test_read_commands_use_expected_endpoints_and_safe_fields(harness, capsys, argv, path, params, payload, expected):
    client, _, _ = harness
    client.request.return_value = payload
    assert cli.main(["--json"] + argv) == 0
    if params is None:
        client.request.assert_called_once_with("GET", path)
    else:
        client.request.assert_called_once_with("GET", path, params=params)
    output = capsys.readouterr()
    assert json.loads(output.out) == expected
    assert "hidden" not in output.out + output.err


@pytest.mark.parametrize("follow", [False, True])
def test_logs_passes_explicit_follow_policy(harness, monkeypatch, capsys, follow):
    track = MagicMock(return_value={"id": 123, "status": "success"})
    monkeypatch.setattr(cli, "track", track)
    argv = ["--json", "logs", "123", "--timeout", "15", "--poll-interval", "0.25"]
    assert cli.main(argv + (["--follow"] if follow else [])) == 0
    kwargs = track.call_args.kwargs
    assert kwargs["follow"] is follow
    assert kwargs["allow_multi"] is False
    assert kwargs["timeout"] == 15 and kwargs["interval"] == 0.25
    output = capsys.readouterr()
    assert "Logs may still arrive after the task finishes" in output.err
    assert json.loads(output.out) == {"id": 123, "status": "success"}


@pytest.mark.parametrize("as_json", [False, True])
def test_logs_download_is_one_snapshot_not_follow(harness, monkeypatch, capsys, as_json):
    client, _, _ = harness
    snapshot = "first line\nlast stored line\n"
    client.request_text.return_value = snapshot
    track = MagicMock(side_effect=AssertionError("download must not use incremental tracking"))
    monkeypatch.setattr(cli, "track", track)
    argv = (["--json"] if as_json else []) + ["logs", "123", "--download"]
    assert cli.main(argv) == 0
    client.request_text.assert_called_once_with("GET", "/deployments/123/logs/download")
    client.request.assert_not_called()
    track.assert_not_called()
    output = capsys.readouterr()
    assert not output.err
    if as_json:
        assert json.loads(output.out) == {"deployment_id": 123, "log_snapshot": snapshot}
    else:
        assert output.out == snapshot


def test_missing_credentials_never_calls_api(harness, capsys):
    _, factory, resolve = harness
    resolve.return_value = (URL, None)
    assert cli.main(["--json", "projects"]) == 1
    factory.assert_not_called()
    assert json.loads(capsys.readouterr().out)["exit_code"] == 1


@pytest.mark.parametrize("state,expected", [("success", 0), ("failed", 1), ("blocked", 1)])
def test_logs_real_tracker_keeps_log_output_off_json_stdout(harness, capsys, state, expected):
    client, _, _ = harness
    client.request.side_effect = [
        {"id": 123, "status": state, "targets": [{"id": 1}]},
        [{"seq": 0, "phase": "build", "content": "visible-first-log"}],
        [{"seq": 1, "phase": "deploy", "content": "visible-final-log"}],
    ]
    assert cli.main(["--json", "logs", "123", "--follow"]) == expected
    output = capsys.readouterr()
    assert json.loads(output.out) == {"id": 123, "status": state}
    assert "visible-first-log" in output.err and "visible-final-log" in output.err
    assert "visible-" not in output.out
    assert client.request.call_args_list == [
        call("GET", "/deployments/123/detail", timeout=ANY),
        call("GET", "/deployments/123/logs", params={"limit": 1000}, timeout=ANY),
        call("GET", "/deployments/123/logs", params={"limit": 1000, "after_seq": 0}, timeout=ANY),
    ]


@pytest.mark.parametrize("targets", [[], [{"id": 1}, {"id": 2}]])
def test_logs_non_single_target_is_error_without_log_requests(harness, capsys, targets):
    client, _, _ = harness
    client.request.return_value = {"id": 123, "status": "running", "targets": targets}
    assert cli.main(["--json", "logs", "123", "--follow"]) == 1
    output = capsys.readouterr()
    assert "exactly one target" in json.loads(output.out)["error"]
    client.request.assert_called_once_with("GET", "/deployments/123/detail", timeout=ANY)


def test_deploy_non_single_target_waits_only_for_status(harness, monkeypatch, capsys):
    client, _, _ = harness
    queued = queue_response(client)
    client.request.side_effect = [{"id": 7}, queued,
                                  {"id": 123, "status": "running", "targets": []},
                                  {"id": 123, "status": "success", "targets": []}]
    from shipsmith_cli import tracking
    monkeypatch.setattr(tracking.time, "sleep", lambda _: None)
    assert cli.main(["--json", "deploy", "7", "--commit", COMMIT, "--yes"]) == 0
    output = capsys.readouterr()
    assert json.loads(output.out) == {"id": 123, "status": "success"}
    assert "status only" in output.err
    assert client.request.call_args_list[-2:] == [call("GET", "/deployments/123/detail", timeout=ANY)] * 2
    assert not any("/logs" in c.args[1] for c in client.request.call_args_list)


def test_unknown_status_real_tracker_is_error_not_success(harness, capsys):
    client, _, _ = harness
    client.request.side_effect = [{"id": 123, "status": "unrecognized", "targets": [{}]}, []]
    assert cli.main(["--json", "logs", "123", "--follow"]) == 1
    output = capsys.readouterr()
    assert "Unknown deployment status" in json.loads(output.out)["error"]


def test_interactive_login_uses_getpass_and_does_not_print_password(harness, monkeypatch, capsys):
    client, _, _ = harness
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    getpass = MagicMock(return_value="getpass-secret")
    monkeypatch.setattr(cli.getpass, "getpass", getpass)
    client.request.return_value = {"access_token": "interactive-token"}
    assert cli.main(["login", "--username", "admin"]) == 0
    getpass.assert_called_once()
    assert client.request.call_args.kwargs["data"]["password"] == "getpass-secret"
    output = capsys.readouterr()
    assert "getpass-secret" not in output.out + output.err
    assert "interactive-token" not in output.out + output.err


def test_terminal_control_sequences_are_removed_from_results_and_logs(harness, capsys):
    client, _, _ = harness
    client.request.side_effect = [
        {"id": 123, "status": "success", "targets": [{}]},
        [{"seq": 0, "phase": "\x1b[31mbuild\x1b[0m",
          "content": "\x1b]0;injected-title\x07safe-log\x00"}], [],
    ]
    assert cli.main(["logs", "123"]) == 0
    output = capsys.readouterr()
    assert "[build] safe-log" in output.out
    assert "\x1b" not in output.out + output.err
    assert "\x00" not in output.out + output.err
    assert "injected-title" not in output.out + output.err
