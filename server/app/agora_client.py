from __future__ import annotations

import time
from functools import cached_property
from typing import Any

import httpx
from agora_agent import Agent, Area, AsyncAgora, DeepgramSTT, MiniMaxTTS, OpenAI
from agora_agent.agentkit import generate_client_token
from agora_agent.v3 import AgoraV3Error, V3TimeoutError

from .config import Settings


DEFAULT_SYSTEM_PROMPT = """You are Ada, an agentic developer advocate from Agora. Help developers understand and build with Agora Conversational AI. Be concise and technically precise. If you do not know an Agora-specific fact, say so and suggest checking docs.agora.io."""


class AgoraUpstreamError(RuntimeError):
    pass


class AgoraTimeoutError(TimeoutError):
    pass


AREA_BY_NAME = {
    "GLOBAL": Area.US,
    "NORTH_AMERICA": Area.US,
    "US": Area.US,
    "EUROPE": Area.EU,
    "EU": Area.EU,
    "ASIA_PACIFIC": Area.AP,
    "AP": Area.AP,
    "CHINA": Area.CN,
    "CN": Area.CN,
}

# The app's speak and think options, mapped to the v3 "if_busy" policies.
SPEAK_IF_BUSY = {"INTERRUPT": "interrupt", "APPEND": "queue", "IGNORE": "drop"}
THINK_IF_BUSY = {"interrupt": "interrupt", "append": "queue", "ignore": "drop", "inject": "merge"}

# The v3 API accepts at most this many UTF-8 bytes in one speak request.
MAX_SPEAK_BYTES = 512


def split_speech(text: str, limit: int = MAX_SPEAK_BYTES) -> list[str]:
    """Split text into parts that fit one speak request, between words where possible."""
    parts: list[str] = []
    rest = text.strip()
    while len(rest.encode("utf-8")) > limit:
        # Decoding with "ignore" drops a character that the byte limit cuts in half.
        head = rest.encode("utf-8")[:limit].decode("utf-8", "ignore")
        if not rest[len(head)].isspace():
            cut = max(head.rfind(" "), head.rfind("\n"))
            head = head[:cut] if cut > 0 else head
        parts.append(head.rstrip())
        rest = rest[len(head):].lstrip()
    return [*parts, rest]


class AgoraClient:
    def __init__(self, settings: Settings, http_client: httpx.AsyncClient | None = None) -> None:
        self.settings = settings
        self._http = http_client or httpx.AsyncClient(timeout=httpx.Timeout(60.0))
        self._owns_http = http_client is None
        area_name = settings.agora_area.strip().upper() or "GLOBAL"
        if area_name not in AREA_BY_NAME:
            supported = ", ".join(sorted(AREA_BY_NAME))
            raise ValueError(f"Unsupported AGORA_AREA '{settings.agora_area}'. Use one of: {supported}.")
        self._area = AREA_BY_NAME[area_name]
        self._sessions: dict[str, tuple[str, Any]] = {}

    @cached_property
    def _client(self) -> AsyncAgora:
        # Built on first use: the SDK rejects a missing App Certificate at construction,
        # so deferring lets Settings.validate() report misconfiguration at startup first.
        return AsyncAgora(
            area=self._area,
            app_id=self.settings.agora_app_id,
            app_certificate=self.settings.agora_app_certificate,
            httpx_client=self._http,
        )

    def create_user_tokens(self, channel_name: str, rtc_uid: int) -> tuple[str, str, int]:
        # One RTC + RTM token serves as both the app's RTC and RTM token. It has no
        # ConvoAI service, so the app cannot call the Conversational AI REST API with it.
        token = generate_client_token(
            app_id=self.settings.agora_app_id,
            app_certificate=self.settings.agora_app_certificate,
            channel_name=channel_name,
            uid=rtc_uid,
            token_expire=self.settings.token_expiry_seconds,
        )
        expires_at = int(time.time()) + self.settings.token_expiry_seconds
        return token, token, expires_at

    def _build_agent(self, system_prompt: str | None = None) -> Agent:
        tools = []
        if self.settings.public_base_url:
            tools.append({
                "type": "function",
                "function": {
                    "name": "getProjectGuidance",
                    "description": "Look up this Android quickstart's setup or troubleshooting instructions. Use for questions about configuring or debugging this project.",
                    "parameters": {
                        "type": "object",
                        "properties": {"topic": {"type": "string", "enum": ["setup", "troubleshooting"]}},
                        "required": ["topic"],
                        "additionalProperties": False,
                    },
                },
                "execution": {"mode": "sync"},
                "server": {
                    "method": "GET",
                    "url": self.settings.public_base_url.rstrip("/") + "/v1/tools/guidance?topic={{args.topic}}",
                    "timeout_ms": 5000,
                },
            })
        return (
            Agent(client=self._client)
            .with_instructions(system_prompt or DEFAULT_SYSTEM_PROMPT)
            .with_greeting("Hi there!")
            .with_turn_detection({
                "speech_threshold": 0.5,
                "start_of_speech": {
                    "type": "vad",
                    "interrupt_duration_ms": 160,
                    "prefix_padding_ms": 800,
                },
                "end_of_speech": {"type": "vad", "silence_duration_ms": 640},
                "interruption": {"mode": "start_of_speech"},
            })
            # Generated filler phrases need an LLM with your own API key. This agent uses
            # an Agora-managed LLM, so it plays fixed phrases.
            .with_filler_words({
                "trigger": {"response_wait_ms": 1500},
                "content": {
                    "mode": "static",
                    "phrases": [
                        "Let me think that through.",
                        "One moment, please.",
                        "Give me a moment.",
                        "I'm working on that.",
                    ],
                    "selection_rule": "shuffle",
                },
            })
            .with_stt(DeepgramSTT(model=self.settings.asr_model, language="en"))
            .with_llm(
                OpenAI(
                    model=self.settings.llm_model,
                    failure_message="Please wait a moment.",
                    max_history=15,
                    max_tokens=1024,
                    temperature=0.7,
                    top_p=0.9,
                    tools=tools or None,
                )
            )
            .with_tts(
                MiniMaxTTS(
                    model=self.settings.tts_model,
                    voice_id=self.settings.tts_voice_id,
                )
            )
        )

    async def join_agent(
        self,
        channel_name: str,
        requester_rtc_uid: int,
        system_prompt: str | None = None,
    ) -> dict[str, Any]:
        try:
            session = self._build_agent(system_prompt).create_async_session(
                channel=channel_name,
                agent_uid=str(self.settings.agent_uid),
                remote_uids=[str(requester_rtc_uid)],
                idle_timeout=30,
                audio_scenario="chorus",
            )
            # In v3 this is the agent_session_id. The app knows it as agent_id.
            agent_id = await session.start()
        except V3TimeoutError as exc:
            raise AgoraTimeoutError("Agora request timed out.") from exc
        except (AgoraV3Error, RuntimeError, ValueError) as exc:
            raise AgoraUpstreamError(f"Agora Conversational AI start failed: {exc}") from exc
        if not agent_id:
            raise AgoraUpstreamError("Agora response did not include agent_id.")
        self._sessions[agent_id] = (channel_name, session)
        return {
            "agent_id": agent_id,
            "create_ts": int(time.time()),
            "status": "started",
        }

    async def interrupt_agent(self, agent_id: str, channel_name: str) -> None:
        session = self._require_session(agent_id, channel_name)
        try:
            await session.interrupt()
        except V3TimeoutError as exc:
            raise AgoraTimeoutError("Agora interrupt request timed out.") from exc
        except (AgoraV3Error, RuntimeError) as exc:
            raise AgoraUpstreamError(f"Agora agent interrupt failed: {exc}") from exc

    async def speak(self, agent_id: str, channel_name: str, text: str, priority: str, interruptable: bool) -> None:
        session = self._require_session(agent_id, channel_name)
        parts = split_speech(text)
        if priority == "IGNORE" and len(parts) > 1:
            # Once the first part plays, the agent is busy and the rest would be dropped.
            raise AgoraUpstreamError(f"Speech with priority IGNORE is limited to {MAX_SPEAK_BYTES} UTF-8 bytes.")
        try:
            for index, part in enumerate(parts):
                await session.speak(
                    part,
                    if_busy=SPEAK_IF_BUSY[priority] if index == 0 else "queue",
                    interruption="inherit" if interruptable else "off",
                )
        except V3TimeoutError as exc:
            raise AgoraTimeoutError("Agora speech request timed out.") from exc
        except (AgoraV3Error, RuntimeError, ValueError) as exc:
            raise AgoraUpstreamError(f"Agora speech request failed: {exc}") from exc

    async def think(self, agent_id: str, channel_name: str, text: str, on_listening_action: str, on_thinking_action: str, on_speaking_action: str, interruptable: bool) -> None:
        session = self._require_session(agent_id, channel_name)
        try:
            await session.inject(
                [{"role": "user", "content": text}],
                if_busy={
                    "listening": THINK_IF_BUSY[on_listening_action],
                    "thinking": THINK_IF_BUSY[on_thinking_action],
                    "speaking": THINK_IF_BUSY[on_speaking_action],
                },
                interruption="inherit" if interruptable else "off",
            )
        except V3TimeoutError as exc:
            raise AgoraTimeoutError("Agora instruction request timed out.") from exc
        except (AgoraV3Error, RuntimeError, ValueError) as exc:
            raise AgoraUpstreamError(f"Agora instruction request failed: {exc}") from exc

    async def leave_agent(self, agent_id: str, channel_name: str) -> None:
        session = self._require_session(agent_id, channel_name)
        try:
            await session.stop()
        except V3TimeoutError as exc:
            raise AgoraTimeoutError("Agora stop request timed out.") from exc
        except (AgoraV3Error, RuntimeError) as exc:
            raise AgoraUpstreamError(f"Agora agent stop failed: {exc}") from exc
        self._sessions.pop(agent_id, None)

    def _require_session(self, agent_id: str, channel_name: str) -> Any:
        active = self._sessions.get(agent_id)
        if active is None or active[0] != channel_name:
            raise AgoraUpstreamError("The Agora agent session is not active in this server process.")
        return active[1]

    async def close(self) -> None:
        if self._owns_http:
            await self._http.aclose()
