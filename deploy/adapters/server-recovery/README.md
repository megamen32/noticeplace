# Independent server recovery adapter

This adapter is reusable code for recovering one enabled systemd service over
an existing SSH route. It checks the remote host identity, skips planned
maintenance, serializes recovery on the target, and starts only an inactive or
failed unit. It never reboots the host and never touches application data.

Install the script and unit files from the managed NoticePlace release. Keep
the operator-owned values in `/etc/noticeplace-recovery.env` with mode `0600`.
The example profile for this infrastructure is in
`deploy/local/roomhacker/noticeplace-recovery.env.example`.

The SSH target must already have a verified host key. This adapter does not
create keys, change SSH configuration, or add a new recovery route.
