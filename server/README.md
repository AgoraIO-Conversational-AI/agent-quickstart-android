# Python conversation server

This FastAPI service keeps the Agora App Certificate and Conversational AI REST calls off the Android device. It exposes bootstrap, join, interrupt, leave, refresh, speak, think, project guidance, and health endpoints on `http://127.0.0.1:8000` by default. The tunnel provider terminates public HTTPS.

The server uses the Agora Agents SDK 3.0.0 beta (`3.0.0b1`) and the v3 Conversational AI API. Each conversation starts an ephemeral session from the agent defined in `app/agora_client.py`. The SDK is pinned to a GitHub commit in `requirements.txt`. Replace the pin with `agora-agents==3.0.0b1`, the v3 beta, once it is published to PyPI.

See [text controls and project guidance](../docs/setup.md#text-controls-and-project-guidance)
for behavior and configuration. Invalid credential lengths are rejected at startup.

## Setup

```bash
python3 -m venv server/.venv
source server/.venv/bin/activate
pip install -r server/requirements-dev.txt
cp -n server/.env.example server/.env.local
```

Use the Agora CLI to seed the backend credentials. The App Certificate remains on this server and is used to generate the mobile user's RTC/RTM token and the agent's Agora credentials. The mobile token comes from `generate_client_token` (RTC + RTM only, no Conversational AI service), so it cannot authenticate REST calls:

```bash
agora project env write server/.env.local
```

Run the loopback HTTP server:

```bash
./server/run.sh
```

In another terminal, expose it through a public HTTPS tunnel:

```bash
./server/tunnel.sh --provider ngrok
```

Choose `cloudflare`, `ngrok`, `tailscale`, or `localtunnel` with the `--provider` flag. You can also run any provider directly; see [`docs/local-tunnels.md`](../docs/local-tunnels.md).

Write the tunnel URL into Android configuration with:

```bash
./server/configure-android.sh https://your-public-host
```

Android connects only to the tunnel provider's publicly trusted HTTPS endpoint. The loopback HTTP server is not exposed directly to the device or local network.

See `docs/backend-runbook.md` for the API contract, deployment alternatives, and smoke checks.
