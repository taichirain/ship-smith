"""Command parsing and presentation; deployment execution stays in Core/Agent."""

import argparse
import getpass
import json
import math
from pathlib import Path
import re
import sys

from . import __version__
from .client import ApiClient
from .config import CliError, ConfigStore, default_config_path, resolve_connection
from .tracking import FAILURE, WaitTimeout, supports_feed, track


PROJECT_FIELDS = ("id", "name", "environment", "git_repo", "git_branch", "health_status",
                  "agent_last_seen_at", "current_commit_hash", "last_deployment_status")
DEPLOY_FIELDS = ("id", "project_id", "kind", "status", "commit_hash", "previous_commit_hash",
                 "queued_at", "started_at", "finished_at", "failure_phase", "error_code",
                 "health_result", "requested_services", "effective_services", "effective_service_scope", "log_cursor")
STATUS_FIELDS = ("project_id", "health_status", "intentionally_stopped", "agent_last_seen_at",
                 "current_commit_hash", "last_deployment_id", "updated_at", "agent_version")


def clean(value):
    """Remove terminal control characters, including OSC/ANSI escape introducers."""
    if isinstance(value, str):
        value = re.sub(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)", "", value)
        value = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", value)
        return "".join(c for c in value if c in "\n\t" or (c.isprintable() and c != "\x7f"))
    if isinstance(value, dict):
        return {clean(str(k)): clean(v) for k, v in value.items()}
    if isinstance(value, list):
        return [clean(v) for v in value]
    return value


def pick(data, fields):
    if not isinstance(data, dict):
        raise CliError("Unexpected response from Core.")
    return clean({key: data[key] for key in fields if key in data})


def pick_rows(data, fields):
    if not isinstance(data, list):
        raise CliError("Unexpected list response from Core.")
    return [pick(row, fields) for row in data]


def positive_int(value):
    try:
        number = int(value)
        if number > 0:
            return number
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("must be a positive integer")


def positive_float(value):
    try:
        number = float(value)
        if math.isfinite(number) and number > 0:
            return number
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("must be a finite positive number")


def history_limit(value):
    number = positive_int(value)
    if number > 200:
        raise argparse.ArgumentTypeError("must be 1–200")
    return number


def nonnegative_int(value):
    try:
        number = int(value)
        if number >= 0:
            return number
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("must be a nonnegative integer")


def commit_sha(value):
    if not re.fullmatch(r"[0-9a-fA-F]{7,40}", value):
        raise argparse.ArgumentTypeError("commit must be a 7–40 character hexadecimal Git SHA")
    return value.lower()


def service_list(value):
    services = [s.strip() for s in value.split(",")]
    if any(not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", s) for s in services):
        raise argparse.ArgumentTypeError("services must be comma-separated Compose service names")
    if len(services) != len(set(services)):
        raise argparse.ArgumentTypeError("services must be unique")
    return services


def parser():
    p = argparse.ArgumentParser(prog="shipsmith", description="ShipSmith's lightweight deployment client")
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    p.add_argument("--url", help="Core root or /api/v1 URL (otherwise SHIPSMITH_URL or saved URL)")
    p.add_argument("--config", type=Path, default=default_config_path(), help="private CLI configuration file")
    p.add_argument("--json", action="store_true", help="emit one JSON result; progress goes to stderr")
    subs = p.add_subparsers(dest="command", required=True)
    login = subs.add_parser("login", help="save a user access token; password is never saved")
    login.add_argument("--url", dest="login_url", help="Core URL (also accepts the global --url)")
    login.add_argument("--username", required=True)
    login.add_argument("--password-stdin", action="store_true")
    subs.add_parser("logout", help="remove saved local credentials; does not revoke tokens")
    subs.add_parser("projects", help="list projects")
    status = subs.add_parser("status", help="show project health and current revision")
    status.add_argument("project", type=positive_int)
    deploy = subs.add_parser("deploy", help="deploy an explicitly selected Git commit")
    deploy.add_argument("project", type=positive_int)
    deploy.add_argument("--commit", required=True, type=commit_sha)
    deploy.add_argument("--services", type=service_list, metavar="api,web",
                        help="deploy only these services for this run; skips migrations and leaves project configuration unchanged")
    deploy.add_argument("--yes", action="store_true", help="skip target confirmation (required in CI)")
    deploy.add_argument("--no-wait", action="store_true", help="return after enqueue, not after success")
    history = subs.add_parser("deployments", help="list project deployment history")
    history.add_argument("project", type=positive_int)
    history.add_argument("--limit", type=history_limit, default=20)
    history.add_argument("--offset", type=nonnegative_int, default=0)
    show = subs.add_parser("show", help="show a deployment by ID")
    show.add_argument("deployment", type=positive_int)
    logs = subs.add_parser("logs", help="read deployment logs (not application runtime logs)")
    logs.add_argument("deployment", type=positive_int)
    log_mode = logs.add_mutually_exclusive_group()
    log_mode.add_argument("--follow", action="store_true", help="follow incremental logs and wait for result")
    log_mode.add_argument("--download", action="store_true", help="write the currently stored full log snapshot to stdout")
    logs.add_argument("--after-cursor", type=nonnegative_int, default=0,
                      help="resume after an ingestion cursor (requires upgraded Core)")
    for cmd in (deploy, logs):
        cmd.add_argument("--timeout", type=positive_float, default=3600, help="local wait limit in seconds")
        cmd.add_argument("--poll-interval", type=positive_float, default=2, help="poll period in seconds")
    return p


def result(data, args):
    if args.json:
        print(json.dumps(clean(data), ensure_ascii=False))
    elif isinstance(data, list):
        for item in data:
            print("  ".join(f"{k}={v}" for k, v in clean(item).items()))
        if not data:
            print("No records.")
    else:
        for key, value in clean(data).items():
            print(f"{key}: {value}")


def run(args):
    store = ConfigStore(args.config)
    if args.command == "logout":
        store.clear()
        result({"logged_out": True, "note": "Local credentials removed; issued tokens are not revoked."}, args)
        return 0
    url, token = resolve_connection(store, getattr(args, "login_url", None) or args.url,
                                    for_login=args.command == "login")
    if args.command == "login":
        if args.password_stdin:
            password = sys.stdin.readline().rstrip("\r\n")
        else:
            if not sys.stdin.isatty():
                raise CliError("Use --password-stdin in non-interactive sessions.")
            password = getpass.getpass("Password: ")
        if not password:
            raise CliError("Password must not be empty.")
        with ApiClient(url) as client:
            reply = client.request("POST", "/auth/login", data={"username": args.username, "password": password})
        if not isinstance(reply, dict) or not isinstance(reply.get("access_token"), str) or not reply["access_token"]:
            raise CliError("Core did not return an access token.")
        store.save(url, reply["access_token"])
        result({"logged_in": True, "url": url, "username": args.username}, args)
        return 0
    if not token:
        raise CliError("No credentials for this Core URL. Run shipsmith login or set SHIPSMITH_TOKEN.")
    with ApiClient(url, token) as client:
        if args.command == "projects":
            projects = client.request("GET", "/projects")
            result(pick_rows(projects, PROJECT_FIELDS), args)
        elif args.command == "status":
            result(pick(client.request("GET", f"/projects/{args.project}/status"), STATUS_FIELDS), args)
        elif args.command == "deployments":
            rows = client.request("GET", f"/projects/{args.project}/deployments",
                                  params={"limit": args.limit, "offset": args.offset})
            result(pick_rows(rows, DEPLOY_FIELDS), args)
        elif args.command == "show":
            result(pick(client.request("GET", f"/deployments/{args.deployment}"), DEPLOY_FIELDS), args)
        elif args.command == "deploy":
            project = client.request("GET", f"/projects/{args.project}")
            summary = pick(project, ("id", "name", "environment", "service_scope", "app_services"))
            if args.services:
                if project.get("service_scope") == "app" and not set(args.services) <= set(project.get("app_services") or []):
                    raise CliError("Requested services must be a subset of this project's app_services.")
                summary["requested_services"] = args.services
                print("Partial deployment: migrations are skipped; project configuration is unchanged.", file=sys.stderr)
            print(f"Core: {url}\nTarget: {json.dumps(summary, ensure_ascii=False)}\nCommit: {args.commit}", file=sys.stderr)
            if not args.yes:
                if not sys.stdin.isatty():
                    raise CliError("Deployment requires confirmation; use --yes in non-interactive sessions.")
                print("Deploy this commit? [y/N] ", end="", file=sys.stderr, flush=True)
                if input().strip().lower() not in {"y", "yes"}:
                    raise CliError("Deployment aborted; no task was submitted.")
            payload = {"commit_hash": args.commit, "trigger_source": "cli", "deploy_mode": "all-at-once"}
            if args.services:
                payload["services"] = args.services
            queued = client.request("POST", f"/projects/{args.project}/deploy", json=payload)
            deployment_id = queued.get("id") if isinstance(queued, dict) else None
            if type(deployment_id) is not int or deployment_id <= 0:
                raise CliError("Submission response has no deployment ID; check deployment history before retrying.")
            print(f"Deployment #{deployment_id} submitted. Interruption does not cancel the server task.\n"
                  f"Resume: shipsmith show {deployment_id} / shipsmith logs {deployment_id} --follow", file=sys.stderr)
            if args.no_wait:
                result(pick(queued, DEPLOY_FIELDS), args)
                return 0
            detail = follow(client, deployment_id, args, follow=True, allow_multi=True)
            result(pick(detail, DEPLOY_FIELDS), args)
            return 1 if detail["status"] in FAILURE else 0
        elif args.command == "logs":
            if args.download:
                if args.after_cursor:
                    raise CliError("--after-cursor applies to incremental logs, not --download.")
                snapshot = client.request_text("GET", f"/deployments/{args.deployment}/logs/download")
                if args.json:
                    result({"deployment_id": args.deployment, "log_snapshot": snapshot}, args)
                else:
                    print(clean(snapshot), end="" if snapshot.endswith("\n") else "\n")
                return 0
            detail = follow(client, args.deployment, args, follow=args.follow)
            result(pick(detail, DEPLOY_FIELDS), args)
            return 1 if detail.get("status") in FAILURE else 0
    return 0


def follow(client, deployment_id, args, *, follow, allow_multi=False):
    def log(row):
        stream = sys.stderr if args.json else sys.stdout
        prefix = f"[{clean(str(row.get('phase') or 'log'))}] "
        if "cursor" in row:
            prefix += f"[target={clean(str(row.get('deployment_target_id')))} seq={row['seq']} cursor={row['cursor']}] "
        print(prefix + clean(str(row.get("content", ""))), file=stream)

    def state(detail):
        print(f"Deployment #{deployment_id}: {clean(str(detail.get('status')))}", file=sys.stderr)
        if not supports_feed(detail):
            print("Legacy Core: incremental logs are best-effort; late/backfilled logs may be missing.", file=sys.stderr)
            if len(detail.get("targets", [])) != 1:
                print("Target count is not one: tracking status only; use logs --download for a log snapshot.", file=sys.stderr)

    print("Logs may still arrive after the task finishes. "
          f"Full stored snapshot: shipsmith logs {deployment_id} --download", file=sys.stderr)
    return track(client, deployment_id, follow=follow, timeout=args.timeout, interval=args.poll_interval,
                 emit_log=log, emit_state=state, allow_multi=allow_multi,
                 after_cursor=getattr(args, "after_cursor", 0))


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        return run(args)
    except WaitTimeout as exc:
        code, message = 3, str(exc)
    except CliError as exc:
        code, message = 1, str(exc)
    except KeyboardInterrupt:
        code, message = 130, "Interrupted; any submitted deployment continues on the server."
    except (OSError, EOFError):
        code, message = 1, "Local I/O failed; check configuration permissions and input."
    print(f"Error: {clean(message)}", file=sys.stderr)
    if args.json:
        print(json.dumps({"error": clean(message), "exit_code": code}, ensure_ascii=False))
    return code


if __name__ == "__main__":
    sys.exit(main())
