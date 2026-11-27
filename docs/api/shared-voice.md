# Shared service voice

In **Settings → Voice**, turn on **Shared service voice**. For the Hub connection, enter the Hub base URL reachable through the existing relay and the family token. For a direct connection, enter the voice service base URL and its token. The general **Read aloud** switch still controls whether Faustus speaks. Turning the shared service off restores the selected browser, local or endpoint provider. The service chooses the voice and engine for its Spanish and English speech.

| Settings key | Environment override | Default |
| --- | --- | --- |
| tts_shared_enabled | | false |
| tts_shared_transport | FAUSTUS_SHARED_VOICE_TRANSPORT | hub |
| tts_shared_url | FAUSTUS_SHARED_VOICE_URL | Empty |
| tts_shared_token | FAUSTUS_SHARED_VOICE_TOKEN | Empty |
| First PCM deadline | FAUSTUS_SHARED_VOICE_FIRST_PCM_S | 8 seconds |
| Deadline between stream events | FAUSTUS_SHARED_VOICE_IDLE_S | 12 seconds |

The environment overrides the saved transport, URL and token when set, including an empty value. The transport is hub or direct. Both base URLs accept HTTP or HTTPS and can include a reverse-proxy prefix. The token stays on the server and uses the existing write-only credential field in Settings. Discovery never contacts the voice service. With a chat identifier, read-aloud and spoken replies use the chat project's privacy profile for the outbound call. A blocked call leaves the reply in text.

## Faustus HTTP API

- GET /api/tts/capabilities reports provider shared, execution endpoint and streaming true when the switch takes effect. dependency_installed reports whether URL and token are configured.
- POST /api/tts/stream accepts text (1–20,000 characters), optional language (Spanish or English) and optional session_id. It returns application/x-ndjson. A start event gives sample_rate and buffer_frames. An audio event gives offset_frames, frames and data_base64, signed little-endian mono PCM16. The terminal event is {"type":"end","state":"succeeded"} or {"type":"end","state":"unavailable","reason":"…"}. Offsets are contiguous and the first playable buffer can arrive while synthesis continues.
- POST /api/tts/synthesize also supports the selected shared provider for existing callers that need a complete WAV. The current request and response forms stay available. Audio from the shared provider uses its service-side cache.

Studio plays the stream on a person's read-aloud request. A connection failure, deadline, provider error or empty stream leaves the reply readable and displays a short status alongside the read-aloud control. Logs record the reason code. Cancellation stops local playback and requests cancellation of the accepted service job.

## Service wire protocol

Faustus submits a job by POST /api/voice/speak with a Bearer token and the cyrano.voice/v0 fields version, text, wait=false and lang when specified. The resident prepares the original text and splits the utterance. Faustus follows the same-origin GET /api/voice/jobs/{job_id}/stream and uses DELETE /api/voice/jobs/{job_id} to cancel unfinished work. The job receipt's filesystem path is unused.

With the Hub transport, each request goes through /api/apps/boltagon/stream followed by the resident path. The POST, GET and optional DELETE share an X-Hoard-Trace value and use the family Bearer token. An unknown-app 404 when creating a job retries under the cyrano app ID and uses that app for the whole job. A missing gateway route, a different 404 or a timeout leaves the reply in text. Direct mode calls the same resident paths at the configured base URL.

If the stream start includes voice_reference, Faustus pins it for that chat in the current server process and declines a different reference before playback. The resident v0 deployment may omit this field. In that case the fixed voice depends on the reference configured on the resident throughout the conversation. The service URL and token come from the deployment operator.
