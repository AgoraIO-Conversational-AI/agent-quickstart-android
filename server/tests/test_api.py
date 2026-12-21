import json

import httpx
import pytest
from fastapi.testclient import TestClient

from app.agora_client import AgoraClient, AgoraTimeoutError, AgoraUpstreamError, split_speech
from app.config import Settings
from app.main import create_app


class FakeAgoraClient:
    def __init__(self) -> None:
        self.join_calls = 0
        self.text_calls = []

    def create_user_tokens(self, channel_name: str, rtc_uid: int):
        return f"rtc-{channel_name}-{rtc_uid}", f"rtm-{rtc_uid}", 2_000_000_000

    async def join_agent(self, **kwargs):
        self.join_calls += 1
        return {"agent_id": "agent-1", "create_ts": 1_700_000_000, "status": "started"}

    async def interrupt_agent(self, agent_id: str, channel_name: str):
        return None

    async def leave_agent(self, agent_id: str, channel_name: str):
        return None

    async def speak(self, **kwargs):
        self.text_calls.append(("speak", kwargs))

    async def think(self, **kwargs):
        self.text_calls.append(("think", kwargs))

    async def close(self):
        return None


SESSIONS_URL = f"https://agents.api.agora.io/v1/projects/{'0' * 32}/sessions"


def started_session() -> httpx.Response:
    return httpx.Response(201, json={"agent_session_id": "agent-1", "status": "starting", "create_ts": 1_700_000_000})


def action_receipt() -> httpx.Response:
    return httpx.Response(200, json={"agent_session_id": "agent-1", "channel": "room-a", "start_ts": 1_700_000_000})


def respond(request: httpx.Request) -> httpx.Response:
    return started_session() if request.url.path.endswith("/ephemeral") else action_receipt()


def settings() -> Settings:
    return Settings(
        agora_app_id="0" * 32,
        agora_app_certificate="1" * 32,
    )


@pytest.mark.parametrize("field", ["agora_app_id", "agora_app_certificate"])
def test_startup_rejects_placeholder_credentials_before_serving_requests(field):
    values = {"agora_app_id": "0" * 32, "agora_app_certificate": "1" * 32}
    values[field] = "your_placeholder"
    with pytest.raises(RuntimeError, match=f"{field.upper()} must each be exactly 32 characters"):
        with TestClient(create_app(Settings(**values), FakeAgoraClient())):
            pass


class FailingStopSession:
    async def stop(self):
        raise RuntimeError("temporary stop failure")


@pytest.mark.asyncio
async def test_sdk_agent_configuration_creates_an_async_session():
    sdk_settings = Settings(
        agora_app_id="0" * 32,
        agora_app_certificate="1" * 32,
    )
    async with httpx.AsyncClient() as http_client:
        agora = AgoraClient(sdk_settings, http_client=http_client)
        session = agora._build_agent().create_async_session(
            channel="room-a",
            agent_uid="123456",
            remote_uids=["42"],
        )
        assert session.status == "idle"


@pytest.mark.asyncio
async def test_join_starts_an_ephemeral_v3_session_with_the_full_agent_configuration():
    requests = []

    def handle(request):
        requests.append(request)
        return respond(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http_client:
        agora = AgoraClient(settings(), http_client=http_client)
        result = await agora.join_agent(channel_name="room-a", requester_rtc_uid=42, system_prompt="Be brief.")

    assert result["agent_id"] == "agent-1"
    assert result["status"] == "started"
    assert str(requests[0].url) == f"{SESSIONS_URL}/ephemeral"
    payload = json.loads(requests[0].content)
    assert not {"preset", "name", "properties"} & set(payload)
    transport = payload["transport"]
    assert transport.pop("token").startswith("007")
    assert transport == {
        "type": "rtc", "channel": "room-a", "uid": "123456",
        "subscribe_uids": ["42"], "audio_scenario": "chorus",
    }
    assert payload["lifecycle"] == {"idle_timeout_ms": 30_000}

    agent = payload["agent"]
    assert agent["instructions"] == "Be brief."
    assert agent["greeting"] == {"mode": "text", "text": "Hi there!"}
    filler = agent["filler_words"]
    assert filler["enabled"] is True
    assert filler["trigger"] == {"mode": "fixed_time", "response_wait_ms": 1500}
    # Generated phrases are not available with a managed LLM.
    assert filler["content"]["mode"] == "static"
    assert filler["content"]["selection_rule"] == "shuffle"
    assert len(filler["content"]["phrases"]) >= 1

    pipeline = agent["pipeline"]
    # Deprecated detection controls must stay out of the top-level object.
    assert pipeline["turn_detection"] == {
        "speech_threshold": 0.5,
        "start_of_speech": {"type": "vad", "interrupt_duration_ms": 160, "prefix_padding_ms": 800},
        "end_of_speech": {"type": "vad", "silence_duration_ms": 640},
        "interruption": {"mode": "start_of_speech"},
    }
    assert pipeline["asr"]["vendor"] == "deepgram"
    assert pipeline["asr"]["model"] == "nova-3"
    assert pipeline["asr"]["language"] == "en"
    llm = pipeline["llm"]
    assert llm["model"] == "gpt-4o-mini"
    assert llm["max_history"] == 15
    assert llm["failure_message"] == "Please wait a moment."
    assert llm["params"] == {"max_tokens": 1024, "temperature": 0.7, "top_p": 0.9}
    assert "tools" not in llm
    assert pipeline["tts"]["vendor"] == "minimax"
    assert pipeline["tts"]["params"]["model"] == "speech-2.6-turbo"
    assert all(pipeline[stage]["credential"] == {"mode": "managed"} for stage in ("asr", "llm", "tts"))


@pytest.mark.asyncio
async def test_sdk_custom_tool_and_session_actions_reach_agora():
    requests = []

    def handle(request):
        requests.append(request)
        return respond(request)

    sdk_settings = Settings(
        agora_app_id="0" * 32, agora_app_certificate="1" * 32,
        public_base_url="https://example.com",
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http_client:
        agora = AgoraClient(sdk_settings, http_client=http_client)
        await agora.join_agent(channel_name="room-a", requester_rtc_uid=42)
        await agora.speak("agent-1", "room-a", "Hello", "APPEND", True)
        await agora.think("agent-1", "room-a", "Explain setup", "append", "append", "append", True)
        await agora.think("agent-1", "room-a", "Explain setup", "inject", "ignore", "interrupt", False)
        await agora.interrupt_agent("agent-1", "room-a")

    tool = json.loads(requests[0].content)["agent"]["pipeline"]["llm"]["tools"][0]
    assert tool["type"] == "function"
    assert tool["name"] == "getProjectGuidance"
    assert tool["execution"] == {"mode": "sync"}
    assert tool["server"]["url"] == "https://example.com/v1/tools/guidance?topic={{args.topic}}"
    session_url = f"{SESSIONS_URL}/agent-1"
    assert str(requests[1].url) == f"{session_url}:speak"
    assert json.loads(requests[1].content) == {"text": "Hello", "if_busy": "queue", "interruption": "inherit"}
    assert str(requests[2].url) == f"{session_url}:inject"
    assert json.loads(requests[2].content) == {
        "messages": [{"role": "user", "content": "Explain setup"}],
        "if_busy": {"listening": "queue", "thinking": "queue", "speaking": "queue"},
        "interruption": "inherit",
    }
    second = json.loads(requests[3].content)
    assert second["if_busy"] == {"listening": "merge", "thinking": "drop", "speaking": "interrupt"}
    assert second["interruption"] == "off"
    assert str(requests[4].url) == f"{session_url}:interrupt"


@pytest.mark.asyncio
async def test_long_speech_is_sent_in_order_within_the_api_limit():
    bodies = []

    def handle(request):
        if request.url.path.endswith(":speak"):
            bodies.append(json.loads(request.content))
        return respond(request)

    text = " ".join(f"word{index}" for index in range(250))[:2000].strip()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http_client:
        agora = AgoraClient(settings(), http_client=http_client)
        await agora.join_agent(channel_name="room-a", requester_rtc_uid=42)
        await agora.speak("agent-1", "room-a", text, "INTERRUPT", True)
        sent = len(bodies)
        with pytest.raises(AgoraUpstreamError, match="512 UTF-8 bytes"):
            await agora.speak("agent-1", "room-a", text, "IGNORE", True)

    assert sent == len(bodies) > 1
    assert all(len(body["text"].encode()) <= 512 for body in bodies)
    assert " ".join(body["text"] for body in bodies) == text
    assert [body["if_busy"] for body in bodies] == ["interrupt"] + ["queue"] * (sent - 1)


def test_split_speech_never_breaks_a_character():
    text = "\u4f60\u597d" * 1000
    parts = split_speech(text)
    assert "".join(parts) == text
    assert all(0 < len(part.encode()) <= 512 for part in parts)
    assert split_speech(" Hello ") == ["Hello"]


@pytest.mark.asyncio
async def test_leave_uses_the_v3_stop_action_and_reports_failures():
    responses = [
        httpx.Response(504, json={"reason": "TaskOperationTimeout", "detail": "try again"}),
        httpx.Response(200, json={"agent_session_id": "agent-1", "status": "stopping"}),
    ]
    stops = []

    def handle(request):
        if request.url.path.endswith("/ephemeral"):
            return started_session()
        stops.append(str(request.url))
        return responses.pop(0)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http_client:
        agora = AgoraClient(settings(), http_client=http_client)
        await agora.join_agent(channel_name="room-a", requester_rtc_uid=42)
        with pytest.raises(AgoraUpstreamError, match="TaskOperationTimeout"):
            await agora.leave_agent("agent-1", "room-a")
        await agora.leave_agent("agent-1", "room-a")

    assert stops == [f"{SESSIONS_URL}/agent-1:stop"] * 2
    assert not agora._sessions


@pytest.mark.asyncio
@pytest.mark.parametrize("error, expected", [
    (httpx.ReadTimeout("slow"), AgoraTimeoutError),
    (httpx.ConnectError("refused"), AgoraUpstreamError),
])
async def test_network_failures_become_server_errors(error, expected):
    def handle(request):
        raise error

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http_client:
        with pytest.raises(expected):
            await AgoraClient(settings(), http_client=http_client).join_agent("room-a", 42)


@pytest.mark.asyncio
async def test_area_defaults_to_global_and_mainland_china_fails_before_any_request():
    requests = []

    def handle(request):
        requests.append(request)
        return respond(request)

    credentials = {"agora_app_id": "0" * 32, "agora_app_certificate": "1" * 32}
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http_client:
        for area in ("", "GLOBAL", "EU"):
            await AgoraClient(Settings(**credentials, agora_area=area), http_client).join_agent("room-a", 42)
        assert {str(request.url) for request in requests} == {f"{SESSIONS_URL}/ephemeral"}
        requests.clear()
        with pytest.raises(AgoraUpstreamError, match="mainland China"):
            await AgoraClient(Settings(**credentials, agora_area="CN"), http_client).join_agent("room-a", 42)
    assert not requests


def test_join_rejects_agent_profile_because_v3_has_no_presets():
    fake = FakeAgoraClient()
    with TestClient(create_app(settings(), fake)) as client:
        channel = client.post("/v1/conversation/bootstrap", json={"requester_rtc_uid": 42}).json()["channel_name"]
        body = {"channel_name": channel, "requester_rtc_uid": 42}
        assert client.post("/v1/conversation/join", json={**body, "agent_profile": "deepgram_nova_3"}).status_code == 400
        assert fake.join_calls == 0
        assert client.post("/v1/conversation/join", json={**body, "agent_profile": None}).status_code == 200


def test_guidance_restricts_topics_and_text_actions_validate_sessions_and_input():
    fake = FakeAgoraClient()
    with TestClient(create_app(settings(), fake)) as client:
        assert "QUICKSTART_SERVER_URL" in client.get("/v1/tools/guidance?topic=setup").json()["content"]
        assert client.get("/v1/tools/guidance?topic=../../server/.env.local").status_code == 422
        channel = client.post("/v1/conversation/bootstrap", json={"requester_rtc_uid": 42}).json()["channel_name"]
        client.post("/v1/conversation/join", json={"channel_name": channel, "requester_rtc_uid": 42})
        body = {"channel_name": channel, "agent_id": "agent-1", "text": "Hello"}
        for action in ("speak", "think"):
            endpoint = f"/v1/conversation/{action}"
            assert client.post(endpoint, json={**body, "agent_id": "wrong"}).status_code == 400
            assert client.post(endpoint, json={**body, "text": "   "}).status_code == 422
            assert client.post(endpoint, json={**body, "text": "x" * 2001}).status_code == 422
            assert client.post(endpoint, json=body).status_code == 200
        assert fake.text_calls[0][1]["priority"] == "APPEND"
        assert fake.text_calls[1][1]["on_speaking_action"] == "append"
        assert client.post("/v1/conversation/think", json={**body, "on_speaking_action": "inject"}).status_code == 422
        client.post("/v1/conversation/leave", json=body)
        assert client.post("/v1/conversation/think", json=body).status_code == 404


@pytest.mark.asyncio
async def test_sdk_client_rejects_an_unknown_area():
    sdk_settings = Settings(
        agora_app_id="0" * 32,
        agora_app_certificate="1" * 32,
        agora_area="somewhere",
    )
    async with httpx.AsyncClient() as http_client:
        with pytest.raises(ValueError, match="Unsupported AGORA_AREA"):
            AgoraClient(sdk_settings, http_client=http_client)


@pytest.mark.asyncio
async def test_failed_stop_keeps_session_available_for_retry():
    agora = object.__new__(AgoraClient)
    agora._sessions = {"agent-1": ("room-a", FailingStopSession())}

    with pytest.raises(AgoraUpstreamError, match="temporary stop failure"):
        await agora.leave_agent("agent-1", "room-a")

    assert "agent-1" in agora._sessions


def test_health_and_bootstrap_are_available_without_client_auth():
    with TestClient(create_app(settings(), FakeAgoraClient())) as client:
        assert client.get("/health").status_code == 200
        assert client.post("/v1/conversation/bootstrap", json={}).status_code == 200


def test_full_conversation_contract_and_idempotent_join():
    fake = FakeAgoraClient()
    with TestClient(create_app(settings(), fake)) as client:
        bootstrap = client.post(
            "/v1/conversation/bootstrap",
            json={"requester_rtc_uid": 42, "requester_rtm_user_id": "42"},
        )
        assert bootstrap.status_code == 200
        session = bootstrap.json()
        assert session["app_id"] == "0" * 32
        assert session["rtc_token"].startswith("rtc-")

        join_body = {"channel_name": session["channel_name"], "requester_rtc_uid": 42}
        first_join = client.post("/v1/conversation/join", json=join_body)
        second_join = client.post("/v1/conversation/join", json=join_body)
        assert first_join.json()["agent_id"] == "agent-1"
        assert second_join.json()["agent_id"] == "agent-1"
        assert fake.join_calls == 1

        refresh = client.post(
            "/v1/conversation/refresh",
            json={
                "channel_name": session["channel_name"],
                "requester_rtc_uid": 42,
                "requester_rtm_user_id": "42",
            },
        )
        assert refresh.status_code == 200
        assert refresh.json()["rtm_token"] == "rtm-42"

        action = {"channel_name": session["channel_name"], "agent_id": "agent-1"}
        assert client.post("/v1/conversation/interrupt", json=action).status_code == 200
        assert client.post("/v1/conversation/leave", json=action).status_code == 200
        assert client.post("/v1/conversation/refresh", json={
            "channel_name": session["channel_name"],
            "requester_rtc_uid": 42,
            "requester_rtm_user_id": "42",
        }).status_code == 404


def _token_services(token: str) -> dict[int, str]:
    """Map AccessToken2 service type -> account (RTC = 1, RTM = 2, ConvoAI = 9)."""
    import base64
    import struct
    import zlib

    assert token.startswith("007")
    data = zlib.decompress(base64.b64decode(token[3:]))
    offset = 0

    def u16() -> int:
        nonlocal offset
        offset += 2
        return struct.unpack_from("<H", data, offset - 2)[0]

    def raw() -> bytes:
        nonlocal offset
        size = u16()
        offset += size
        return data[offset - size:offset]

    raw()  # signature (binary)
    raw()  # app ID
    offset += 12  # issued, expiry, salt
    services = {}
    for _ in range(u16()):
        service_type = u16()
        privileges = u16()
        offset += 6 * privileges  # uint16 key + uint32 expiry each
        if service_type == 1:
            raw()  # channel
        services[service_type] = raw().decode() if service_type in (1, 2) else ""
    return services


def test_user_tokens_are_rtc_and_rtm_only():
    client = AgoraClient(settings())
    rtc_token, rtm_token, _ = client.create_user_tokens("demo-channel", 4321)
    assert rtc_token == rtm_token
    # The app token must not carry the ConvoAI service (9), which authenticates REST calls.
    assert _token_services(rtc_token) == {1: "4321", 2: "4321"}
