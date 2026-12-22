# Agent Coding Guidance

If you are using an AI coding agent, ask it to use Agora skills before changing Agora integration code.

The Agora CLI includes a built-in workflow catalog:

```bash
agora skills list
agora skills search voice
agora skills show <skill-id>
```

For automation, prefer JSON output:

```bash
agora skills list --json
agora introspect --json
```

Use the skill guidance together with this repo's source files so agent-generated changes stay aligned with Agora's current quickstart, env, RTC, RTM, and Conversational AI patterns.

## Branch Rules

- `v2` is a long-term maintained line. It stays on Agents SDK v2.x, still receives fixes, and stays maintained after the GitHub default branch moves back to `main`. Describe it as a line that "still receives fixes", never as ending, retired or temporary. `main` is v3 and has no region setting.
- Keep the `AGORA_AREA` contract in `server/` stable on `v2`: `US` by default, and Console regions with different default providers need `LLM_API_KEY` and `TTS_API_KEY`. User-facing docs say "your project's Console region" and never name a region or country (area values in code and tests are fine).
