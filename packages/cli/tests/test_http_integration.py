"""Wire-level CLI smoke test against a temporary fake Core, never live ShipSmith."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
from urllib.parse import parse_qs, urlsplit

from shipsmith_cli.main import main


def test_login_deploy_track_and_snapshot_over_http(tmp_path, monkeypatch, capsys):
    requests = []
    monkeypatch.delenv("SHIPSMITH_TOKEN", raising=False)
    monkeypatch.delenv("SHIPSMITH_URL", raising=False)

    class Core(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, body, status=200):
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(body).encode())

        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            requests.append(("POST", self.path, body))
            if self.path == "/api/v1/auth/login":
                assert parse_qs(body.decode()) == {"username": ["tester"], "password": ["temporary-password"]}
                self.reply({"access_token": "temporary-user-token", "token_type": "bearer"})
            else:
                assert self.headers["Authorization"] == "Bearer temporary-user-token"
                assert self.path == "/api/v1/projects/7/deploy"
                assert json.loads(body) == {"commit_hash": "d811401", "trigger_source": "cli", "deploy_mode": "all-at-once"}
                self.reply({"id": 123, "project_id": 7, "status": "queued"}, 201)

        def do_GET(self):
            assert self.headers["Authorization"] == "Bearer temporary-user-token"
            requests.append(("GET", self.path, None))
            parsed = urlsplit(self.path)
            if parsed.path == "/api/v1/projects/7":
                self.reply({"id": 7, "name": "fake-forge", "environment": "testing", "service_scope": "app",
                            "app_services": ["api", "web"], "git_credential_token": "must-not-be-output"})
            elif parsed.path == "/api/v1/deployments/123/detail":
                self.reply({"id": 123, "project_id": 7, "status": "success", "commit_hash": "d811401", "targets": [{"id": 1}]})
            elif parsed.path == "/api/v1/deployments/123/logs":
                self.reply([] if "after_seq" in parse_qs(parsed.query) else [{"seq": 0, "phase": "build", "content": "fake build complete"}])
            elif parsed.path == "/api/v1/deployments/123/logs/download":
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"fake complete log snapshot\n")
            else:
                self.reply({}, 404)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Core)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_port}"
        config = str(tmp_path / "private" / "cli.json")
        from io import StringIO
        monkeypatch.setattr("sys.stdin", StringIO("temporary-password\n"))
        assert main(["--config", config, "login", "--url", url, "--username", "tester", "--password-stdin"]) == 0
        assert main(["--config", config, "--json", "deploy", "7", "--commit", "d811401", "--yes"]) == 0
        assert main(["--config", config, "logs", "123", "--download"]) == 0
        captured = capsys.readouterr()
        assert '"status": "success"' in captured.out
        assert "fake build complete" in captured.err
        assert "fake complete log snapshot" in captured.out
        for secret in ("temporary-password", "temporary-user-token", "must-not-be-output"):
            assert secret not in captured.out + captured.err
        assert sum(method == "POST" and path.endswith("/deploy") for method, path, _ in requests) == 1
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
