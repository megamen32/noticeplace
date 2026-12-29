# Browser notifications

Use the protected **Уведомления на этом устройстве** link in `/admin/` over HTTPS. Route `/admin/push/` and its children through the same SSO gate. On iOS, add the page to the Home Screen first. Permission is requested only by the enable button.

Set these in the primary environment read by the console and the native API/message worker:

- `NOTIFY_PUSH_KEY`: path to an existing P-256 VAPID private PEM file, mode 0600, readable by the runtime user. To reuse Herder’s application key, provision the same key securely. Each origin registers its own browser subscription.
- `NOTIFY_PUSH_SUBJECT`: VAPID contact URI (`mailto:` or HTTPS).
- `NOTIFY_PUSH_OWNER`: exact incident recipient for the protected operator console.
- `NOTIFY_PUSH_TOKEN`: dedicated random bearer credential shared only with the local console bridge. The bridge connects to loopback on `NOTIFY_CENTER_PORT` (default 8091).
- `NOTIFY_PUSH_IMPORTANT=1` optionally includes important alerts. Critical and emergency alerts bypass quiet hours.

The native runtime image includes pywebpush. For native Python installs and decryption tests install `pywebpush==2.5.0` in the runtime interpreter. With missing settings or key, `/health` reports `web.push.enabled=false`.

The owner bearer protects `GET /v1/push/config`, `GET/POST/DELETE /v1/push/subscriptions` and `POST /v1/push/test`. Register the browser’s `PushSubscription.toJSON()`; remove by endpoint or returned device id. Test with the local endpoint. The device list omits endpoints and keys. A test queues a delivery on a separate closed record.

The worker groups pending alerts per device within one minute of the oldest pending alert. A dispatch already accepted by the service cannot be folded into a later batch. `sent` means HTTP acceptance only. Timeouts remain pending without automatic resend because push services provide no receipt lookup. A 404 or 410 retires the subscription.
