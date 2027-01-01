# Browser notifications

Use the protected **Уведомления на этом устройстве** link in `/admin/` over HTTPS. Route `/admin/push/` and its children through the same SSO gate. On iOS, add the page to the Home Screen first. Permission is requested only by the enable button.

Set these in the primary environment read by the console and the native API/message worker:

- `NOTIFY_PUSH_KEY`: path to Herder’s unpadded base64url text encoding of exactly 32 raw P-256 private-key bytes. The file may be a Kubernetes Secret symlink; it must be a regular file after following links and have no permissions for “other” users (group access is allowed). Provision the same key securely; this service never creates a key. Each origin registers its own browser subscription.
- `NOTIFY_PUSH_SUBJECT`: VAPID contact URI (`mailto:` or HTTPS).
- `NOTIFY_PUSH_OWNER`: exact incident recipient for the protected operator console.
- `NOTIFY_PUSH_TOKEN`: dedicated random bearer credential shared only with the local console bridge. The bridge connects to `NOTIFY_PUSH_API` (default `http://127.0.0.1:8091`); the bearer is sent only to that origin, without following redirects.
- `NOTIFY_PUSH_RELAY_TOKEN_SHA256`: optional lowercase SHA-256 hex digest of a separate, randomly generated high-entropy Herder relay bearer. The relay can only `POST` and `DELETE` the exact `/v1/push/subscriptions` route, for the configured owner. It cannot list devices, read config or health, send test pushes, or submit events. Store the plaintext only in Herder’s mode-0600 `AGENT_HERDER_NOTICE_PLACE_TOKEN_FILE`, set `AGENT_HERDER_NOTICE_PLACE_URL` to the trusted HTTPS base, and never reuse the console bearer. Removing the digest disables this relay credential without affecting the console.
- `NOTIFY_PUSH_PUBLIC_ORIGIN`: the trusted browser-facing HTTP(S) origin of this Notice Place console, for example `https://notify.example` (no path, query, fragment or credentials). Configure this for subscriptions relayed from Herder: its worker accepts an absolute HTTP(S) incident URL. An absent or invalid origin keeps the local relative `/admin/` link; the Herder worker then opens its own home page instead of an untrusted URL.
- `NOTIFY_PUSH_IMPORTANT=1` optionally includes important alerts. Critical and emergency alerts bypass quiet hours.

The native runtime image includes pywebpush. For native Python installs and decryption tests install the pinned dependency set from `deploy/container/requirements-web-push.txt` with pip `--require-hashes` (Python 3.12, Linux amd64). With missing or invalid configuration, `/health` reports `web.push.enabled=false` and a path-free `reason`: `no_key`, `bad_key`, `no_owner`, or `no_library`.

The owner bearer protects `GET /v1/push/config`, `GET/POST/DELETE /v1/push/subscriptions` and `POST /v1/push/test`. Register the browser’s `PushSubscription.toJSON()`; remove by endpoint or returned device id. Test with the local endpoint. The device list omits endpoints and keys. A test queues a delivery on a separate closed record.

The worker groups pending alerts per device within one minute of the oldest pending alert. A dispatch already accepted by the service cannot be folded into a later batch. `sent` means HTTP acceptance only. Timeouts remain pending without automatic resend because push services provide no receipt lookup. A 404 or 410 retires the subscription; deleting an absent device succeeds. Herder may repeat registration by endpoint, extra fields are ignored, and an optional `name` is shown in the device list. Notification times use `NOTIFY_PUSH_TZ` (default `Europe/Moscow`) and omit the zone name.
