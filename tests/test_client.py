"""HTTP client host fallback, 429, TTS audio, STT hosts. No live xAI."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.supergrok.client import GrokClient
from custom_components.supergrok.const import (
    CLIENT_IDENTIFIER,
    GROK_CLI_VERSION,
    MEDIA_API_BASES,
    STT_FORMAT_LANGUAGES,
    STT_HA_LANGUAGES,
    TTS_HA_LANGUAGES,
    TTS_LANGUAGE_MAP,
    stt_format_language,
    tts_api_language,
)
from custom_components.supergrok.oauth import OAuthTokens

TOKENS = OAuthTokens(
    access_token="access",
    refresh_token="refresh",
    expires_at=9999999999,
)


class FakeResp:
    """Minimal aiohttp response."""

    def __init__(self, status: int, body, headers: dict | None = None) -> None:
        self.status = status
        if isinstance(body, (bytes, bytearray)):
            self._body = bytes(body)
        elif isinstance(body, str):
            self._body = body.encode()
        else:
            self._body = json.dumps(body).encode()
        self.headers = headers or {"Content-Type": "application/json"}

    async def read(self) -> bytes:
        return self._body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class FakeSession:
    """Queue of FakeResp values for request/post."""

    def __init__(self, responses: list[FakeResp]) -> None:
        self.responses = list(responses)
        self.calls: list[tuple[str, str, dict]] = []

    def request(self, method: str, url: str, **kwargs):
        self.calls.append((method, url, kwargs))
        if not self.responses:
            raise AssertionError(f"unexpected {method} {url}")
        return self.responses.pop(0)

    def post(self, url: str, **kwargs):
        return self.request("POST", url, **kwargs)


def _client():
    return GrokClient(MagicMock(), TOKENS)


def test_client_version_is_the_cli_constant_and_manifest_is_not_read(monkeypatch) -> None:
    """CLI proxy headers use GROK_CLI_VERSION. Setup does not open manifest.json."""

    def explode(*_args, **_kwargs):
        raise AssertionError("manifest.json was read")

    monkeypatch.setattr("pathlib.Path.read_text", explode)
    monkeypatch.setattr("pathlib.Path.read_bytes", explode)
    client = GrokClient(MagicMock(), TOKENS)
    assert client._client_version == GROK_CLI_VERSION
    headers = client._headers(base="https://cli-chat-proxy.grok.com/v1")
    assert headers["x-grok-client-version"] == GROK_CLI_VERSION
    major, minor, patch = (int(part) for part in GROK_CLI_VERSION.split("."))
    assert (major, minor, patch) >= (1, 0, 13)


async def test_chat_falls_back_from_426_to_second_host() -> None:
    """426 on grok.com continues to api.grok.com instead of failing chat."""
    session = FakeSession(
        [
            FakeResp(
                426,
                {
                    "error": (
                        "Your Grok CLI version is outdated. "
                        "Please update to version 1.0.13 or later"
                    )
                },
            ),
            FakeResp(
                200,
                {
                    "choices": [
                        {
                            "message": {"content": "hello"},
                            "finish_reason": "stop",
                        }
                    ]
                },
            ),
        ]
    )
    client = _client()
    with patch(
        "custom_components.supergrok.client.async_get_clientsession",
        return_value=session,
    ):
        result = await client.chat(model="grok-4.6", messages=[{"role": "user", "content": "hi"}])
    assert result.text == "hello"
    assert "cli-chat-proxy.grok.com" in session.calls[0][1]
    assert "api.grok.com" in session.calls[1][1]
    assert session.calls[0][2]["headers"]["x-grok-client-version"] == GROK_CLI_VERSION


async def test_chat_falls_back_from_402_to_second_host() -> None:
    """402 on grok.com continues to api.grok.com."""
    session = FakeSession(
        [
            FakeResp(402, {"error": "payment"}),
            FakeResp(
                200,
                {
                    "choices": [
                        {
                            "message": {"content": "hello"},
                            "finish_reason": "stop",
                        }
                    ]
                },
            ),
        ]
    )
    client = _client()
    with patch(
        "custom_components.supergrok.client.async_get_clientsession",
        return_value=session,
    ):
        result = await client.chat(model="grok-4.6", messages=[{"role": "user", "content": "hi"}])
    assert result.text == "hello"
    assert "cli-chat-proxy.grok.com" in session.calls[0][1]
    assert "api.grok.com" in session.calls[1][1]


async def test_429_retries_then_succeeds() -> None:
    """429 sleeps and retries the same host."""
    session = FakeSession(
        [
            FakeResp(429, {"error": "rate"}, headers={"Retry-After": "0", "Content-Type": "application/json"}),
            FakeResp(
                200,
                {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]},
            ),
        ]
    )
    client = _client()
    with (
        patch(
            "custom_components.supergrok.client.async_get_clientsession",
            return_value=session,
        ),
        patch("custom_components.supergrok.client.asyncio.sleep", new=AsyncMock()),
    ):
        result = await client.chat(model="grok-4.6", messages=[{"role": "user", "content": "hi"}])
    assert result.text == "ok"
    assert len(session.calls) == 2
    assert session.calls[0][1] == session.calls[1][1]


async def test_tts_raw_audio_is_one_post() -> None:
    """audio/mpeg is returned on the first walk; no second POST."""
    audio = b"ID3fake-mp3"
    session = FakeSession(
        [FakeResp(200, audio, headers={"Content-Type": "audio/mpeg"})]
    )
    client = _client()
    with patch(
        "custom_components.supergrok.client.async_get_clientsession",
        return_value=session,
    ):
        body, content_type = await client.tts(text="hello", voice_id="eve")
    assert body == audio
    assert content_type == "audio/mpeg"
    assert len(session.calls) == 1
    payload = session.calls[0][2].get("json") or {}
    assert payload.get("language") == "en"
    assert payload["language"] is not None


def test_tts_api_language_maps_ha_tags() -> None:
    """HA Assist tags become xAI TTS codes, never STT short codes for pt/es."""
    assert tts_api_language("en-US") == "en"
    assert tts_api_language("en-GB") == "en"
    assert tts_api_language("en") == "en"
    assert tts_api_language("en_US") == "en"
    assert tts_api_language("pt-BR") == "pt-BR"
    assert tts_api_language("pt-PT") == "pt-PT"
    assert tts_api_language("es-ES") == "es-ES"
    assert tts_api_language("es-MX") == "es-MX"
    assert tts_api_language("zh-CN") == "zh"
    assert tts_api_language("fr-FR") == "fr"
    assert tts_api_language("de-DE") == "de"
    assert tts_api_language(None) == "en"
    assert tts_api_language("") == "en"
    assert tts_api_language("unknown") == "en"
    assert tts_api_language("auto") == "auto"
    assert tts_api_language("PT-br") == "pt-BR"
    assert tts_api_language("pt-BR") != stt_format_language("pt-BR")
    assert tts_api_language("es-ES") != stt_format_language("es-ES")
    for tag in TTS_HA_LANGUAGES:
        mapped = tts_api_language(tag)
        assert mapped is not None
        assert mapped == TTS_LANGUAGE_MAP[tag]


@pytest.mark.parametrize(
    ("ha_language", "api_language"),
    [
        (None, "en"),
        ("en-US", "en"),
        ("pt-BR", "pt-BR"),
        ("zh-CN", "zh"),
        ("es-ES", "es-ES"),
        ("es-MX", "es-MX"),
        ("fr-FR", "fr"),
    ],
)
async def test_tts_json_always_includes_language(
    ha_language: str | None, api_language: str
) -> None:
    """POST /v1/tts always sets language; omitting it 422s on xAI."""
    audio = b"ID3fake-mp3"
    session = FakeSession(
        [FakeResp(200, audio, headers={"Content-Type": "audio/mpeg"})]
    )
    client = _client()
    with patch(
        "custom_components.supergrok.client.async_get_clientsession",
        return_value=session,
    ):
        await client.tts(text="hello", voice_id="eve", language=ha_language)
    payload = session.calls[0][2].get("json") or {}
    assert "language" in payload
    assert payload["language"] == api_language
    assert payload["language"] is not None
    assert "lang" not in payload
    assert "locale" not in payload


def _form_text_fields(form) -> dict[str, str]:
    """Pull text fields from aiohttp.FormData (version-tolerant)."""
    fields: dict[str, str] = {}
    for item in getattr(form, "_fields", ()):
        name = None
        value = None
        if isinstance(item, tuple) and item:
            first = item[0]
            if isinstance(first, str):
                name = first
                value = item[1] if len(item) > 1 else None
            elif hasattr(first, "get"):
                name = first.get("name")
                value = item[2] if len(item) > 2 else item[1] if len(item) > 1 else None
        if not name or isinstance(value, (bytes, bytearray)):
            continue
        if isinstance(value, str):
            fields[name] = value
    return fields


def _form_field_names(form) -> list[str]:
    """Field names in multipart order, including the file field."""
    names: list[str] = []
    for item in getattr(form, "_fields", ()):
        if not (isinstance(item, tuple) and item):
            continue
        first = item[0]
        if isinstance(first, str):
            names.append(first)
        elif hasattr(first, "get") and first.get("name"):
            names.append(str(first.get("name")))
    return names


def _assert_stt_format_language(form, expected_language: str) -> None:
    """language and format=true are always paired; file stays last."""
    fields = _form_text_fields(form)
    names = _form_field_names(form)
    assert fields.get("format") == "true"
    assert fields.get("language") == expected_language
    assert expected_language in STT_FORMAT_LANGUAGES
    assert "-" not in expected_language
    assert expected_language != "en-US"
    assert names[-1] == "file"


def test_stt_format_language_maps_bcp47_to_short_code() -> None:
    """HA Assist tags become ISO 639-1 codes, never TTS_LANGUAGE_MAP values."""
    assert stt_format_language("en-US") == "en"
    assert stt_format_language("en-GB") == "en"
    assert stt_format_language("pt-BR") == "pt"
    assert stt_format_language("pt-PT") == "pt"
    assert stt_format_language("de-DE") == "de"
    assert stt_format_language("es-MX") == "es"
    assert stt_format_language("es-ES") == "es"
    assert stt_format_language("ja-JP") == "ja"
    assert stt_format_language("fil") == "fil"
    assert stt_format_language("fil-PH") == "fil"
    assert stt_format_language("en_US") == "en"
    assert stt_format_language("pt-BR") != TTS_LANGUAGE_MAP["pt-BR"]
    assert stt_format_language("es-ES") != TTS_LANGUAGE_MAP["es-ES"]
    assert stt_format_language("zh-CN") is None
    assert stt_format_language("bn") is None
    assert stt_format_language(None) is None
    assert stt_format_language("") is None
    assert stt_format_language("  ") is None
    assert (stt_format_language("zh-CN") or "en") == "en"
    assert (stt_format_language(None) or "en") == "en"
    for tag in STT_HA_LANGUAGES:
        mapped = stt_format_language(tag)
        if mapped is not None:
            assert mapped in STT_FORMAT_LANGUAGES
            assert "-" not in mapped
    for tag in STT_HA_LANGUAGES:
        mapped = stt_format_language(tag)
        if mapped is not None:
            assert mapped in STT_FORMAT_LANGUAGES
            assert "-" not in mapped


async def test_stt_prefers_grok_com() -> None:
    """STT hits grok.com first and sends language whenever format is true."""
    session = FakeSession([FakeResp(200, {"text": "lights on"})])
    client = _client()
    with patch(
        "custom_components.supergrok.client.async_get_clientsession",
        return_value=session,
    ):
        text = await client.stt(
            audio=b"RIFF....",
            filename="speech.wav",
            content_type="audio/wav",
            language="en-US",
        )
    assert text == "lights on"
    method, url, kwargs = session.calls[0]
    assert method == "POST"
    assert url.startswith(MEDIA_API_BASES[0])
    assert "/stt" in url
    form = kwargs.get("data")
    assert form is not None
    _assert_stt_format_language(form, "en")


async def test_stt_falls_back_to_api_xai() -> None:
    """402 on grok.com STT continues to api.grok.com."""
    session = FakeSession(
        [
            FakeResp(402, {"error": "payment"}),
            FakeResp(200, {"text": "ok"}),
        ]
    )
    client = _client()
    with patch(
        "custom_components.supergrok.client.async_get_clientsession",
        return_value=session,
    ):
        text = await client.stt(
            audio=b"RIFF",
            filename="speech.wav",
            content_type="audio/wav",
            language="de-DE",
        )
    assert text == "ok"
    assert "cli-chat-proxy.grok.com" in session.calls[0][1]
    assert "api.grok.com" in session.calls[1][1]
    for _method, _url, kwargs in session.calls:
        _assert_stt_format_language(kwargs.get("data"), "de")


async def test_stt_falls_back_from_426_to_second_host() -> None:
    """426 on grok.com STT continues to api.grok.com."""
    session = FakeSession(
        [
            FakeResp(426, {"error": "outdated"}),
            FakeResp(200, {"text": "ok"}),
        ]
    )
    client = _client()
    with patch(
        "custom_components.supergrok.client.async_get_clientsession",
        return_value=session,
    ):
        text = await client.stt(
            audio=b"RIFF",
            filename="speech.wav",
            content_type="audio/wav",
            language="de-DE",
        )
    assert text == "ok"
    assert "cli-chat-proxy.grok.com" in session.calls[0][1]
    assert "api.grok.com" in session.calls[1][1]


async def test_stt_maps_bcp47_on_pcm_and_container() -> None:
    """PCM and WAV/OGG attempts both send the short code with format=true."""
    session = FakeSession(
        [
            FakeResp(400, {"error": "Field 'language' is required when 'format' is true"}),
            FakeResp(200, {"text": "luzes"}),
        ]
    )
    client = _client()
    with patch(
        "custom_components.supergrok.client.async_get_clientsession",
        return_value=session,
    ):
        text = await client.stt(
            audio=b"RIFF....",
            filename="speech.wav",
            content_type="audio/wav",
            sample_rate=16000,
            raw_pcm=b"\x00\x00",
            language="pt-BR",
        )
    assert text == "luzes"
    assert len(session.calls) == 2
    for _method, _url, kwargs in session.calls:
        fields = _form_text_fields(kwargs.get("data"))
        assert fields.get("format") == "true"
        assert fields.get("language") == "pt"
        _assert_stt_format_language(kwargs.get("data"), "pt")


async def test_stt_defaults_unsupported_language_to_en_with_format() -> None:
    """zh is not an STT format lang; default en + format=true for this house."""
    session = FakeSession([FakeResp(200, {"text": "ok"})])
    client = _client()
    with patch(
        "custom_components.supergrok.client.async_get_clientsession",
        return_value=session,
    ):
        text = await client.stt(
            audio=b"RIFF",
            filename="speech.wav",
            content_type="audio/wav",
            language="zh-CN",
        )
    assert text == "ok"
    _assert_stt_format_language(session.calls[0][2].get("data"), "en")


async def test_stt_defaults_missing_language_to_en_with_format() -> None:
    """No HA language still sends language=en and format=true together."""
    session = FakeSession([FakeResp(200, {"text": "ok"})])
    client = _client()
    with patch(
        "custom_components.supergrok.client.async_get_clientsession",
        return_value=session,
    ):
        text = await client.stt(
            audio=b"RIFF",
            filename="speech.wav",
            content_type="audio/wav",
        )
    assert text == "ok"
    _assert_stt_format_language(session.calls[0][2].get("data"), "en")


async def test_stt_never_sends_en_us_with_format() -> None:
    """en-US / en_US must become en before format=true."""
    session = FakeSession(
        [
            FakeResp(200, {"text": "ok"}),
            FakeResp(200, {"text": "ok"}),
        ]
    )
    client = _client()
    with patch(
        "custom_components.supergrok.client.async_get_clientsession",
        return_value=session,
    ):
        await client.stt(
            audio=b"RIFF",
            filename="speech.wav",
            content_type="audio/wav",
            language="en-US",
        )
        await client.stt(
            audio=b"RIFF",
            filename="speech.wav",
            content_type="audio/wav",
            language="en_US",
        )
    for _method, _url, kwargs in session.calls:
        fields = _form_text_fields(kwargs.get("data"))
        assert fields.get("language") == "en"
        assert fields.get("format") == "true"
        assert fields.get("language") != "en-US"


async def test_stt_stops_after_pcm_and_wav_400() -> None:
    """Both containers 400ing must not retry the same bad payload."""
    session = FakeSession(
        [
            FakeResp(400, {"error": "bad request"}),
            FakeResp(400, {"error": "bad request"}),
            FakeResp(200, {"text": "should not run"}),
        ]
    )
    client = _client()
    with patch(
        "custom_components.supergrok.client.async_get_clientsession",
        return_value=session,
    ):
        with pytest.raises(HomeAssistantError, match="400"):
            await client.stt(
                audio=b"RIFF....",
                filename="speech.wav",
                content_type="audio/wav",
                sample_rate=16000,
                raw_pcm=b"\x00\x00",
                language="en-US",
            )
    assert len(session.calls) == 2
    for _method, _url, kwargs in session.calls:
        _assert_stt_format_language(kwargs.get("data"), "en")


async def test_headers_identify_as_ha_supergrok() -> None:
    """grok.com requests send ha-supergrok, not grok-shell, on the first try."""
    session = FakeSession(
        [
            FakeResp(
                200,
                {"choices": [{"message": {"content": "hi"}, "finish_reason": "stop"}]},
            )
        ]
    )
    client = _client()
    with patch(
        "custom_components.supergrok.client.async_get_clientsession",
        return_value=session,
    ):
        await client.chat(model="grok-4.6", messages=[{"role": "user", "content": "hi"}])
    headers = session.calls[0][2]["headers"]
    assert headers["x-grok-client-identifier"] == CLIENT_IDENTIFIER
    assert headers["x-xai-token-auth"] == "xai-grok-cli"
    assert headers["x-grok-client-version"] == GROK_CLI_VERSION


async def test_chat_stream_yields_content_then_finish() -> None:
    """SSE chunks become content deltas plus a finish event."""

    class StreamResp(FakeResp):
        def __init__(self) -> None:
            super().__init__(200, b"")
            chunks = [
                b'data: {"choices":[{"delta":{"content":"Hel"}}]}\n',
                b'data: {"choices":[{"delta":{"content":"lo"},"finish_reason":"stop"}]}\n',
                b"data: [DONE]\n",
            ]

            async def _iter():
                for chunk in chunks:
                    yield chunk

            self.content = _iter()

    session = FakeSession([StreamResp()])
    client = _client()
    events = []
    with patch(
        "custom_components.supergrok.client.async_get_clientsession",
        return_value=session,
    ):
        async for event in client.chat_stream(
            model="grok-4.6", messages=[{"role": "user", "content": "hi"}]
        ):
            events.append(event)
    assert events[0]["content"] == "Hel"
    assert events[1]["content"] == "lo"
    assert events[-1]["finish_reason"] == "stop"
    assert events[-1]["tool_calls"] == []


async def test_chat_stream_falls_back_from_426_to_second_host() -> None:
    """426 on grok.com streaming continues to api.grok.com."""

    class StreamResp(FakeResp):
        def __init__(self) -> None:
            super().__init__(200, b"")
            chunks = [
                b'data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}\n',
                b"data: [DONE]\n",
            ]

            async def _iter():
                for chunk in chunks:
                    yield chunk

            self.content = _iter()

    session = FakeSession(
        [
            FakeResp(426, {"error": "outdated"}),
            StreamResp(),
        ]
    )
    client = _client()
    events = []
    with patch(
        "custom_components.supergrok.client.async_get_clientsession",
        return_value=session,
    ):
        async for event in client.chat_stream(
            model="grok-4.6", messages=[{"role": "user", "content": "hi"}]
        ):
            events.append(event)
    assert events[0]["content"] == "ok"
    assert "cli-chat-proxy.grok.com" in session.calls[0][1]
    assert "api.grok.com" in session.calls[1][1]


async def test_chat_stream_reads_tool_args_from_delta_and_message() -> None:
    """xAI may put the whole tool call on message, or args at the top level."""

    class StreamResp(FakeResp):
        def __init__(self) -> None:
            super().__init__(200, b"")
            name_only = {
                "choices": [
                    {
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "id": "call_1",
                                    "function": {"name": "create_diaper_change"},
                                }
                            ]
                        }
                    }
                ]
            }
            complete = {
                "choices": [
                    {
                        "delta": {},
                        "message": {
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "id": "call_1",
                                    "function": {
                                        "name": "create_diaper_change",
                                        "arguments": '{"child_id": 1, "wet": true}',
                                    },
                                }
                            ]
                        },
                        "finish_reason": "tool_calls",
                    }
                ]
            }
            chunks = [
                f"data: {json.dumps(name_only)}\n".encode(),
                f"data: {json.dumps(complete)}\n".encode(),
                b"data: [DONE]\n",
            ]

            async def _iter():
                for chunk in chunks:
                    yield chunk

            self.content = _iter()

    session = FakeSession([StreamResp()])
    client = _client()
    events = []
    with patch(
        "custom_components.supergrok.client.async_get_clientsession",
        return_value=session,
    ):
        async for event in client.chat_stream(
            model="grok-4.6", messages=[{"role": "user", "content": "log a diaper"}]
        ):
            events.append(event)
    finish = events[-1]
    assert finish["finish_reason"] == "tool_calls"
    assert len(finish["tool_calls"]) == 1
    assert finish["tool_calls"][0]["name"] == "create_diaper_change"
    assert finish["tool_calls"][0]["arguments"] == {"child_id": 1, "wet": True}


async def test_chat_stream_concatenates_function_argument_fragments() -> None:
    """OpenAI-shaped argument fragments must still assemble into one JSON object."""

    class StreamResp(FakeResp):
        def __init__(self) -> None:
            super().__init__(200, b"")
            chunks = [
                {
                    "choices": [
                        {
                            "delta": {
                                "tool_calls": [
                                    {
                                        "index": 0,
                                        "id": "call_1",
                                        "function": {
                                            "name": "create_diaper_change",
                                            "arguments": '{"child_id"',
                                        },
                                    }
                                ]
                            }
                        }
                    ]
                },
                {
                    "choices": [
                        {
                            "delta": {
                                "tool_calls": [
                                    {
                                        "index": 0,
                                        "function": {"arguments": ': 1}'},
                                    }
                                ]
                            },
                            "finish_reason": "tool_calls",
                        }
                    ]
                },
            ]
            encoded = [f"data: {json.dumps(chunk)}\n".encode() for chunk in chunks]
            encoded.append(b"data: [DONE]\n")

            async def _iter():
                for chunk in encoded:
                    yield chunk

            self.content = _iter()

    session = FakeSession([StreamResp()])
    client = _client()
    events = []
    with patch(
        "custom_components.supergrok.client.async_get_clientsession",
        return_value=session,
    ):
        async for event in client.chat_stream(
            model="grok-4.6", messages=[{"role": "user", "content": "log a diaper"}]
        ):
            events.append(event)
    assert events[-1]["tool_calls"][0]["arguments"] == {"child_id": 1}


async def test_chat_parses_top_level_tool_arguments() -> None:
    """Non-stream Responses-shaped tool calls must not collapse to {}."""
    session = FakeSession(
        [
            FakeResp(
                200,
                {
                    "choices": [
                        {
                            "message": {
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "call_1",
                                        "name": "create_diaper_change",
                                        "arguments": '{"child_id": 1, "solid": false}',
                                    }
                                ],
                            },
                            "finish_reason": "tool_calls",
                        }
                    ]
                },
            )
        ]
    )
    client = _client()
    with patch(
        "custom_components.supergrok.client.async_get_clientsession",
        return_value=session,
    ):
        result = await client.chat(
            model="grok-4.6", messages=[{"role": "user", "content": "log a diaper"}]
        )
    assert result.tool_calls[0]["arguments"] == {"child_id": 1, "solid": False}


async def test_empty_stt_raises() -> None:
    """Empty transcript is an error, not a hang."""
    session = FakeSession([FakeResp(200, {"duration": 1.2})])
    client = _client()
    with patch(
        "custom_components.supergrok.client.async_get_clientsession",
        return_value=session,
    ):
        with pytest.raises(HomeAssistantError, match="no text"):
            await client.stt(
                audio=b"RIFF",
                filename="speech.wav",
                content_type="audio/wav",
                language="en-US",
            )


async def test_list_models_refreshes_instead_of_freezing() -> None:
    """A new Grok release shows up on the next picker, not only after a reload."""
    session = FakeSession(
        [
            FakeResp(200, {"data": [{"id": "grok-4.6", "created": 1}]}),
            FakeResp(200, {"data": [{"id": "grok-4.6", "created": 1}, {"id": "grok-4.7", "created": 2}]}),
        ]
    )
    client = _client()
    with patch(
        "custom_components.supergrok.client.async_get_clientsession",
        return_value=session,
    ), patch("custom_components.supergrok.client.asyncio.sleep", new=AsyncMock()):
        assert await client.list_models() == ["grok-4.6"]
        assert await client.list_models() == ["grok-4.6"]
        assert await client.list_models(refresh=True) == ["grok-4.6", "grok-4.7"]
        assert client.models_created["grok-4.7"] == 2
        # A failed refresh keeps the last good list.
        session.responses = [FakeResp(500, {"error": "down"})] * 8
        assert await client.list_models(refresh=True) == ["grok-4.6", "grok-4.7"]


def test_newest_chat_model_picks_the_frontier() -> None:
    """Plain grok-N.M ids only; release time first, then version."""
    from custom_components.supergrok.client import newest_chat_model
    ids = ["grok-4.6", "grok-4.7", "grok-4-fast", "grok-4.20-0309-reasoning", "grok-build-0.1"]
    assert newest_chat_model(ids) == "grok-4.7"
    assert newest_chat_model(["grok-4.20", "grok-4.7"], {"grok-4.20": 1, "grok-4.7": 2}) == "grok-4.7"
    assert newest_chat_model([]) is None


async def test_chat_resolves_latest() -> None:
    """A "latest" agent sends the newest model id to the API."""
    session = FakeSession(
        [
            FakeResp(200, {"data": [{"id": "grok-4.6"}, {"id": "grok-4.7"}]}),
            FakeResp(200, {"choices": [{"message": {"content": "hi"}, "finish_reason": "stop"}]}),
        ]
    )
    client = _client()
    with patch(
        "custom_components.supergrok.client.async_get_clientsession",
        return_value=session,
    ):
        await client.chat(model="latest", messages=[{"role": "user", "content": "hi"}])
    assert session.calls[-1][2]["json"]["model"] == "grok-4.7"


class MemoryStore:
    """Stand-in for homeassistant.helpers.storage.Store."""

    def __init__(self, data=None) -> None:
        self.data = data

    async def async_load(self):
        return self.data

    async def async_save(self, data) -> None:
        self.data = data


async def test_model_list_persists_and_is_the_fallback() -> None:
    """The last good list survives restarts and covers an unreachable /models."""
    store = MemoryStore()
    session = FakeSession(
        [FakeResp(200, {"data": [{"id": "grok-9", "created": 9}, {"id": "grok-8", "created": 8}]})]
    )
    client = GrokClient(MagicMock(), TOKENS, models_store=store)
    with patch(
        "custom_components.supergrok.client.async_get_clientsession",
        return_value=session,
    ):
        await client.list_models()
    assert store.data["ids"] == ["grok-9", "grok-8"]

    restarted = GrokClient(MagicMock(), TOKENS, models_store=store)
    await restarted.async_load_models()
    down = FakeSession([FakeResp(500, {"error": "down"})] * 8)
    with patch(
        "custom_components.supergrok.client.async_get_clientsession",
        return_value=down,
    ), patch("custom_components.supergrok.client.asyncio.sleep", new=AsyncMock()):
        assert await restarted.resolve_model("latest") == "grok-9"


async def test_latest_without_any_list_fails_clearly() -> None:
    """No live or stored list means a clear error, not a guessed model."""
    client = GrokClient(MagicMock(), TOKENS, models_store=MemoryStore())
    await client.async_load_models()
    down = FakeSession([FakeResp(500, {"error": "down"})] * 8)
    with patch(
        "custom_components.supergrok.client.async_get_clientsession",
        return_value=down,
    ), patch("custom_components.supergrok.client.asyncio.sleep", new=AsyncMock()):
        with pytest.raises(HomeAssistantError, match="model list"):
            await client.resolve_model("latest")


def test_newest_image_model_prefers_the_main_line() -> None:
    """Imagine Latest skips tagged variants such as -quality."""
    from custom_components.supergrok.client import newest_image_model

    ids = ["grok-imagine-image", "grok-imagine-image-2.0", "grok-imagine-image-quality", "grok-4.6"]
    created = {"grok-imagine-image": 1, "grok-imagine-image-2.0": 2, "grok-imagine-image-quality": 3}
    assert newest_image_model(ids, created) == "grok-imagine-image-2.0"
    assert newest_image_model(["grok-4.6"]) is None
