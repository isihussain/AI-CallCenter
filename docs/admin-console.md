# Admin connections and system flow

Administrators can open **API connections** from the sidebar. Each connection has its own key, model, enabled state, and connection-check result:

| Connection | Stored provider ID | Used for |
| --- | --- | --- |
| OpenAI Realtime | `openai` | The existing SIP phone agent, including audio and tool calls |
| OpenAI AI | `openai_ai` | Explicit text previews through the Responses API |

Existing Realtime settings remain under `openai`. Adding an OpenAI AI key does not replace that record. Existing Deepgram settings, if present, remain editable as an auxiliary connection.

## Enter credentials

1. Open the connection card and enter a model ID supported by your provider account.
2. Enter the API key.
3. Enable the connection and save it. Keys are encrypted in SQLite using the application's existing encryption key. Keys are never returned to the browser; status responses include only a configured flag and a fixed mask.
4. Select **Check connection** to check the saved provider configuration. This does not place a call or verify the carrier route.

Leaving the key field blank preserves its saved value. **Remove saved key** explicitly clears it. Saving settings resets the previous check result. A server-level `OPENAI_API_KEY` can still supply the existing Realtime fallback when no enabled saved key is available; the flow uses the effective Realtime configuration and identifies that environment source in the connection card. OpenAI AI does not inherit that fallback.

No provider request occurs just from opening or refreshing a panel. The user enters credentials manually; installation does not create keys.

## Try text

In **Text preview**, enter a prompt and select **Generate AI response**. The server uses the enabled OpenAI AI connection, with `store: false` and a 400-token output limit. Prompts accept up to 1,000 characters. Requests may incur provider charges. Preview and connection-check requests share a limit of six attempts per administrator per minute.

## Read the flow

The dashboard and **System flow** view show the phone path, agent tools, call records, and the separate OpenAI AI text preview. Select a node to see its sources, destinations, and a shortcut to the related panel.

Counters aggregate all customer accounts: active/incoming calls, calls started today in UTC, pending callbacks, and failed calls started in the last 24 hours. Configuration badges describe saved settings or the effective Realtime fallback; they are not live provider availability checks. External carrier/PBX routing is explicitly unverified. Animated dots illustrate direction, not individual packets or proof of an active connection.

The view refreshes every 30 seconds while visible. Pause, manual refresh, zoom, fit, and an accessible list view are available. A failed refresh retains the previous snapshot and marks it stale. Reduced-motion preferences stop the direction animation. Narrow screens initially use the list view.

## API endpoints

All endpoints below require an administrator session. Customer sessions receive `403`; unauthenticated requests receive `401`.

- `GET /api/admin/providers`: safe configuration metadata and blank defaults for the two primary connections.
- `POST /api/admin/providers`: saves `provider`, `model`, `enabled`, optional `api_key`, and optional boolean `clear_key`.
- `POST /api/admin/providers/test`: checks the saved `provider`, storing `check_status` and `checked_at`.
- `POST /api/admin/ai-playground`: accepts `text`; returns generated `text` using `openai_ai`.
- `GET /api/admin/system-flow`: aggregate counters and safe provider configuration, including effective Realtime model/source and the current phone voice route.

Upstream authentication, permission, model, quota, and connection errors map to fixed messages. Raw provider payloads and credentials are not sent back as diagnostics.

Reference: [OpenAI Responses text generation](https://developers.openai.com/api/docs/guides/text), [Realtime conversations](https://developers.openai.com/api/docs/guides/realtime-conversations).
