import json
import stat

import httpx
import pytest

from shipsmith_cli.client import ApiClient
from shipsmith_cli.config import CliError, ConfigStore, default_config_path, normalize_url, resolve_connection


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    monkeypatch.delenv("SHIPSMITH_URL", raising=False)
    monkeypatch.delenv("SHIPSMITH_TOKEN", raising=False)


@pytest.mark.parametrize("raw,expected", [
    ("https://EXAMPLE.com", "https://example.com/api/v1"),
    ("https://example.com:443/api/v1/", "https://example.com/api/v1"),
    ("http://localhost:8080/", "http://localhost:8080/api/v1"),
    ("http://127.2.3.4", "http://127.2.3.4/api/v1"),
    ("http://[::1]:8080/api/v1", "http://[::1]:8080/api/v1"),
])
def test_normalize_url(raw, expected):
    assert normalize_url(raw) == expected


@pytest.mark.parametrize("raw", [
    "", "example.com", "ftp://example.com", "http://example.com", "http://192.168.1.1",
    "https://user:password@example.com", "https://example.com?", "https://example.com#",
    "https://example.com/other", "https://example.com/api/v1/../admin", "https://example.com:bad",
    "https://example.com:0", "https://example.com:", "https://example.com:65536",
    "https://[bad]", "https://example.com\\evil", "https://example.com\n", " https://example.com",
])
def test_reject_unsafe_url(raw):
    with pytest.raises(CliError):
        normalize_url(raw)


def test_default_config_location(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    assert default_config_path() == tmp_path / "shipsmith" / "cli.json"
    monkeypatch.delenv("XDG_CONFIG_HOME")
    monkeypatch.setenv("HOME", str(tmp_path))
    assert default_config_path() == tmp_path / ".config" / "shipsmith" / "cli.json"


def test_store_private_atomic_and_clear(tmp_path):
    tmp_path.chmod(0o755)
    path = tmp_path / "new" / "nested" / "cli.json"
    store = ConfigStore(path)
    assert store.load() == {}
    store.clear()
    store.save("https://example.com", "test-token")
    assert store.load() == {"url": "https://example.com/api/v1", "token": "test-token"}
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(path.parent.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(tmp_path.stat().st_mode) == 0o755
    before = path.stat().st_ino
    store.save("https://example.com", "replacement")
    assert path.stat().st_ino != before
    assert list(path.parent.iterdir()) == [path]
    store.clear()
    assert not path.exists()


def test_failed_atomic_replace_preserves_credentials(tmp_path, monkeypatch):
    store = ConfigStore(tmp_path / "cli.json")
    store.save("https://example.com", "original")
    def fail_replace(*args):
        raise OSError("sensitive failure details")
    monkeypatch.setattr("shipsmith_cli.config.os.replace", fail_replace)
    with pytest.raises(CliError) as error:
        store.save("https://example.com", "replacement")
    assert "sensitive" not in str(error.value)
    assert store.load()["token"] == "original"
    assert list(tmp_path.iterdir()) == [store.path]


@pytest.mark.parametrize("mode", [0o640, 0o604, 0o620, 0o602, 0o610, 0o601, 0o666])
def test_reject_broad_permissions(tmp_path, mode):
    path = tmp_path / "cli.json"
    path.write_text('{"url":"https://example.com","token":"secret"}')
    path.chmod(mode)
    store = ConfigStore(path)
    for operation in (store.load, lambda: store.save("https://example.com", "new"), store.clear):
        with pytest.raises(CliError, match="Unsafe"):
            operation()


@pytest.mark.parametrize("dangling", [False, True])
def test_reject_symlink(tmp_path, dangling):
    target = tmp_path / "target"
    if not dangling:
        target.write_text("untouched")
        target.chmod(0o600)
    path = tmp_path / "link"
    path.symlink_to(target)
    store = ConfigStore(path)
    for operation in (store.load, lambda: store.save("https://example.com", "token"), store.clear):
        with pytest.raises(CliError, match="Unsafe"):
            operation()
    assert path.is_symlink()
    if not dangling:
        assert target.read_text() == "untouched"


@pytest.mark.parametrize("content", ["not json", "[]", "{}", '{"url":"https://example.com","token":42}'])
def test_invalid_config_is_safe(tmp_path, content):
    path = tmp_path / "cli.json"
    path.write_text(content)
    path.chmod(0o600)
    with pytest.raises(CliError) as error:
        ConfigStore(path).load()
    assert content not in str(error.value)


def test_connection_precedence_and_credential_isolation(tmp_path, monkeypatch):
    store = ConfigStore(tmp_path / "cli.json")
    with pytest.raises(CliError, match="No server URL"):
        resolve_connection(store)
    store.save("https://saved.example", "saved-token")
    assert resolve_connection(store) == ("https://saved.example/api/v1", "saved-token")
    assert resolve_connection(store, "https://saved.example/")[1] == "saved-token"
    monkeypatch.setenv("SHIPSMITH_URL", "https://env.example")
    assert resolve_connection(store) == ("https://env.example/api/v1", None)
    assert resolve_connection(store, "https://override.example") == ("https://override.example/api/v1", None)
    monkeypatch.setenv("SHIPSMITH_TOKEN", "env-token")
    assert resolve_connection(store, "https://override.example")[1] == "env-token"
    assert store.load()["token"] == "saved-token"


def test_request_url_auth_timeout_and_close():
    seen = []
    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"ok": True})
    with ApiClient("https://example.com", "secret", httpx.MockTransport(handler)) as client:
        assert client.request("GET", "/projects", params={"limit": 2}) == {"ok": True}
    assert str(seen[0].url) == "https://example.com/api/v1/projects?limit=2"
    assert seen[0].headers["authorization"] == "Bearer secret"
    assert all(value == 30 for value in seen[0].extensions["timeout"].values())
    assert client._client.is_closed


@pytest.mark.parametrize("status", [301, 302, 307, 400, 401, 403, 500])
def test_http_errors_are_safe_and_redirects_not_followed(status):
    calls = []
    def handler(request):
        calls.append(request)
        return httpx.Response(status, headers={"Location": "https://other.example"}, text="private-response-secret")
    with ApiClient("https://example.com", transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(CliError) as error:
            client.request("GET", "/projects")
    assert len(calls) == 1
    assert "private-response-secret" not in str(error.value)
    if status == 401:
        assert "login" in str(error.value)


@pytest.mark.parametrize("method", ["GET", "POST"])
@pytest.mark.parametrize("failure", [httpx.ConnectError, httpx.ReadTimeout])
def test_network_failure_does_not_retry(method, failure):
    calls = []
    def handler(request):
        calls.append(request)
        raise failure("private-network-secret", request=request)
    with ApiClient("https://example.com", transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(CliError) as error:
            client.request(method, "/deployments")
    assert len(calls) == 1
    assert "private-network-secret" not in str(error.value)
    if method == "POST":
        assert "uncertain" in str(error.value)
        assert "history" in str(error.value)


def test_invalid_json_is_safe():
    with ApiClient("https://example.com", transport=httpx.MockTransport(lambda r: httpx.Response(200, text="secret"))) as client:
        with pytest.raises(CliError, match="invalid JSON"):
            client.request("GET", "/projects")


def test_request_text_snapshot():
    def handler(request):
        assert request.url.path == "/api/v1/deployments/5/logs/download"
        assert request.headers["authorization"] == "Bearer secret"
        return httpx.Response(200, headers={"Content-Type": "text/plain; charset=utf-8"}, text="first\n第二行\n")
    with ApiClient("https://example.com", "secret", httpx.MockTransport(handler)) as client:
        assert client.request_text("GET", "/deployments/5/logs/download") == "first\n第二行\n"


@pytest.mark.parametrize("status", [302, 401, 500])
def test_request_text_uses_safe_http_errors(status):
    with ApiClient("https://example.com", transport=httpx.MockTransport(lambda r: httpx.Response(status, text="private-token"))) as client:
        with pytest.raises(CliError) as error:
            client.request_text("GET", "/deployments/5/logs/download")
    assert "private-token" not in str(error.value)
    if status == 401:
        assert "login" in str(error.value)


@pytest.mark.parametrize("path", ["https://evil.example/path", "//evil.example/path", "/../admin", "/%2e%2e/admin", "/projects#fragment"])
def test_request_rejects_escape_paths(path):
    def unexpected(request):
        pytest.fail("unsafe request reached transport")
    with ApiClient("https://example.com", "secret", httpx.MockTransport(unexpected)) as client:
        with pytest.raises(CliError):
            client.request("GET", path)


def test_anonymous_login_and_no_token_output(capsys):
    def handler(request):
        assert "authorization" not in request.headers
        assert json.loads(request.content) == {"username": "admin", "password": "password"}
        return httpx.Response(200, json={"access_token": "sensitive-token"})
    with ApiClient("https://example.com", transport=httpx.MockTransport(handler)) as client:
        assert client.request("POST", "/auth/login", json={"username": "admin", "password": "password"})["access_token"] == "sensitive-token"
    captured = capsys.readouterr()
    assert not captured.out and not captured.err


def test_explicit_login_url_can_replace_invalid_old_content(tmp_path, monkeypatch):
    monkeypatch.delenv("SHIPSMITH_TOKEN", raising=False)
    store = ConfigStore(tmp_path / "cli.json")
    store.path.write_text("{not valid JSON", encoding="utf-8")
    store.path.chmod(0o600)
    assert resolve_connection(store, "https://new.example", for_login=True) == ("https://new.example/api/v1", None)
    store.save("https://new.example", "new-token")
    assert store.load()["token"] == "new-token"


def test_explicit_ci_credentials_do_not_depend_on_broken_config(tmp_path, monkeypatch):
    store = ConfigStore(tmp_path / "cli.json")
    store.path.write_text("broken", encoding="utf-8")
    monkeypatch.setenv("SHIPSMITH_URL", "https://ci.example")
    monkeypatch.setenv("SHIPSMITH_TOKEN", "ci-token")
    assert resolve_connection(store) == ("https://ci.example/api/v1", "ci-token")


@pytest.mark.parametrize("status", [400, 403, 404, 409, 422])
def test_actionable_http_error_does_not_echo_response_body(status):
    with ApiClient("https://example.com", transport=httpx.MockTransport(lambda r: httpx.Response(status, text="private-value"))) as client:
        with pytest.raises(CliError) as error:
            client.request("GET", "/projects")
    assert str(status) in str(error.value)
    assert "private-value" not in str(error.value)
