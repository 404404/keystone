"""Direct trusted-LAN management must remain separate from read access and proxy trust."""

from types import SimpleNamespace

import pytest
from aiohttp.test_utils import TestClient, TestServer

from keystone import web_ui
from keystone.config import load_config
from keystone.management_lan import normalize_management_hosts, normalize_management_networks

HOST = "dashboard.example:8088"
HEADERS = {"Host": HOST, "Origin": f"http://{HOST}", "Sec-Fetch-Site": "same-origin"}


def app_for(**overrides):
    async def refresh(_device):
        return True

    options = {
        "management_auth_mode": "trusted_lan",
        "management_trusted_clients": ["127.0.0.1/32"],
        "management_allowed_hosts": [HOST],
        "management_allow_http": True,
        "onvif_profile_refresh": refresh,
    }
    options.update(overrides)
    return web_ui.create_status_app(lambda: {}, list, **options)


@pytest.mark.parametrize("value", ["0.0.0.0/0", "::/0", "8.8.8.8", "192.168.0.0/8", "*"])
def test_reject_broad_or_public_networks(value):
    with pytest.raises(ValueError):
        normalize_management_networks([value])


def test_network_and_host_validation():
    assert normalize_management_networks(["192.168.1.2", "fd00::12/128"]) == [
        "192.168.1.2/32", "fd00::12/128"
    ]
    assert normalize_management_hosts(["[::1]:8088", HOST]) == ["[::1]:8088", HOST]
    for host in ("*.example", "example/path", "user@example", "example:0", "example,evil"):
        with pytest.raises(ValueError):
            normalize_management_hosts([host])


@pytest.mark.parametrize("options", [
    {"management_trusted_clients": []},
    {"management_allowed_hosts": []},
    {"management_trusted_clients": ["192.168.1.1"]},
    {"management_allow_http": False},
    {"management_trusted_proxies": ["127.0.0.1"]},
])
async def test_no_implicit_trust(options):
    async with TestClient(TestServer(app_for(**options))) as client:
        status = await (await client.get("/api/management/session", headers=HEADERS)).json()
        assert not status["canStartTrustedSession"]
        response = await client.post("/api/management/trusted-session", json={}, headers=HEADERS)
        assert response.status == 403


async def test_trusted_session_checks_origin_host_csrf_and_expiry(monkeypatch):
    async with TestClient(TestServer(app_for(allowed_clients=["127.0.0.1"]))) as client:
        for extra in (
            {"Origin": "http://evil.example"}, {"Host": "evil.example"},
            {"Sec-Fetch-Site": "cross-site"}, {"Origin": "http://[invalid"},
            {"X-Forwarded-For": "127.0.0.1"}, {"X-Real-IP": "127.0.0.1"},
            {"X-Forwarded-Proto": "https"}, {"Forwarded": "for=127.0.0.1"},
            {"Origin": f"https://{HOST}"},
        ):
            response = await client.post("/api/management/trusted-session", json={}, headers={**HEADERS, **extra})
            assert response.status == 403
        response = await client.post("/api/management/trusted-session", json={}, headers=HEADERS)
        assert response.status == 200
        cookie = response.cookies["keystone_management"]
        assert cookie["httponly"] and cookie["samesite"] == "Strict" and not cookie["secure"]
        csrf = (await response.json())["csrfToken"]
        payload = {"deviceId": "CAM1"}
        endpoint = "/api/onvif/profiles/refresh"
        assert (await client.post(endpoint, json=payload, headers=HEADERS)).status == 403
        authorized = {**HEADERS, "X-CSRF-Token": csrf}
        assert (await client.post(endpoint, json=payload, headers=authorized)).status == 200
        # A copied cookie is unusable when the request source is no longer trusted.
        assert (await client.post(endpoint, json=payload, headers={**authorized, "X-Forwarded-For": "127.0.0.1"})).status == 403
        monkeypatch.setattr(web_ui, "time", SimpleNamespace(monotonic=lambda: float("inf")))
        assert (await client.post(endpoint, json=payload, headers=authorized)).status == 401


async def test_view_allowlist_is_independent():
    async with TestClient(TestServer(app_for(allowed_clients=["192.168.1.1"]))) as client:
        assert (await client.get("/api/status", headers=HEADERS)).status == 403
        assert (await client.post("/api/management/trusted-session", json={}, headers=HEADERS)).status == 403


async def test_logout_revokes_session():
    async with TestClient(TestServer(app_for())) as client:
        response = await client.post("/api/management/trusted-session", json={}, headers=HEADERS)
        csrf = (await response.json())["csrfToken"]
        cookie = {"keystone_management": response.cookies["keystone_management"].value}
        assert (await client.delete("/api/management/session", headers={**HEADERS, "X-CSRF-Token": csrf})).status == 200
        status = await client.get("/api/management/session", headers={"Host": HOST}, cookies=cookie)
        assert not (await status.json())["authenticated"]


def test_config_defaults_and_environment(monkeypatch, tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("web: {}\n")
    assert load_config(path).web.management_auth_mode == "password"
    monkeypatch.setenv("KEYSTONE_WEB_MANAGEMENT_AUTH_MODE", "trusted_lan")
    monkeypatch.setenv("KEYSTONE_WEB_MANAGEMENT_TRUSTED_CLIENTS", "192.168.1.2,fd00::12")
    monkeypatch.setenv("KEYSTONE_WEB_MANAGEMENT_ALLOWED_HOSTS", HOST)
    monkeypatch.setenv("KEYSTONE_WEB_MANAGEMENT_ALLOW_HTTP", "true")
    config = load_config(path)
    assert config.web.management_trusted_clients == ["192.168.1.2/32", "fd00::12/128"]
    assert config.web.management_allowed_hosts == [HOST]
    assert config.web.management_allow_http is True


async def test_http_browser_read_without_fetch_metadata_requires_non_simple_header():
    async with TestClient(TestServer(app_for())) as client:
        response = await client.post("/api/management/trusted-session", json={}, headers=HEADERS)
        cookie = {"keystone_management": response.cookies["keystone_management"].value}
        endpoint = "/api/management/session"
        assert (await client.get(endpoint, headers={"Host": HOST}, cookies=cookie)).status == 403
        headers = {"Host": HOST, "X-Keystone-Read": "1"}
        assert (await client.get(endpoint, headers=headers, cookies=cookie)).status == 200
        for extra in ({"Origin": "http://evil.example"}, {"Sec-Fetch-Site": "cross-site"},
                      {"Referer": "http://evil.example/"}):
            assert (await client.get(endpoint, headers={**headers, **extra}, cookies=cookie)).status == 403
