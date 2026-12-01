from subprocess import CompletedProcess

import pytest
from fastapi.testclient import TestClient

from harvester import settings, sources
from harvester.app import create_app


@pytest.fixture
def keychain(monkeypatch):
    saved = {}
    monkeypatch.delenv("OPENALEX_API_KEY", raising=False)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "fixture")
    monkeypatch.setattr(settings, "can_save_openalex_key", lambda: True)
    settings._keychain_openalex_key.cache_clear()

    def security(args, **options):
        if args == ["/usr/bin/security", "-q", "-i"]:
            assert options["stdout"] is settings.subprocess.DEVNULL
            assert options["stderr"] is settings.subprocess.DEVNULL
            command, hexadecimal = options["input"].rstrip("\n").rsplit(" ", 1)
            assert command == "add-generic-password -U -a api -s com.literatureharvester.openalex -X"
            saved["openalex"] = bytes.fromhex(hexadecimal).decode("ascii")
            return CompletedProcess(args, 0)
        assert args == ["/usr/bin/security", "find-generic-password", "-a", "api", "-s",
                        "com.literatureharvester.openalex", "-w"]
        return CompletedProcess(args, int("openalex" not in saved), saved.get("openalex", "") + "\n")

    monkeypatch.setattr(settings.subprocess, "run", security)
    yield saved
    settings._keychain_openalex_key.cache_clear()


def test_key_settings_apply_to_requests_immediately_with_no_secret_in_responses(tmp_path, monkeypatch, keychain):
    token = "fake-openalex-secret-for-test"
    received = []

    def read(url, params, *, bearer_token=""):
        received.append(bearer_token)
        assert token not in url and token not in str(params)
        return url, b'{"results":[]}'

    monkeypatch.setattr(sources, "_read_metadata", read)
    monkeypatch.setattr(sources, "_openalex_cooldown_until", 0)
    monkeypatch.setattr(sources, "_openalex_credential_id", b"")
    monkeypatch.setattr(sources, "_openalex_pause_reason", "")
    with TestClient(create_app(tmp_path)) as client:
        config = client.get("/api/config")
        assert config.json()["openalex_credential_source"] == "anonymous"
        sources.fetch_page("openalex", "retrieval", None, None)
        updated = client.put("/api/config/openalex-key", json={"key": " " + token + " "})
        assert updated.status_code == 200
        assert updated.json() == {"openalex_configured": True, "openalex_credential_source": "keychain",
                                  "openalex_key_editable": True}
        assert token not in updated.text and token not in client.get("/api/config").text
        assert keychain["openalex"] == token
        assert client.app.state.store.settings(settings.defaults()) == (0, settings.defaults())
        sources.fetch_page("openalex", "retrieval", None, None)
        assert received == ["", token]
        page = client.get("/settings")
        assert 'id="settings-openalex-key" type="password"' in page.text
        assert token not in page.text

    settings._keychain_openalex_key.cache_clear()
    with TestClient(create_app(tmp_path)) as client:
        assert client.get("/api/config").json()["openalex_credential_source"] == "keychain"


def test_env_precedence_and_blank_preserving_keychain(tmp_path, monkeypatch, keychain):
    env_token = "fixture-env-key"
    stored_token = "fixture-stored-key"
    monkeypatch.setenv("OPENALEX_API_KEY", env_token)
    with TestClient(create_app(tmp_path)) as client:
        result = client.put("/api/config/openalex-key", json={"key": stored_token})
        assert result.status_code == 200 and result.json()["openalex_credential_source"] == "environment"
        assert all(value not in result.text for value in (env_token, stored_token))
        assert keychain["openalex"] == stored_token
        assert settings.openalex_api_key() == env_token
        monkeypatch.delenv("OPENALEX_API_KEY")
        result = client.put("/api/config/openalex-key", json={"key": "   "})
        assert result.json()["openalex_credential_source"] == "keychain"
        assert settings.openalex_api_key() == stored_token


def test_only_local_json_can_write_and_invalid_secrets_are_redacted(tmp_path, keychain):
    endpoint = "/api/config/openalex-key"
    submitted = "fixture do not echo"
    with TestClient(create_app(tmp_path)) as client:
        host = {"Host": "custom-workbench.example"}
        assert client.get("/api/config", headers=host).status_code == 200
        blocked = client.put(endpoint, json={"key": submitted}, headers=host)
        assert blocked.status_code == 403 and submitted not in blocked.text
        for value in (submitted, {"value": submitted}):
            rejected = client.put(endpoint, json={"key": value})
            assert rejected.status_code == 422 and submitted not in rejected.text
        assert client.put(endpoint, content=submitted, headers={"Content-Type": "text/plain"}).status_code == 415
        assert not keychain
