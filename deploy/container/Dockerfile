ARG PYTHON_IMAGE=python:3.12.15-slim-bookworm@sha256:34386ef0cb081344d7ec1c103ba398e6e9f64e9ab3a1509accc92a4e24a07258
FROM ${PYTHON_IMAGE}
ARG SOURCE_REVISION
LABEL org.opencontainers.image.title="NoticePlace API" \
      org.opencontainers.image.source="https://github.com/megamen32/noticeplace" \
      org.opencontainers.image.revision="${SOURCE_REVISION}"
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HOME=/tmp
WORKDIR /app
COPY VERSION LICENSE ./
COPY server/COPYING.API ./server/
COPY bin/noticeplace-api /app/bin/noticeplace-api
# Only reviewed application files may become public, even in a dirty context.
COPY notification_center/__init__.py notification_center/admin.py notification_center/admin_http.py notification_center/web_push.py notification_center/push_console.py \
     notification_center/agentcall_phone.py notification_center/android_phone.py \
     notification_center/api_rollout.py notification_center/audit_retention.py notification_center/consumer_lifecycle.py notification_center/consumer_onboarding.py \
     notification_center/core.py notification_center/delivery_retry.py notification_center/exmanager_notice_transport.py \
     notification_center/gptadmin_agent.py notification_center/gptadmin_phone.py notification_center/herder_human_completion.py \
     notification_center/health_workflow.py notification_center/herder_action_owner.py \
     notification_center/historical_discard.py notification_center/history_compaction.py notification_center/http_api.py \
     notification_center/human_request_original.py notification_center/human_request_progress.py notification_center/incident_call_chain.py \
     notification_center/incident_card.py notification_center/incident_classifier.py notification_center/incident_lifecycle.py notification_center/source_silence.py \
     notification_center/call_outcomes.py notification_center/fenced_call_client.py notification_center/open_incidents.py notification_center/weekly_digest.py \
     notification_center/progress_receipts.py notification_center/reconciliation_policy.py notification_center/repair_loop.py \
     notification_center/incident_model_policy.py notification_center/off_watch.py notification_center/incident_story.py notification_center/mini_app.py notification_center/repair_batch.py notification_center/repair_pull.py notification_center/repair_pull_http.py notification_center/repair_pull_store.py notification_center/repair_native_start.py notification_center/herder_bans.py notification_center/herder_bans_store.py notification_center/incident_session_policy.py \
     notification_center/incident_skills.py notification_center/instructions.py notification_center/landing.py \
     notification_center/maintenance_clock.py notification_center/maintenance_expiry.py notification_center/mesh_core.py notification_center/phone_line.py \
     notification_center/mesh_store.py notification_center/notification_mute_policy.py notification_center/operator_consumer_policy.py \
     notification_center/operator_instructions.py notification_center/prelaunch_receipt.py notification_center/retention.py \
     notification_center/runtime_lease.py notification_center/selected_card.py notification_center/source_context.py \
     notification_center/source_gate.py notification_center/startup_watermark.py notification_center/task_decision_service.py notification_center/task_decision_view.py \
     notification_center/task_decisions.py notification_center/telegram_cleanup.py notification_center/telegram_format.py \
     notification_center/telegram_interactions.py notification_center/voice_recipient.py notification_center/watchdog.py ./notification_center/
COPY notification_center/mini/index.html ./notification_center/mini/
COPY mcp/__init__.py mcp/ask_human_mcp.py mcp/notify_mcp.py ./mcp/
COPY deploy/container/Dockerfile deploy/container/README.md deploy/container/compose.yaml deploy/container/healthcheck.py ./deploy/container/
RUN tar --sort=name --mtime=@0 --owner=0 --group=0 -czf source.tar.gz \
    VERSION LICENSE server/COPYING.API bin/noticeplace-api notification_center/*.py notification_center/mini/* mcp/*.py deploy/container/* \
    && cp deploy/container/healthcheck.py healthcheck.py
RUN test -n "$SOURCE_REVISION" && printf '%s\n' "$SOURCE_REVISION" > /app/.source-revision
USER 65532:65532
EXPOSE 8091
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 CMD ["python", "/app/healthcheck.py"]
ENTRYPOINT ["python", "/app/bin/noticeplace-api"]
