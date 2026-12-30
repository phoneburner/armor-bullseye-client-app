"""Unit tests for E.164 input validation and Asterisk ARI WebSocket authentication."""

import asyncio
import base64
import importlib.util
import json
import logging
import sys
import types
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, urlparse

import pytest

from providers.asterisk_provider import AsteriskProvider
from providers.base import CallResult, is_valid_e164


def _import_main():
    """Import main.py, stubbing optional third-party provider SDKs if absent."""
    if "main" in sys.modules:
        return sys.modules["main"]

    if "bandwidth" not in sys.modules and importlib.util.find_spec("bandwidth") is None:
        sys.modules["bandwidth"] = types.ModuleType("bandwidth")

    if "telnyx" not in sys.modules and importlib.util.find_spec("telnyx") is None:
        telnyx_mod = types.ModuleType("telnyx")
        telnyx_mod.Client = MagicMock()
        sys.modules["telnyx"] = telnyx_mod

    if "twilio" not in sys.modules and importlib.util.find_spec("twilio") is None:
        twilio_mod = types.ModuleType("twilio")
        twilio_rest_mod = types.ModuleType("twilio.rest")
        twilio_rest_mod.Client = MagicMock()
        twilio_mod.rest = twilio_rest_mod
        sys.modules["twilio"] = twilio_mod
        sys.modules["twilio.rest"] = twilio_rest_mod

    import main

    return main


def _make_asterisk_provider(
    monkeypatch: pytest.MonkeyPatch,
    *,
    ari_url: str = "https://asterisk.example.internal:8089/ari",
    username: str = "bullseye",
    password: str = "s3cr3t:p@ss&word!",
    endpoint_template: str = "PJSIP/{to_number}@my-trunk",
    context: str = "bullseye-landing",
) -> AsteriskProvider:
    monkeypatch.setenv("ASTERISK_ARI_URL", ari_url)
    monkeypatch.setenv("ASTERISK_ARI_USERNAME", username)
    monkeypatch.setenv("ASTERISK_ARI_PASSWORD", password)
    monkeypatch.setenv("ASTERISK_ENDPOINT_TEMPLATE", endpoint_template)
    monkeypatch.setenv("ASTERISK_CONTEXT", context)
    monkeypatch.setenv("ASTERISK_EXTENSION", "s")
    monkeypatch.setenv("ASTERISK_DIAL_TIMEOUT", "30")
    return AsteriskProvider()


# ---------------------------------------------------------------------------
# Strict E.164 validation helper
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "number",
    [
        "+15551234567",
        "15551234567",
        "+442071234567",
        "12",
        "+123456789012345",
    ],
)
def test_is_valid_e164_accepts_valid_numbers(number: str):
    assert is_valid_e164(number) is True


@pytest.mark.parametrize(
    "bad_number",
    [
        "+15551234567@evil-trunk",
        "+15551234567/evil",
        "PJSIP/+15551234567",
        "+15551234567&PJSIP/1000@evil",
        "+15551234567;param=1",
        "+15551234567\nshutdown",
        "+15551234567\n",
        "+15551234567,evil",
        "+15551234567 evil",
        "",
        "1",
        "+05551234567",
        "05551234567",
        "+1234567890123456",  # 16 digits (> E.164 max 15)
        # Arabic-Indic digits (non-ASCII)
        "+\u0661\u0665\u0665\u0665\u0661\u0662\u0663\u0664\u0665\u0666\u0667",
        None,
        15551234567,
        ["+15551234567"],
    ],
)
def test_is_valid_e164_rejects_invalid_and_metacharacters(bad_number):
    assert is_valid_e164(bad_number) is False


# ---------------------------------------------------------------------------
# AsteriskProvider.place_call defensive validation
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "bad_to",
    [
        "+15551234567@attacker-trunk",
        "+15551234567/100",
        "+15551234567&PJSIP/9999@evil",
        "+15551234567;foo=bar",
        "+15551234567\n",
        "",
        None,
    ],
)
def test_asterisk_place_call_rejects_malicious_to_number(
    monkeypatch: pytest.MonkeyPatch, bad_to
):
    provider = _make_asterisk_provider(monkeypatch)
    on_event = MagicMock()

    with (
        patch("providers.asterisk_provider.ws_connect") as mock_ws_connect,
        patch("providers.asterisk_provider.requests.post") as mock_post,
    ):
        result = provider.place_call("+15550001111", bad_to, on_event=on_event)

    assert result.status == "failed"
    assert result.error_category == "invalid_to_number"
    assert result.error_message == "Destination number is not valid E.164"
    mock_ws_connect.assert_not_called()
    mock_post.assert_not_called()
    on_event.assert_not_called()


@pytest.mark.parametrize(
    "bad_from",
    [
        "+15550001111@attacker",
        "+15550001111/evil",
        "+15550001111&PJSIP/100",
        "+15550001111;tag=1",
        "+15550001111\n",
        "",
        None,
    ],
)
def test_asterisk_place_call_rejects_malicious_from_number(
    monkeypatch: pytest.MonkeyPatch, bad_from
):
    provider = _make_asterisk_provider(monkeypatch)
    on_event = MagicMock()

    with (
        patch("providers.asterisk_provider.ws_connect") as mock_ws_connect,
        patch("providers.asterisk_provider.requests.post") as mock_post,
    ):
        result = provider.place_call(bad_from, "+15552223333", on_event=on_event)

    assert result.status == "failed"
    assert result.error_category == "invalid_from_number"
    assert result.error_message == "From-number is not valid E.164"
    mock_ws_connect.assert_not_called()
    mock_post.assert_not_called()
    on_event.assert_not_called()


# ---------------------------------------------------------------------------
# main.handle_test centralized validation
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "bad_to",
    [
        "+15551234567@evil",
        "+15551234567/evil",
        "+15551234567&PJSIP/100",
        "+15551234567;evil",
        "+15551234567\n",
        None,
    ],
)
def test_handle_test_rejects_malicious_to_number(bad_to):
    main = _import_main()
    provider = MagicMock()
    ws = MagicMock()
    ws.send = AsyncMock()
    test_id = "test-bad-to"

    asyncio.run(
        main.handle_test(
            provider,
            ws,
            {"id": test_id, "from_number": "+15550001111", "to_number": bad_to},
        )
    )

    provider.place_call.assert_not_called()
    assert ws.send.await_count == 1
    sent = json.loads(ws.send.await_args.args[0])
    assert sent == {
        "type": "result",
        "test_id": test_id,
        "call_status": "failed",
        "call_duration": None,
        "provider_call_id": None,
        "error_message": "Destination number is not valid E.164",
        "error_category": "invalid_to_number",
    }
    assert test_id not in main._inflight_tests
    assert test_id not in main._unsent_results


@pytest.mark.parametrize(
    "bad_from",
    [
        "+15550001111@evil",
        "+15550001111/evil",
        "+15550001111&PJSIP/100",
        "+15550001111;evil",
        "+15550001111\n",
        None,
    ],
)
def test_handle_test_rejects_malicious_from_number(bad_from):
    main = _import_main()
    provider = MagicMock()
    ws = MagicMock()
    ws.send = AsyncMock()
    test_id = "test-bad-from"

    asyncio.run(
        main.handle_test(
            provider,
            ws,
            {"id": test_id, "from_number": bad_from, "to_number": "+15552223333"},
        )
    )

    provider.place_call.assert_not_called()
    assert ws.send.await_count == 1
    sent = json.loads(ws.send.await_args.args[0])
    assert sent == {
        "type": "result",
        "test_id": test_id,
        "call_status": "failed",
        "call_duration": None,
        "provider_call_id": None,
        "error_message": "From-number is not valid E.164",
        "error_category": "invalid_from_number",
    }
    assert test_id not in main._inflight_tests
    assert test_id not in main._unsent_results


def test_handle_test_allows_valid_e164_numbers():
    main = _import_main()
    provider = MagicMock()
    provider.place_call.return_value = CallResult(
        status="answered",
        duration=12.5,
        provider_call_id="ch-123",
    )
    ws = MagicMock()
    sent_messages: list[dict] = []

    async def fake_send(raw: str):
        payload = json.loads(raw)
        sent_messages.append(payload)
        if payload.get("type") == "start":
            claim = main._start_acks.get(payload["test_id"])
            if claim is not None and not claim.done():
                claim.set_result("in_progress")

    ws.send = AsyncMock(side_effect=fake_send)
    test_id = "test-valid-e164"

    try:
        asyncio.run(
            main.handle_test(
                provider,
                ws,
                {
                    "id": test_id,
                    "from_number": "+15550001111",
                    "to_number": "+15552223333",
                },
            )
        )
    finally:
        main._unsent_results.pop(test_id, None)

    provider.place_call.assert_called_once()
    call_args = provider.place_call.call_args.args
    assert call_args[:2] == ("+15550001111", "+15552223333")
    assert sent_messages[0] == {"type": "start", "test_id": test_id}
    assert sent_messages[-1]["type"] == "result"
    assert sent_messages[-1]["call_status"] == "answered"
    assert sent_messages[-1]["provider_call_id"] == "ch-123"


# ---------------------------------------------------------------------------
# Asterisk ARI WebSocket Authorization header & URL hygiene
# ---------------------------------------------------------------------------

def test_asterisk_ws_uses_basic_auth_header_and_no_api_key_in_url(
    monkeypatch: pytest.MonkeyPatch,
):
    username = "ari_user"
    password = "p@ss:word&secret=1"
    provider = _make_asterisk_provider(
        monkeypatch,
        ari_url="https://asterisk.example.internal:8089/ari",
        username=username,
        password=password,
    )

    fake_ws = MagicMock()
    fake_ws.recv.side_effect = [
        json.dumps({
            "type": "ChannelStateChange",
            "channel": {"id": "chan-42", "state": "Up"},
        }),
        json.dumps({
            "type": "ChannelDestroyed",
            "channel": {"id": "chan-42"},
            "cause": 16,
        }),
    ]

    fake_resp = MagicMock()
    fake_resp.json.return_value = {"id": "chan-42"}
    fake_resp.raise_for_status.return_value = None

    events: list[tuple[str, dict]] = []

    with (
        patch(
            "providers.asterisk_provider.ws_connect", return_value=fake_ws
        ) as mock_ws_connect,
        patch(
            "providers.asterisk_provider.requests.post", return_value=fake_resp
        ) as mock_post,
    ):
        result = provider.place_call(
            "+15550001111",
            "+15552223333",
            on_event=lambda name, data: events.append((name, data)),
        )

    assert result.status == "answered"
    assert result.provider_call_id == "chan-42"
    assert [name for name, _ in events] == ["dialing", "answered"]

    # Verify WS URL contains no credentials or api_key query param
    mock_ws_connect.assert_called_once()
    ws_url = mock_ws_connect.call_args.args[0]
    ws_kwargs = mock_ws_connect.call_args.kwargs

    parsed = urlparse(ws_url)
    query = parse_qs(parsed.query)
    assert parsed.scheme == "wss"
    assert parsed.path == "/ari/events"
    assert "api_key" not in query
    assert "api_key" not in ws_url
    assert username not in ws_url
    assert password not in ws_url
    assert query == {"app": ["bullseye-monitor"], "subscribeAll": ["true"]}

    # Verify websockets >=14 additional_headers is used with HTTP Basic auth
    assert "extra_headers" not in ws_kwargs
    headers = ws_kwargs["additional_headers"]
    expected_token = base64.b64encode(f"{username}:{password}".encode()).decode("ascii")
    assert headers == {"Authorization": f"Basic {expected_token}"}

    # Verify REST originate received properly interpolated E.164 endpoint
    mock_post.assert_called_once()
    post_params = mock_post.call_args.kwargs["params"]
    assert post_params["endpoint"] == "PJSIP/+15552223333@my-trunk"
    assert post_params["callerId"] == "+15550001111"
    fake_ws.close.assert_called_once()


# ---------------------------------------------------------------------------
# Cleartext HTTP warning for non-loopback ASTERISK_ARI_URL
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "ari_url",
    [
        "http://asterisk.example.internal:8088/ari",
        "http://10.0.0.5:8088/ari",
        "http://192.168.1.50:8088/ari",
        "http://localhost.evil.com:8088/ari",
        "HTTP://pbx.corp:8088/ari",
    ],
)
def test_asterisk_warns_on_cleartext_http_for_non_loopback_host(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    ari_url: str,
):
    secret = "super-secret-ari-password"
    with caplog.at_level(logging.WARNING, logger="providers.asterisk_provider"):
        _make_asterisk_provider(monkeypatch, ari_url=ari_url, password=secret)

    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "cleartext HTTP" in warnings[0]
    assert secret not in warnings[0]


@pytest.mark.parametrize(
    "ari_url",
    [
        "http://localhost:8088/ari",
        "http://localhost.:8088/ari",
        "http://127.0.0.1:8088/ari",
        "http://127.0.0.2:8088/ari",
        "http://[::1]:8088/ari",
        "https://asterisk.example.internal:8089/ari",
        "https://10.0.0.5:8089/ari",
    ],
)
def test_asterisk_no_warning_for_loopback_or_https(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    ari_url: str,
):
    with caplog.at_level(logging.WARNING, logger="providers.asterisk_provider"):
        _make_asterisk_provider(monkeypatch, ari_url=ari_url)

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert warnings == []
