from __future__ import annotations

import secrets
import time
from typing import Any

import httpx
from agora_agent import Agent, Area, AsyncAgora, DeepgramSTT, MiniMaxTTS, OpenAI
from agora_agent.agentkit import generate_client_token
from agora_agent.agentkit.vendors import AliyunLLM, FengmingSTT, MiniMaxCNTTS
from agora_agent.core.api_error import ApiError

from .config import Settings


DEFAULT_SYSTEM_PROMPT = """You are Ada, an agentic developer advocate from Agora. Help developers understand and build with Agora Conversational AI. Be concise and technically precise. If you do not know an Agora-specific fact, say so and suggest checking docs.agora.io."""


class AgoraUpstreamError(RuntimeError):
    pass


class AgoraTimeoutError(TimeoutError):
    pass


AREA_BY_NAME = {
    "NORTH_AMERICA": Area.US,
    "US": Area.US,
    "EUROPE": Area.EU,
    "EU": Area.EU,
    "ASIA_PACIFIC": Area.AP,
    "AP": Area.AP,
    "CHINA": Area.CN,
    "CN": Area.CN,
}

# Managed provider defaults.
DEFAULT_LLM_MODEL = "gpt-4o-mini"
DEFAULT_TTS_MODEL = "speech_2_6_turbo"
DEFAULT_TTS_VOICE_ID = "English_captivating_female1"

# Provider defaults for Console regions that need your own LLM and TTS keys.
REGIONAL_LLM_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions"
REGIONAL_LLM_MODEL = "qwen-plus"
REGIONAL_TTS_MODEL = "speech-01-turbo"
REGIONAL_TTS_VOICE_ID = "female-shaonv"
REGIONAL_TTS_SAMPLE_RATE = 16000


class AgoraClient:
    def __init__(self, settings: Settings, http_client: httpx.AsyncClient | None = None) -> None:
        self.settings = settings
        self._http = http_client or httpx.AsyncClient(timeout=httpx.Timeout(60.0))
        self._owns_http = http_client is None
        area_name = settings.agora_area.strip().upper()
        if area_name not in AREA_BY_NAME:
            supported = ", ".join(sorted(AREA_BY_NAME))
            raise ValueError(f"Unsupported AGORA_AREA '{settings.agora_area}'. Use one of: {supported}.")
        self._area = AREA_BY_NAME[area_name]
        if self._uses_regional_providers:
            missing = [
                name
                for name, value in (
                    ("LLM_API_KEY", settings.llm_api_key),
                    ("TTS_API_KEY", settings.tts_api_key),
                )
                if not value
            ]
            if missing:
                raise ValueError(
                    f"This AGORA_AREA uses your own provider keys; set {' and '.join(missing)} in server/.env.local."
                )
        self._client = AsyncAgora(
            area=self._area,
            app_id=settings.agora_app_id,
            app_certificate=settings.agora_app_certificate,
            httpx_client=self._http,
        )
        self._sessions: dict[str, tuple[str, Any]] = {}

    @property
    def _uses_regional_providers(self) -> bool:
        return self._area == Area.CN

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
        agent = (
            Agent(
                client=self._client,
                turn_detection={
                    "config": {
                        "speech_threshold": 0.5,
                        "start_of_speech": {
                            "mode": "vad",
                            "vad_config": {
                                "interrupt_duration_ms": 160,
                                "prefix_padding_ms": 800,
                            },
                        },
                        "end_of_speech": {
                            "mode": "vad",
                            "vad_config": {"silence_duration_ms": 640},
                        },
                    },
                },
                interruption={"enable": True, "mode": "start_of_speech"},
                filler_words={
                    "enable": True,
                    "trigger": {
                        "mode": "fixed_time",
                        "fixed_time_config": {"response_wait_ms": 1500},
                    },
                    "content": {
                        "mode": "generated",
                        "static_config": {
                            "phrases": [
                                "Let me think that through.",
                                "One moment, please.",
                                "Give me a moment.",
                                "I'm working on that.",
                            ],
                            "selection_rule": "shuffle",
                        },
                        "generated_config": {
                            "prompt": "Briefly acknowledge that you are processing the request. Do not answer it or claim to have performed any action.",
                            "fallback_strategy": "static",
                        },
                    },
                },
                advanced_features={"enable_rtm": True, "enable_tools": bool(tools)},
                parameters={
                    "audio_scenario": "chorus",
                    "data_channel": "rtm",
                    "enable_error_message": True,
                    "enable_metrics": True,
                },
            )
        )
        llm_options = {
            "system_messages": [
                {"role": "system", "content": system_prompt or DEFAULT_SYSTEM_PROMPT}
            ],
            "greeting_message": "Hi there!",
            "failure_message": "Please wait a moment.",
            "max_history": 15,
            "max_tokens": 1024,
            "temperature": 0.7,
            "top_p": 0.95,
            "tools": tools or None,
        }
        if self._uses_regional_providers:
            # Some Console regions use different default providers with your own keys.
            return (
                agent.with_stt(FengmingSTT())
                .with_llm(
                    AliyunLLM(
                        api_key=self.settings.llm_api_key,
                        base_url=self.settings.llm_url or REGIONAL_LLM_URL,
                        model=self.settings.llm_model or REGIONAL_LLM_MODEL,
                        **llm_options,
                    )
                )
                .with_tts(
                    MiniMaxCNTTS(
                        key=self.settings.tts_api_key,
                        model=self.settings.tts_model or REGIONAL_TTS_MODEL,
                        voice_id=self.settings.tts_voice_id or REGIONAL_TTS_VOICE_ID,
                        sample_rate=REGIONAL_TTS_SAMPLE_RATE,
                    )
                )
            )
        return (
            agent.with_stt(DeepgramSTT(model=self.settings.asr_model, language="en"))
            .with_llm(
                OpenAI(
                    model=self.settings.llm_model or DEFAULT_LLM_MODEL,
                    **llm_options,
                )
            )
            .with_tts(
                MiniMaxTTS(
                    model=self.settings.tts_model or DEFAULT_TTS_MODEL,
                    voice_id=self.settings.tts_voice_id or DEFAULT_TTS_VOICE_ID,
                )
            )
        )

    async def join_agent(
        self,
        channel_name: str,
        requester_rtc_uid: int,
        agent_profile: str | None = None,
        system_prompt: str | None = None,
    ) -> dict[str, Any]:
        session = self._build_agent(system_prompt).create_async_session(
            channel=channel_name,
            agent_uid=str(self.settings.agent_uid),
            remote_uids=[str(requester_rtc_uid)],
            name=f"android-server-agent-{int(time.time())}-{secrets.randbelow(9000) + 1000}",
            idle_timeout=30,
            preset=agent_profile,
            expires_in=self.settings.token_expiry_seconds,
            debug=False,
        )
        try:
            agent_id = await session.start()
        except httpx.TimeoutException as exc:
            raise AgoraTimeoutError("Agora request timed out.") from exc
        except (ApiError, httpx.HTTPError, RuntimeError, ValueError) as exc:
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
        except httpx.TimeoutException as exc:
            raise AgoraTimeoutError("Agora interrupt request timed out.") from exc
        except (ApiError, httpx.HTTPError, RuntimeError) as exc:
            raise AgoraUpstreamError(f"Agora agent interrupt failed: {exc}") from exc

    async def speak(self, agent_id: str, channel_name: str, text: str, priority: str, interruptable: bool) -> None:
        session = self._require_session(agent_id, channel_name)
        try:
            await session.say(text, priority=priority, interruptable=interruptable)
        except httpx.TimeoutException as exc:
            raise AgoraTimeoutError("Agora speech request timed out.") from exc
        except (ApiError, httpx.HTTPError, RuntimeError, ValueError) as exc:
            raise AgoraUpstreamError(f"Agora speech request failed: {exc}") from exc

    async def think(self, agent_id: str, channel_name: str, text: str, on_listening_action: str, on_thinking_action: str, on_speaking_action: str, interruptable: bool) -> None:
        session = self._require_session(agent_id, channel_name)
        try:
            await session.think(
                text,
                on_listening_action=on_listening_action,
                on_thinking_action=on_thinking_action,
                on_speaking_action=on_speaking_action,
                interruptable=interruptable,
            )
        except httpx.TimeoutException as exc:
            raise AgoraTimeoutError("Agora instruction request timed out.") from exc
        except (ApiError, httpx.HTTPError, RuntimeError, ValueError) as exc:
            raise AgoraUpstreamError(f"Agora instruction request failed: {exc}") from exc

    async def leave_agent(self, agent_id: str, channel_name: str) -> None:
        session = self._require_session(agent_id, channel_name)
        try:
            await session.stop()
        except httpx.TimeoutException as exc:
            raise AgoraTimeoutError("Agora stop request timed out.") from exc
        except (ApiError, httpx.HTTPError, RuntimeError) as exc:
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
