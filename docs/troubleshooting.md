# Troubleshooting

## First Check

If the agent does not join or transcripts do not appear, run:

```bash
agora project doctor --deep
```

This checks credentials, project binding, feature enablement, network reachability, and quickstart env consistency.

## App Says Configuration Is Missing

Check `local.properties` for `QUICKSTART_SERVER_URL`, pointing to the running
backend's public HTTPS URL. Rebuild after changing it. Keep `AGORA_APP_ID` and
`AGORA_APP_CERTIFICATE` in `server/.env.local`, never in Android configuration.

## Agent Start Fails

Check:

- Conversational AI is enabled on the Agora project
- `AGORA_APP_ID` and `AGORA_APP_CERTIFICATE` belong to the same project
- the project supports RTC and RTM
- the App Certificate value is complete and correct
- `TTS_MODEL` in `server/.env.local` is spelled `speech-2.6-turbo`. The v3 API rejects `speech_2_6_turbo`.
- `AGORA_AREA` isn't `CHINA` or `CN`. The v3 API doesn't cover mainland China yet.

## Text Or Interrupt Request Fails Right After Joining

An error that contains `TaskNotRunning` means the agent is still starting, or has already ended. Wait until you hear the greeting, then try again.

## RTM Login Or Transcript Flow Fails

Check:

- the token was generated for the same RTM user ID the app logs in with
- the channel name is the same for REST, RTC, and RTM
- the project has RTM available

## Agent Joins But Does Not Respond To Speech

Check:

- the generated requester RTC UID is passed in `subscribe_uids`
- `AGORA_AGENT_UID` does not collide with the local user UID
- the app joined RTC before you started speaking

## Metrics Do Not Appear

Check:

- the v3 API has no setting that turns metrics on, so sessions may not send them
- RTM subscription succeeds for the same channel name
- your UI is wired to display metrics if you add a metrics panel

## Microphone Does Not Start

Check:

- Android microphone permission is granted
- the device is not blocking mic access at the system level
- the app joined the RTC channel successfully
