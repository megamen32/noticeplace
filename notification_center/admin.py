"""Root-only, narrowly scoped configuration store for NoticePlace admin UI."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Mapping
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .core import NotificationCenter, SEVERITIES, ValidationError, read_notification_rule_settings
from .http_api import telegram_create_forum_topic, telegram_edit_forum_topic
from .incident_card import CARD_SETTINGS
from .incident_model_policy import (
    incident_model_label,
    incident_model_state,
    normalize_incident_model,
    write_incident_model,
)
from .telegram_cleanup import SETTING as CLEANUP_SETTING, enabled as cleanup_enabled

PROJECT_PATTERN = re.compile(r"^[\w.-](?:[\w .-]{0,94}[\w.-])?$")
ROUTE_SEVERITIES = ("notice", "important", "critical", "emergency", "log")
DEFAULT_CALLS_OVERRIDE_PATH = Path("/etc/systemd/system/notification-center.service.d/zzzz-disable-automatic-calls.conf")
DEFAULT_HEALTH_CONFIG_PATH = Path("/etc/health-incident-fleet.json")
QUESTION_PHONE_SETTING = "question-phone:me"
HEALTH_THRESHOLD_KEYS = ("cpu_warn_percent", "ram_warn_percent", "disk_warn_percent")
MODEL_LOOKUP_INCIDENT_LIMIT = 200
RUNTIME_SETTING_ENV = {
    "call_repeat_min_interval_seconds": "CALL_REPEAT_MIN_INTERVAL_SECONDS",
    "call_uncertain_delay_seconds": "CALL_UNCERTAIN_DELAY_SECONDS",
    "matrix_call_critical_escalation_seconds": "MATRIX_CALL_CRITICAL_ESCALATION_SECONDS",
    "matrix_call_emergency_escalation_seconds": "MATRIX_CALL_EMERGENCY_ESCALATION_SECONDS",
    "android_phone_call_escalation_seconds": "ANDROID_PHONE_CALL_ESCALATION_SECONDS",
    "android_phone_emergency_call_escalation_seconds": "ANDROID_PHONE_EMERGENCY_CALL_ESCALATION_SECONDS",
    "android_phone_quiet_start_hour": "ANDROID_PHONE_QUIET_START_HOUR",
    "android_phone_quiet_end_hour": "ANDROID_PHONE_QUIET_END_HOUR",
    "android_telegram_call_escalation_seconds": "ANDROID_TELEGRAM_CALL_ESCALATION_SECONDS",
    "telegram_critical_repeat_seconds": "TELEGRAM_CRITICAL_REPEAT_SECONDS",
}


def parse_environment(path: Path) -> dict[str, str]:
    """Read a simple EnvironmentFile without interpreting shell syntax."""
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line or line.lstrip().startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def _environment_json(encoded: str) -> str:
    """Render compact JSON as one systemd EnvironmentFile value.

    systemd keeps single-quoted content literally, so raw UTF-8 survives, while
    backslash escapes from ensure_ascii would be dropped by systemd.
    """
    if "'" in encoded or "\n" in encoded or "\r" in encoded:
        raise ValidationError("configuration JSON cannot contain single quotes or line breaks")
    return f"'{encoded}'"


def _atomic_environment_update(path: Path, updates: Mapping[str, str]) -> None:
    """Replace only named EnvironmentFile values, keeping mode and comments."""
    original = path.read_text(encoding="utf-8") if path.exists() else ""
    lines = original.splitlines()
    remaining = dict(updates)
    rendered: list[str] = []
    for line in lines:
        if "=" in line and not line.lstrip().startswith("#"):
            key = line.split("=", 1)[0].strip()
            if key in remaining:
                rendered.append(f"{key}={remaining.pop(key)}")
                continue
        rendered.append(line)
    rendered.extend(f"{key}={value}" for key, value in remaining.items())
    mode = path.stat().st_mode & 0o777 if path.exists() else 0o600
    handle, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as file:
            file.write("\n".join(rendered).rstrip("\n") + "\n")
            file.flush()
            os.fsync(file.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _atomic_json_update(path: Path, value: Mapping[str, Any]) -> None:
    """Durably replace one operator-owned JSON file without a partial-write window."""
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = path.stat().st_mode & 0o777 if path.exists() else 0o640
    handle, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as file:
            json.dump(value, file, ensure_ascii=False, indent=2, sort_keys=True)
            file.write("\n")
            file.flush()
            os.fsync(file.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


class AdminConfigStore:
    """Manage only producer scopes and Telegram topic routing with rollback."""

    def __init__(
        self,
        primary_env: Path,
        routes_env: Path,
        state_dir: Path,
        restart: Callable[[], None] | None = None,
        apply_service: str | None = None,
        calls_override_path: Path | None = None,
        daemon_reload: Callable[[], None] | None = None,
        health_config_path: Path | None = None,
        start_health_monitor: Callable[[], None] | None = None,
    ) -> None:
        self.primary_env = primary_env
        self.routes_env = routes_env
        self.state_dir = state_dir
        self.audit_path = state_dir / "audit.jsonl"
        self.rollback_dir = state_dir / "rollbacks"
        self.restart = restart or self._restart_center
        self.apply_service = apply_service
        self.calls_override_path = calls_override_path or DEFAULT_CALLS_OVERRIDE_PATH
        self.daemon_reload = daemon_reload or self._daemon_reload
        self.health_config_path = health_config_path or DEFAULT_HEALTH_CONFIG_PATH
        self.start_health_monitor = start_health_monitor
        self._consumer_center: NotificationCenter | None = None

    @staticmethod
    def _restart_center() -> None:
        subprocess.run(["systemctl", "restart", "notification-center"], check=True, timeout=30)

    def snapshot(self, history_query: str | None = None) -> dict[str, Any]:
        """Return display-safe configuration; raw producer tokens never leave here."""
        scopes = self._scopes()
        cleanup_projects = self.telegram_cleanup_projects()
        cleanup_by_project = {p['project']: p['delete_resolved_telegram'] for p in cleanup_projects}
        projects = []
        for token, scope in scopes.items():
            projects.append({
                "project": str(scope["project"]),
                "max_severity": str(scope["max_severity"]),
                "fingerprint": self._fingerprint(token),
                "delete_resolved_telegram": cleanup_by_project.get(str(scope['project']), False),
            })
        health = self.health_dashboard()
        from .open_incidents import console_overview
        return {
            "projects": sorted(projects, key=lambda item: item["project"]),
            "health_diagnosis_policies": self.health_diagnosis_policies(),
            "telegram_cleanup_projects": cleanup_projects,
            "routes": self._topic_routes(),
            "topics": self.topics(),
            "human_request_routes": self.human_request_routes(),
            "consumers": self._consumers(),
            "event_history": self._consumer_notification_center().list_event_history(limit=100, query=history_query),
            "event_history_query": str(history_query or ""),
            "automatic_calls_enabled": self.automatic_calls_enabled(),
            "runtime_settings": self.runtime_settings(),
            "incident_model": health.get("incident_model", {}),
            "health": health,
            "question_phone": self.question_phone_preferences(),
            "question_phone_actors": self.question_phone_actor_choices(),
            **console_overview(self._consumer_notification_center(), now=time.time()),
        }

    def health_diagnosis_policies(self) -> list[dict[str, Any]]:
        """Return the redacted, replicated project pause-policy readback."""
        scopes = self._scopes()
        defaults: dict[str, bool] = {}
        for scope in scopes.values():
            project = str(scope.get("project") or "").strip()
            jobs = scope.get("agent_jobs")
            if (not project or project == "*" or not isinstance(jobs, list)
                    or "health-diagnosis" not in jobs):
                continue
            current = bool(scope.get("automatic_health_diagnosis", True))
            defaults[project] = defaults.get(project, True) and current
        center = self._consumer_notification_center()
        return [
            center.get_health_diagnosis_policy(project, default)
            for project, default in sorted(defaults.items())
        ]

    def health_dashboard(self) -> dict[str, Any]:
        """Project the live fleet config and durable health workflow for operators."""
        config: dict[str, Any] = {"targets": []}
        config_status = "Monitor config missing"
        try:
            raw = self.health_config_path.read_text(encoding="utf-8")
            config = self._validate_health_config(json.loads(raw))
            config_status = "Monitor config loaded"
        except (OSError, json.JSONDecodeError, ValidationError) as error:
            config_status = f"Monitor config unavailable: {str(error)[:160]}"
        center = self._consumer_notification_center()
        all_incidents = center.list_incidents()
        incidents = []
        for incident in all_incidents:
            if str(incident.get("state") or "") == "resolved":
                continue
            incident_id = str(incident["id"])
            plans = center.latest_health_plans(incident_id)
            selection = center.latest_health_selection(incident_id)
            progress = center.latest_health_progress(incident_id)
            verification = center.latest_health_verification(incident_id)
            if not any((plans, selection, progress, verification)) and "health:" not in str(incident.get("dedup_key") or ""):
                continue
            incidents.append({
                "incident": incident,
                "plans": plans,
                "selection": selection,
                "progress": progress,
                "verification": verification,
            })
        model_state = incident_model_state(center)
        model_state["last_used"] = self.last_used_incident_model(all_incidents)
        return {
            "config": config,
            "config_json": json.dumps(config, ensure_ascii=False, indent=2),
            "config_path": str(self.health_config_path),
            "config_status": config_status,
            "incidents": incidents,
            "incident_model": model_state,
            "integration": {
                "noticeplace": "connected",
                "fleet_monitor": "configured" if config.get("targets") else "not configured",
                "targets": len(config.get("targets", [])),
            },
        }

    def save_health_config(self, value: Mapping[str, Any], actor: str, run_monitor: bool = False) -> None:
        normalized = self._validate_health_config(value)
        rendered = json.dumps(normalized, ensure_ascii=False)
        if len(rendered.encode("utf-8")) > 65536:
            raise ValidationError("health monitor config exceeds 64 KiB")
        _atomic_json_update(self.health_config_path, normalized)
        self._audit({"action": "health_config_saved", "actor": actor, "subject": str(self.health_config_path), "target_count": len(normalized["targets"])})
        if run_monitor:
            if self.start_health_monitor is None:
                raise ValidationError("health monitor start is not configured")
            self.start_health_monitor()

    @staticmethod
    def _validate_health_config(value: Any) -> dict[str, Any]:
        if not isinstance(value, Mapping) or set(value) != {"targets"} or not isinstance(value.get("targets"), list):
            raise ValidationError("health config must contain only a targets list")
        if len(value["targets"]) > 64:
            raise ValidationError("health config supports at most 64 targets")
        targets: list[dict[str, Any]] = []
        seen: set[str] = set()
        allowed_target = {"target", "project", "recipient", "host_id", "source_id", "cpu_warn_percent", "ram_warn_percent", "disk_warn_percent", "log_rules"}
        for raw_target in value["targets"]:
            if not isinstance(raw_target, Mapping) or not set(raw_target).issubset(allowed_target):
                raise ValidationError("health target contains unsupported fields")
            target = str(raw_target.get("target") or "").strip()
            if not re.fullmatch(r"[A-Za-z0-9._@:-]{1,128}", target) or target in seen:
                raise ValidationError("health target must be unique and bounded")
            seen.add(target)
            normalized = {key: str(raw_target[key]).strip() for key in ("target", "project", "recipient", "host_id", "source_id") if key in raw_target}
            normalized["target"] = target
            for key, text in normalized.items():
                if not text or len(text) > 128 or any(character in text for character in "\r\n\x00"):
                    raise ValidationError(f"health target {key} must be bounded text")
            for key in HEALTH_THRESHOLD_KEYS:
                if key not in raw_target:
                    continue
                try:
                    threshold = float(raw_target[key])
                except (TypeError, ValueError) as error:
                    raise ValidationError(f"health threshold {key} must be numeric") from error
                if threshold < 0 or threshold > 100:
                    raise ValidationError(f"health threshold {key} must be between 0 and 100")
                normalized[key] = threshold
            rules = raw_target.get("log_rules", [])
            if not isinstance(rules, list) or len(rules) > 16:
                raise ValidationError("health target supports at most 16 log rules")
            normalized_rules = []
            for raw_rule in rules:
                if not isinstance(raw_rule, Mapping) or not set(raw_rule).issubset({"path", "backend", "keywords", "max_bytes", "max_lines"}):
                    raise ValidationError("health log rule contains unsupported fields")
                source_key = "path" if raw_rule.get("path") else "backend"
                source = str(raw_rule.get(source_key) or "").strip()
                if len(source) < 1 or len(source) > 256 or (source_key == "backend" and source not in {"journalctl", "logread"}):
                    raise ValidationError("health log rule source is invalid")
                keywords = raw_rule.get("keywords")
                if not isinstance(keywords, list) or not 1 <= len(keywords) <= 32:
                    raise ValidationError("health log rule keywords must contain 1 to 32 entries")
                clean_keywords = []
                for keyword in keywords:
                    text = str(keyword).strip()
                    if not text or len(text) > 96 or any(character in text for character in "\r\n\x00"):
                        raise ValidationError("health log keywords must be bounded text")
                    clean_keywords.append(text)
                rule: dict[str, Any] = {source_key: source, "keywords": clean_keywords}
                limit_key = "max_bytes" if source_key == "path" else "max_lines"
                if limit_key in raw_rule:
                    try:
                        limit = int(raw_rule[limit_key])
                    except (TypeError, ValueError) as error:
                        raise ValidationError(f"health {limit_key} must be an integer") from error
                    maximum = 1_048_576 if limit_key == "max_bytes" else 2000
                    if not 1 <= limit <= maximum:
                        raise ValidationError(f"health {limit_key} is outside the allowed bound")
                    rule[limit_key] = limit
                normalized_rules.append(rule)
            normalized["log_rules"] = normalized_rules
            targets.append(normalized)
        return {"targets": targets}

    def topics(self) -> list[dict[str, Any]]:
        """Return preset and custom Telegram topics through one admin model."""
        routes = self._topic_routes()
        result = []
        for topic_id, route in sorted(routes.items()):
            result.append({
                "id": topic_id,
                "name": str(route.get("name") or topic_id.replace("-", " ").title()),
                "chat_id": str(route.get("chat_id") or ""),
                "message_thread_id": int(route["message_thread_id"]) if route.get("message_thread_id") is not None else None,
                "enabled": bool(route.get("enabled", True)),
            })
        return result

    def save_topic(self, topic_id: str, name: str, chat_id: str, message_thread_id: str, enabled: bool, actor: str) -> dict[str, Any]:
        """Create or update any topic using the same durable runtime flow."""
        name = name.strip()
        chat_id = chat_id.strip()
        topic_id = topic_id.strip().lower()
        if topic_id == "new-topic":
            topic_id = re.sub(r"[^a-z0-9_-]+", "-", name.lower()).strip("-_") or "custom-topic"
            base = topic_id
            suffix = 2
            while topic_id in self._topic_routes():
                topic_id = f"{base}-{suffix}"
                suffix += 1
        if not name or len(name) > 128:
            raise ValidationError("topic name is required and must be at most 128 characters")
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", topic_id):
            raise ValidationError("topic id must contain lowercase letters, numbers, _ or -")
        if not re.fullmatch(r"-?\d+", chat_id):
            raise ValidationError("chat_id must be numeric")
        env = parse_environment(self.primary_env)
        token = env.get("TELEGRAM_BOT_TOKEN", "")
        routes_env = parse_environment(self.routes_env)
        auto_create = routes_env.get("TELEGRAM_AUTO_CREATE_TOPICS") or env.get("TELEGRAM_AUTO_CREATE_TOPICS", "")
        if not str(message_thread_id).strip():
            if not token or auto_create.lower() not in {"1", "true", "yes"}:
                raise ValidationError("topic id is required when Telegram auto-create is disabled")
            thread_id = telegram_create_forum_topic(token, chat_id, name)
        else:
            try:
                thread_id = int(message_thread_id)
            except (TypeError, ValueError) as error:
                raise ValidationError("topic id must be a positive integer") from error
        if thread_id <= 0:
            raise ValidationError("topic id must be a positive integer")
        routes = self._topic_routes()
        existing = routes.get(topic_id, {})
        old_name = str(existing.get("name") or topic_id.replace("-", " ").title())
        if existing and old_name != name and token:
            telegram_edit_forum_topic(token, chat_id, thread_id, name)
        routes[topic_id] = {"name": name, "chat_id": chat_id, "message_thread_id": thread_id, "enabled": enabled}
        self._consumer_notification_center().set_runtime_setting("telegram_topics_json", json.dumps(routes, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
        self._audit({"timestamp": int(time.time()), "actor": actor, "action": "topic_changed", "subject": topic_id, "created": not bool(existing)})
        return next(topic for topic in self.topics() if topic["id"] == topic_id)

    def human_request_routes(self) -> list[dict[str, Any]]:
        """Return explicit project destinations used only for HumanRequest cards."""
        routes = self._human_request_route_map()
        return [{"project": project, **route} for project, route in sorted(routes.items())]

    def save_human_request_route(
        self, project: str, chat_id: str, message_thread_id: str,
        chat_only: bool, enabled: bool, actor: str,
    ) -> dict[str, Any]:
        project = project.strip()
        chat_id = chat_id.strip()
        message_thread_id = message_thread_id.strip()
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", project):
            raise ValidationError("HumanRequest project must contain lowercase letters, numbers, _ or -")
        if not re.fullmatch(r"-?[0-9]+", chat_id):
            raise ValidationError("HumanRequest chat_id must be numeric")
        if type(chat_only) is not bool or type(enabled) is not bool:
            raise ValidationError("HumanRequest route flags must be boolean")
        if chat_only:
            if message_thread_id:
                raise ValidationError("chat-only HumanRequest route cannot include a topic id")
            route: dict[str, Any] = {"chat_id": chat_id, "chat_only": True, "enabled": enabled}
        else:
            try:
                thread_id = int(message_thread_id)
            except (TypeError, ValueError) as error:
                raise ValidationError("HumanRequest topic id must be a positive integer") from error
            if thread_id <= 0:
                raise ValidationError("HumanRequest topic id must be a positive integer")
            route = {"chat_id": chat_id, "message_thread_id": thread_id, "enabled": enabled}
        routes = self._human_request_route_map()
        routes[project] = route
        self._consumer_notification_center().set_runtime_setting(
            "human_request_telegram_routes_json",
            json.dumps(routes, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
        )
        self._audit({"timestamp": int(time.time()), "actor": actor,
                     "action": "human_request_telegram_route_changed", "subject": project})
        return {"project": project, **route}

    def delete_human_request_route(self, project: str, actor: str) -> None:
        project = project.strip()
        routes = self._human_request_route_map()
        if project not in routes:
            raise ValidationError("HumanRequest project route not found")
        del routes[project]
        self._consumer_notification_center().set_runtime_setting(
            "human_request_telegram_routes_json",
            json.dumps(routes, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
        )
        self._audit({"timestamp": int(time.time()), "actor": actor,
                     "action": "human_request_telegram_route_deleted", "subject": project})

    def delete_topic(self, topic_id: str, actor: str) -> None:
        """Remove any topic from live Notify routing without deleting Telegram history."""
        topic_id = topic_id.strip().lower()
        routes = self._topic_routes()
        if topic_id not in routes:
            raise ValidationError("topic not found")
        del routes[topic_id]
        self._consumer_notification_center().set_runtime_setting("telegram_topics_json", json.dumps(routes, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
        self._audit({"timestamp": int(time.time()), "actor": actor, "action": "topic_deleted", "subject": topic_id})

    def _live_delivery_defaults(self) -> dict[str, str]:
        """Read timing defaults from the managed worker, including systemd drop-ins."""
        if self.primary_env != Path("/etc/notification-center.env"):
            return {}
        try:
            pid = int(subprocess.check_output(
                ["systemctl", "show", "notification-center.service", "--property=MainPID", "--value"],
                text=True, timeout=2,
            ).strip())
            if pid <= 0:
                return {}
            environment = dict(
                item.split("=", 1) for item in Path(f"/proc/{pid}/environ").read_bytes().decode().split("\0") if "=" in item
            )
            allowed = set(RUNTIME_SETTING_ENV.values()) | {"MATRIX_CALL_ESCALATION_SECONDS"}
            return {key: value for key, value in environment.items() if key in allowed}
        except (OSError, ValueError, subprocess.SubprocessError):
            return {}

    def runtime_settings(self) -> dict[str, str]:
        """Return live timing controls with startup env values as migration defaults."""
        center = self._consumer_notification_center()
        env = parse_environment(self.primary_env)
        env.update(self._live_delivery_defaults())
        env.setdefault('CALL_UNCERTAIN_DELAY_SECONDS', '180')
        env.setdefault("MATRIX_CALL_CRITICAL_ESCALATION_SECONDS", env.get("MATRIX_CALL_ESCALATION_SECONDS", "0"))
        result = {
            key: center.get_runtime_setting(key, "3600" if key == "call_repeat_min_interval_seconds" else env.get(env_key, "0")) or "0"
            for key, env_key in RUNTIME_SETTING_ENV.items()
        }
        result.update({key: center.get_runtime_setting(key, default) or default for key, (default, _) in CARD_SETTINGS.items()})
        return result

    def set_runtime_settings(self, values: Mapping[str, str], actor: str) -> None:
        """Validate and persist live timing controls without restarting Notify."""
        center = self._consumer_notification_center()
        normalized: dict[str, str] = {}
        defaults = self.runtime_settings()
        for key in (*RUNTIME_SETTING_ENV, *CARD_SETTINGS):
            raw = str(values.get(key, defaults[key])).strip()
            try:
                number = float(raw)
            except (TypeError, ValueError) as error:
                raise ValidationError(f"{key} must be a non-negative number") from error
            if not math.isfinite(number) or number < 0:
                raise ValidationError(f"{key} must be a non-negative number")
            if key.endswith("_hour") and number > 24:
                raise ValidationError(f"{key} must be between 0 and 24")
            if key in CARD_SETTINGS:
                if key.endswith('_enabled') and number not in (0, 1):
                    raise ValidationError(f'{key} must be 0 or 1')
                if key == 'telegram_card_edit_interval_seconds' and not 15 <= number <= 86400:
                    raise ValidationError('Обновление карточки допускается не чаще одного раза в 15 секунд')
                if key == 'telegram_group_window_seconds' and number > 86400:
                    raise ValidationError('Интервал объединения не должен превышать сутки')
            normalized[key] = str(int(number)) if number.is_integer() else str(number)
        for key, value in normalized.items():
            center.set_runtime_setting(key, value)
        self._audit({"timestamp": int(time.time()), "actor": actor, "action": "runtime_settings_changed", "settings": normalized})

    def incident_model_setting(self, incidents: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        """Return the saved health-analysis model choice and its last real usage."""
        center = self._consumer_notification_center()
        state = incident_model_state(center)
        if incidents is None:
            incidents = center.list_incidents()
        state["last_used"] = self.last_used_incident_model(incidents)
        return state

    def set_incident_model(self, value: str, actor: str, expected_revision: str = "") -> str:
        """Persist one bounded model choice for future health analyses only."""
        try:
            normalized = normalize_incident_model(value)
        except ValueError as error:
            raise ValidationError(str(error)) from error
        try:
            write_incident_model(self._consumer_notification_center(), normalized, expected_revision)
        except ValueError as error:
            raise ValidationError(str(error)) from error
        self._audit({
            "timestamp": int(time.time()),
            "actor": actor,
            "action": "incident_model_changed",
            "model": normalized,
            "label": incident_model_label(normalized),
        })
        return normalized

    def last_used_incident_model(self, incidents: list[dict[str, Any]]) -> dict[str, Any] | None:
        """Return the newest per-incident health session receipt with a model.

        The lookup stays on the bounded per-incident health session events the
        dashboard already reads, one indexed lookup per health incident, so no
        global audit table scan is needed. Only an accepted session receipt
        counts as proof of a real run: a saved choice without such a receipt
        stays an unproven selection.
        """
        center = self._consumer_notification_center()
        best: tuple[float, dict[str, Any]] | None = None
        for incident in incidents[:MODEL_LOOKUP_INCIDENT_LIMIT]:
            if not isinstance(incident, Mapping):
                continue
            incident_id = str(incident.get("id") or "").strip()
            if not incident_id:
                continue
            if not self._is_health_incident(incident):
                continue
            try:
                rows = center._connection.execute(
                    "SELECT payload_json, created_at FROM events WHERE incident_id = ? AND event_type IN "
                    "('health.diagnosis_session_started','health.orchestrator_session_started',"
                    "'health.remediation_session_started') ORDER BY created_at DESC, rowid DESC LIMIT 9",
                    (incident_id,),
                ).fetchall()
            except sqlite3.Error:
                continue
            for row in rows:
                try:
                    payload = json.loads(str(row["payload_json"] or "{}"))
                except (TypeError, ValueError):
                    continue
                if not isinstance(payload, dict):
                    continue
                model = str(payload.get("model") or "").strip()
                if not model:
                    continue
                created_at = float(row["created_at"] or 0)
                if best is None or created_at > best[0]:
                    best = (created_at, {
                        "model": model,
                        "label": incident_model_label(model),
                        "stage": str(payload.get("stage") or ""),
                        "harness": str(payload.get("harness") or ""),
                        "incident_id": incident_id,
                        "created_at": created_at,
                    })
                break
        return best[1] if best else None

    @staticmethod
    def _is_health_incident(incident: Mapping[str, Any]) -> bool:
        """Recognize a health incident without reading its receipts."""
        return str(incident.get("event_type") or "").startswith("health.") or "health:" in str(incident.get("dedup_key") or "")
    def question_phone_actor_choices(self) -> list[str]:
        """Only return explicit existing Telegram actors; a wildcard is not consent."""
        env = parse_environment(self.primary_env)
        raw = env.get("ASK_HUMAN_ALLOWED_ACTORS", env.get("NOTIFY_TELEGRAM_ALLOWED_USER_IDS",
            env.get("TELEGRAM_CALLBACK_ALLOWED_USER_IDS", env.get("TELEGRAM_CHAT_ID", ""))))
        values = [part.strip() for part in raw.replace(';', ',').split(',') if part.strip()]
        if not values or '*' in values:
            return []
        actors = [part if ':' in part else 'telegram:' + part for part in values]
        return sorted(set(actor for actor in actors if re.fullmatch(r'telegram:[1-9][0-9]{0,19}', actor)))

    def question_phone_preferences(self) -> dict[str, Any]:
        """Read the one owner's protected schedule without exposing a phone target."""
        raw = self._consumer_notification_center().get_runtime_setting(QUESTION_PHONE_SETTING)
        try:
            value = json.loads(raw) if raw else None
        except json.JSONDecodeError:
            value = None
        if not isinstance(value, dict):
            return {'enabled': False, 'timezone': 'Europe/Moscow', 'weekdays': [0, 1, 2, 3, 4],
                    'start': '13:00', 'end': '20:00', 'actor': '',
                    'locale': 'ru-RU', 'target_ref': 'agentcall.configured_owner', 'approval_ref': ''}
        return {key: value.get(key) for key in ('enabled', 'timezone', 'weekdays', 'start', 'end',
                'actor', 'locale', 'target_ref', 'approval_ref')}

    def set_question_phone_preferences(self, form: Mapping[str, str], actor: str) -> None:
        """Save a typed owner-only call schedule through the existing SSO admin UI."""
        allowed = self.question_phone_actor_choices()
        selected = str(form.get('actor') or '').strip()
        enabled = form.get('enabled') == 'true'
        if form.get('enabled') not in {'true', 'false'}:
            raise ValidationError('Выберите, включены ли звонки с вопросами')
        if enabled and (form.get('consent') != 'yes' or selected not in allowed):
            raise ValidationError('Для звонков выберите свой разрешённый аккаунт и подтвердите расписание')
        if not enabled:
            selected = ''
        zone_name = str(form.get('timezone') or '').strip()
        try:
            ZoneInfo(zone_name)
        except (ZoneInfoNotFoundError, ValueError) as error:
            raise ValidationError('Выберите действующий часовой пояс') from error
        try:
            weekdays = sorted({int(part) for part in str(form.get('weekdays') or '').split(',') if part.strip()})
        except ValueError as error:
            raise ValidationError('Дни недели должны быть числами от 0 до 6') from error
        if not weekdays or any(day not in range(7) for day in weekdays):
            raise ValidationError('Выберите хотя бы один допустимый день недели')
        start, end = str(form.get('start') or ''), str(form.get('end') or '')
        try:
            start_time, end_time = (datetime.strptime(item, '%H:%M').time() for item in (start, end))
        except ValueError as error:
            raise ValidationError('Время задаётся в формате ЧЧ:ММ') from error
        if start_time >= end_time:
            raise ValidationError('Конец рабочего окна должен быть позже начала')
        value = {'enabled': enabled, 'timezone': zone_name, 'weekdays': weekdays,
                 'start': start, 'end': end, 'locale': 'ru-RU',
                 'actor': selected, 'target_ref': 'agentcall.configured_owner',
                 'approval_ref': f'admin-consent:{int(time.time())}' if enabled else ''}
        self._consumer_notification_center().set_runtime_setting(
            QUESTION_PHONE_SETTING, json.dumps(value, ensure_ascii=False, sort_keys=True))
        self._audit({'timestamp': int(time.time()), 'actor': actor,
                     'action': 'question_phone_preferences_changed',
                     'settings': {key: value[key] for key in ('enabled', 'timezone', 'weekdays', 'start', 'end', 'actor')}})

    def telegram_cleanup_projects(self) -> list[dict[str, Any]]:
        """Include ordinary consumer-token projects, not just legacy env tokens."""
        center = self._consumer_notification_center()
        projects = {str(scope['project']) for scope in self._scopes().values()}
        projects.update(str(row['project']) for row in center._connection.execute(
            'SELECT project FROM consumers UNION SELECT project FROM incidents'))
        values = {str(row['key']): str(row['value']) for row in center._connection.execute(
            'SELECT key,value FROM runtime_settings WHERE substr(key,1,?)=?',
            (len(CLEANUP_SETTING), CLEANUP_SETTING))}
        return [{'project': project, 'delete_resolved_telegram': values.get(CLEANUP_SETTING+project) == 'true'}
                for project in sorted(projects) if PROJECT_PATTERN.fullmatch(project)]

    def set_telegram_cleanup(self, project: str, enabled: bool, actor: str) -> None:
        """Opt in one producer project; reuse live settings and the existing queue."""
        if project not in {p['project'] for p in self.telegram_cleanup_projects()}:
            raise ValidationError('Неизвестный проект уведомлений')
        center = self._consumer_notification_center()
        previous = cleanup_enabled(center, project)
        if previous == enabled:
            return
        center.set_runtime_setting(CLEANUP_SETTING + project, 'true' if enabled else 'false')
        queued = 0
        if enabled:
            # Bound activation to recent cards Telegram can actually delete.
            # New recoveries use the same ordinary transition/dispatcher path.
            rows = center._connection.execute(
                "SELECT id FROM incidents WHERE project=? AND state='resolved' AND created_at>=? "
                "ORDER BY created_at DESC LIMIT 100", (project, time.time()-48*3600)).fetchall()
            from .telegram_cleanup import should_delete
            for row in rows:
                incident_id = str(row['id'])
                if (center.original_telegram_card(incident_id)
                        and should_delete(center, center.incident_card_payload(incident_id))):
                    center.queue_incident_card_refresh(incident_id)
                    queued += 1
        self._audit({'timestamp': int(time.time()), 'actor': actor, 'action': 'telegram_cleanup_changed',
                     'project': project, 'enabled': enabled, 'queued': queued})

    def automatic_calls_enabled(self) -> bool:
        """Return whether future automatic call escalation is allowed."""
        value = self._consumer_notification_center().get_runtime_setting("automatic_calls_enabled")
        if value is not None:
            return value.lower() in {"1", "true", "yes", "on"}
        return not self.calls_override_path.exists()

    def set_automatic_calls(self, enabled: bool, actor: str) -> None:
        """Toggle future call escalation without restarting the service."""
        center = self._consumer_notification_center()
        center.set_runtime_setting("automatic_calls_enabled", "true" if enabled else "false")
        if not enabled:
            self._cancel_queued_calls()
        self._audit({"timestamp": int(time.time()), "actor": actor, "action": "automatic_calls_changed", "enabled": enabled})

    def test_adapter(self, adapter: str, message: str, actor: str) -> dict[str, Any]:
        """Exercise one central Notify adapter through its HTTP MCP boundary."""
        adapter = adapter.strip().lower()
        message = message.strip() or "NoticePlace adapter test"
        if adapter not in {"phone", "message"}:
            raise ValidationError("adapter must be phone or message")
        env = parse_environment(self.primary_env)
        token = env.get("NOTIFY_MCP_TOKEN", "").strip()
        host = env.get("NOTIFY_CENTER_HOST", "127.0.0.1").strip() or "127.0.0.1"
        port = env.get("NOTIFY_CENTER_PORT", "8091").strip() or "8091"
        if not token:
            raise ValidationError("NOTIFY_MCP_TOKEN is not configured")
        if adapter == "message":
            try:
                scopes = json.loads(env.get("NOTIFY_CENTER_TOKENS_JSON", "{}"))
            except json.JSONDecodeError as error:
                raise ValidationError("NOTIFY_CENTER_TOKENS_JSON is invalid") from error
            scope_token, scope = next(
                ((candidate, value) for candidate, value in scopes.items() if isinstance(value, dict) and value.get("project")),
                ("", {}),
            )
            if not scope_token:
                raise ValidationError("no producer token is configured for adapter tests")
            payload = json.dumps({
                "schema": "notify.event.v1", "project": scope["project"], "recipient": "me",
                "kind": "notification", "severity": "notice", "title": "NoticePlace adapter test",
                "body": message, "dedup_key": f"admin-adapter-test:{secrets.token_hex(8)}",
            }).encode("utf-8")
            request = urllib.request.Request(
                f"http://{host}:{port}/v1/events", data=payload, method="POST",
                headers={"Authorization": f"Bearer {scope_token}", "Content-Type": "application/json", "Idempotency-Key": f"admin-adapter-test:{secrets.token_hex(8)}"},
            )
        else:
            payload = json.dumps({
                "jsonrpc": "2.0", "id": f"admin-adapter-test-{secrets.token_hex(8)}",
                "method": "tools/call", "params": {"name": "call", "arguments": {"channel": "phone", "message": message, "hangup_after": True, "connect_wait_seconds": 5}},
            }).encode("utf-8")
            request = urllib.request.Request(
                f"http://{host}:{port}/mcp", data=payload, method="POST",
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            )
        try:
            with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request, timeout=20) as response:
                result = json.loads(response.read())
        except (urllib.error.URLError, json.JSONDecodeError) as error:
            raise ValidationError("central Notify MCP did not respond") from error
        if result.get("error"):
            raise ValidationError(str(result["error"].get("message") or "central Notify adapter test failed"))
        value = result if adapter == "message" else (result.get("result", {}).get("structuredContent") or result.get("result", {}))
        if adapter == "message":
            accepted = response.status == 202 and isinstance(value, dict) and bool(value.get("event_id"))
        else:
            accepted = isinstance(value, dict) and value.get("ok") is True
        if not accepted:
            raise ValidationError("central Notify adapter test was not accepted")
        self._audit({"timestamp": int(time.time()), "actor": actor, "action": "adapter_test", "adapter": adapter, "ok": True})
        return value

    def _cancel_queued_calls(self) -> None:
        """Cancel future call work without touching an adapter already in flight."""
        database = parse_environment(self.primary_env).get("NOTIFY_CENTER_DB", "").strip()
        if not database:
            return
        center = NotificationCenter(database, self._scopes())
        with center._lock, center._connection:
            center._connection.execute(
                "UPDATE deliveries SET status='cancelled', last_error=?, updated_at=? WHERE status IN ('queued','claimed') AND channel IN ('android.phone.call','android.telegram.call','matrix.call')",
                ("automatic calls disabled by operator", time.time()),
            )

    @staticmethod
    def _daemon_reload() -> None:
        subprocess.run(["systemctl", "daemon-reload"], check=True, timeout=30)

    def create_consumer(self, project: str, name: str, chat_id: str, topic_id: str, matrix_delay_seconds: str, phone_delay_seconds: str, max_severity: str, actor: str, policy_json: str = "", operator_note: str = "") -> dict[str, Any]:
        """Create an operator-owned consumer policy and reveal its intake token once."""
        self._validate_project(project)
        self._validate_severity(max_severity)
        if policy_json.strip():
            try:
                policy = json.loads(policy_json)
            except json.JSONDecodeError as error:
                raise ValidationError("consumer policy JSON is invalid") from error
            if not isinstance(policy, list):
                raise ValidationError("consumer policy JSON must be a list")
        else:
            try:
                telegram_target: dict[str, Any] = {"kind": "telegram", "chat_id": int(chat_id)}
                if topic_id.strip():
                    telegram_target["topic_id"] = int(topic_id)
                matrix_delay = float(matrix_delay_seconds) if matrix_delay_seconds.strip() else None
                if matrix_delay is not None and matrix_delay <= 0:
                    raise ValueError("matrix delay must be positive")
                delay_seconds = float(phone_delay_seconds)
            except (TypeError, ValueError) as error:
                raise ValidationError("consumer Telegram target and delays must be numeric") from error
            policy = [telegram_target]
            if matrix_delay is not None:
                policy.append({"kind": "matrix", "delay_seconds": matrix_delay})
            policy.append({"kind": "phone", "delay_seconds": delay_seconds})
        self._attach_custom_telegram_topic(policy, name)
        created = self._consumer_notification_center().create_consumer(
            project=project,
            name=name,
            max_severity=max_severity,
            policy=policy,
            operator_note=operator_note,
        )
        self._audit({"timestamp": int(time.time()), "actor": actor, "action": "consumer_created", "subject": created["id"], "token_fingerprint": created["token_fingerprint"]})
        return created

    def update_consumer_policy(self, consumer_id: str, policy_json: str, actor: str) -> dict[str, Any]:
        """Replace the delivery policy of one consumer and keep its identity.

        The consumer keeps its id, its intake token, its project and its
        severity. Only the stages change, so a scoped Matrix route can gain
        its sender bindings without a new consumer and without a new grant.
        """
        try:
            policy = json.loads(policy_json or "")
        except json.JSONDecodeError as error:
            raise ValidationError("consumer policy JSON is invalid") from error
        if not isinstance(policy, list):
            raise ValidationError("consumer policy JSON must be a list")
        updated = self._consumer_notification_center().replace_consumer_policy(consumer_id, policy, actor)
        self._audit({
            "timestamp": int(time.time()),
            "actor": actor,
            "action": "consumer_policy_updated",
            "subject": consumer_id,
        })
        return updated

    def _attach_custom_telegram_topic(self, policy: list[dict[str, Any]], name: str) -> None:
        """Give each Telegram-targeting custom consumer one ordinary forum topic."""
        env = parse_environment(self.primary_env)
        routes_env = parse_environment(self.routes_env)
        if (routes_env.get("TELEGRAM_AUTO_CREATE_TOPICS") or env.get("TELEGRAM_AUTO_CREATE_TOPICS", "")).lower() not in {"1", "true", "yes"}:
            return
        token = env.get("TELEGRAM_BOT_TOKEN", "")
        try:
            routes = json.loads(routes_env.get("TELEGRAM_SEVERITY_ROUTES_JSON", "{}"))
        except json.JSONDecodeError as error:
            raise ValidationError("Telegram routes configuration is invalid") from error
        default_chat = str(env.get("TELEGRAM_CHAT_ID") or "")
        if not default_chat:
            default_chat = str(next((route.get("chat_id") for route in routes.values() if isinstance(route, dict) and route.get("chat_id")), ""))
        if not token or not default_chat:
            return
        topic_id: int | None = None
        for step in policy:
            if str(step.get("platform") or step.get("kind") or "") != "telegram":
                continue
            target = step.setdefault("target", {}) if step.get("platform") else step
            if not isinstance(target, dict) or str(target.get("chat_id") or "") != default_chat:
                continue
            if target.get("topic_id") is not None:
                topic_id = int(target["topic_id"])
                break
        if topic_id is None and any(str(step.get("platform") or step.get("kind") or "") == "telegram" for step in policy):
            topic_id = telegram_create_forum_topic(token, default_chat, name)
        if topic_id is not None:
            for step in policy:
                if str(step.get("platform") or step.get("kind") or "") == "telegram":
                    target = step.setdefault("target", {}) if step.get("platform") else step
                    if isinstance(target, dict) and str(target.get("chat_id") or "") == default_chat:
                        target["topic_id"] = topic_id

    def notification_rule_settings(self, incident_id: str) -> dict[str, Any]:
        database = parse_environment(self.primary_env).get("NOTIFY_CENTER_DB", "").strip()
        if not database:
            raise ValidationError("NOTIFY_CENTER_DB must be configured for consumer policies")
        if database.startswith("mesh:"):
            from .mesh_store import connect
            connection = connect(database, readonly=True)
        else:
            connection = sqlite3.connect(Path(database).resolve().as_uri() + "?mode=ro", uri=True)
            connection.row_factory = sqlite3.Row
        try:
            return read_notification_rule_settings(connection, incident_id)
        finally:
            connection.close()

    def set_notification_rule_option(
        self, incident_id: str, option: str, enabled: bool, expected_revision: int, actor: str,
    ) -> dict[str, Any]:
        return self._consumer_notification_center().set_notification_rule_option(
            incident_id, option, enabled, expected_revision, actor,
        )

    def _consumer_notification_center(self) -> NotificationCenter:
        if self._consumer_center is None:
            database = parse_environment(self.primary_env).get("NOTIFY_CENTER_DB", "").strip()
            if not database:
                raise ValidationError("NOTIFY_CENTER_DB must be configured for consumer policies")
            self._consumer_center = NotificationCenter(database, self._scopes())
        return self._consumer_center

    def _consumers(self) -> list[dict[str, Any]]:
        center = self._consumer_notification_center()
        rows = center._connection.execute("SELECT id FROM consumers ORDER BY created_at DESC").fetchall()
        return [consumer for row in rows if (consumer := center.get_consumer(str(row["id"]))) is not None]

    def create_project(self, project: str, max_severity: str, actor: str) -> str:
        self._validate_project(project)
        self._validate_severity(max_severity)
        scopes = self._scopes()
        if any(scope["project"] == project for scope in scopes.values()):
            raise ValidationError("project already has a producer token")
        token = secrets.token_urlsafe(32)
        scopes[token] = {"project": project, "max_severity": max_severity}
        self._apply_primary(scopes, actor, "project_created", project, token)
        return token

    def set_project_severity(self, project: str, max_severity: str, actor: str) -> None:
        self._validate_project(project)
        self._validate_severity(max_severity)
        scopes = self._scopes()
        token = self._token_for_project(scopes, project)
        scopes[token]["max_severity"] = max_severity
        self._apply_primary(scopes, actor, "project_severity_changed", project, token)

    def set_project_health_diagnosis(
        self,
        project: str,
        enabled: bool,
        actor: str,
        expected_current: bool | None = None,
        expected_generation: int | None = None,
    ) -> dict[str, Any] | None:
        """Toggle automatic diagnosis only for an existing health-enabled project."""
        self._validate_project(project)
        if not isinstance(enabled, bool):
            raise ValidationError("automatic_health_diagnosis must be boolean")
        scopes = self._scopes()
        token = self._token_for_project(scopes, project)
        if not scopes[token].get("agent_jobs"):
            raise ValidationError("project is not eligible for automatic health diagnosis")
        database = parse_environment(self.primary_env).get("NOTIFY_CENTER_DB", "").strip()
        if database:
            default_enabled = bool(scopes[token].get("automatic_health_diagnosis", True))
            center = self._consumer_notification_center()
            current_policy = center.get_health_diagnosis_policy(project, default_enabled)
            current = bool(current_policy["enabled"])
            if expected_current is not None and current is not expected_current:
                raise ValidationError("health diagnosis policy changed; reload before saving")
            generation = current_policy["generation"] if expected_generation is None else expected_generation
            return center.set_health_diagnosis_policy(
                project, enabled, actor, expected_generation=generation,
            )
        current = bool(scopes[token].get("automatic_health_diagnosis", True))
        if expected_current is not None and current is not expected_current:
            raise ValidationError("project policy changed since fleet preflight")
        if current is enabled:
            return None
        scopes[token]["automatic_health_diagnosis"] = enabled
        self._apply_primary(scopes, actor, "project_health_diagnosis_changed", project, token)
        return None

    def revoke_project(self, project: str, actor: str) -> None:
        self._validate_project(project)
        scopes = self._scopes()
        token = self._token_for_project(scopes, project)
        del scopes[token]
        self._apply_primary(scopes, actor, "project_revoked", project, token)

    def set_routes(self, routes: Mapping[str, Mapping[str, Any]], actor: str) -> None:
        normalized: dict[str, dict[str, Any]] = {}
        for severity, route in routes.items():
            if severity not in ROUTE_SEVERITIES:
                raise ValidationError("unsupported route severity")
            chat_id = str(route.get("chat_id") or "").strip()
            topic = route.get("message_thread_id")
            if not chat_id:
                continue
            if not re.fullmatch(r"-?\d+", chat_id):
                raise ValidationError("chat_id must be numeric")
            try:
                topic_id = int(topic)
            except (TypeError, ValueError) as error:
                raise ValidationError("message_thread_id must be a positive integer") from error
            if topic_id <= 0:
                raise ValidationError("message_thread_id must be a positive integer")
            normalized[severity] = {"chat_id": chat_id, "message_thread_id": topic_id}
        self._apply_routes(normalized, actor)

    def _scopes(self) -> dict[str, dict[str, Any]]:
        raw = parse_environment(self.primary_env).get("NOTIFY_CENTER_TOKENS_JSON", "{}")
        try:
            value = json.loads(raw)
        except json.JSONDecodeError as error:
            raise ValidationError("producer scope configuration is invalid JSON") from error
        if not isinstance(value, dict):
            raise ValidationError("producer scope configuration is invalid")
        normalized: dict[str, dict[str, Any]] = {}
        for token, scope in value.items():
            if not isinstance(token, str) or not isinstance(scope, dict):
                raise ValidationError("producer scope configuration is invalid")
            project, severity = str(scope.get("project") or ""), str(scope.get("max_severity") or "notice")
            self._validate_project(project)
            self._validate_severity(severity)
            agent_jobs = scope.get("agent_jobs", [])
            if not isinstance(agent_jobs, list) or any(
                not isinstance(job, str)
                or not job
                or len(job) > 128
                or any(character not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-" for character in job)
                for job in agent_jobs
            ):
                raise ValidationError("producer agent_jobs configuration is invalid")
            normalized[token] = {"project": project, "max_severity": severity}
            if agent_jobs:
                normalized[token]["agent_jobs"] = list(dict.fromkeys(agent_jobs))
            if "automatic_health_diagnosis" in scope:
                if not isinstance(scope["automatic_health_diagnosis"], bool):
                    raise ValidationError("automatic_health_diagnosis must be boolean")
                normalized[token]["automatic_health_diagnosis"] = scope["automatic_health_diagnosis"]
            # Lifecycle-v2 fields belong to the credential, not to the console.
            # Rebuilding the scope from a whitelist silently erased
            # incident_role, principal_id and the verification grants, which
            # broke the work-finished transition for every executor token.
            # Keep the reviewed v2 fields exactly as stored, so a console action
            # can only change what it was explicitly asked to change.
            for field in ("incident_role", "principal_id", "verification_sources",
                          "verification_owned_sources", "verification_consumer_ids"):
                if field not in scope:
                    continue
                normalized[token][field] = self._validate_lifecycle_field(field, scope[field])
        return normalized

    @staticmethod
    def _validate_lifecycle_field(field: str, value: Any) -> Any:
        """Validate one reviewed lifecycle-v2 scope field."""
        if field == "incident_role":
            if value not in ("producer", "verifier", "executor"):
                raise ValidationError("incident_role must be producer, verifier or executor")
            return value
        if field == "principal_id":
            if not isinstance(value, str) or not value.strip() or len(value) > 128:
                raise ValidationError("principal_id must be an explicit bounded identity")
            if any(ord(character) < 32 or ord(character) == 127 for character in value):
                raise ValidationError("principal_id must be an explicit bounded identity")
            return value
        if field == "verification_owned_sources":
            if not isinstance(value, bool):
                raise ValidationError("verification_owned_sources must be boolean")
            return value
        if field == "verification_sources":
            if (not isinstance(value, list)
                    or any(not isinstance(item, str) or not item.strip() or "*" in item for item in value)
                    or len(value) != len(set(value))):
                raise ValidationError("verification sources must be explicit unique exact identities")
            return list(value)
        if field == "verification_consumer_ids":
            if (not isinstance(value, list)
                    or any(not isinstance(item, str) or not item or "*" in item for item in value)
                    or len(value) != len(set(value))):
                raise ValidationError("consumer grants require exact reviewed identities")
            return list(value)
        raise ValidationError("unsupported lifecycle scope field")

    def _routes(self) -> dict[str, dict[str, Any]]:
        raw = parse_environment(self.routes_env).get("TELEGRAM_SEVERITY_ROUTES_JSON", "{}")
        try:
            value = json.loads(raw)
        except json.JSONDecodeError as error:
            raise ValidationError("route configuration is invalid JSON") from error
        if not isinstance(value, dict):
            raise ValidationError("route configuration is invalid")
        return {str(key): dict(route) for key, route in value.items() if isinstance(route, dict)}

    def _topic_routes(self) -> dict[str, dict[str, Any]]:
        """Prefer the live DB topic registry and retain env routes during migration."""
        center = self._consumer_notification_center()
        raw = center.get_runtime_setting("telegram_topics_json")
        if raw is None:
            return self._routes()
        try:
            value = json.loads(raw)
        except json.JSONDecodeError:
            return self._routes()
        return {str(key): dict(route) for key, route in value.items() if isinstance(route, dict)} if isinstance(value, dict) else self._routes()

    def _human_request_route_map(self) -> dict[str, dict[str, Any]]:
        """Read HumanRequest destinations from their isolated live runtime setting."""
        raw = self._consumer_notification_center().get_runtime_setting("human_request_telegram_routes_json")
        if raw is None:
            return {}
        try:
            value = json.loads(raw)
        except json.JSONDecodeError as error:
            raise ValidationError("HumanRequest route configuration is invalid JSON") from error
        if not isinstance(value, dict) or any(not isinstance(route, dict) for route in value.values()):
            raise ValidationError("HumanRequest route configuration is invalid")
        return {str(key): dict(route) for key, route in value.items()}

    def _apply_primary(self, scopes: Mapping[str, Mapping[str, Any]], actor: str, action: str, project: str, token: str) -> None:
        encoded = json.dumps(scopes, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        self._apply(self.primary_env, {"NOTIFY_CENTER_TOKENS_JSON": _environment_json(encoded)}, actor, action, project, token)

    def _apply_routes(self, routes: Mapping[str, Mapping[str, Any]], actor: str) -> None:
        encoded = json.dumps(routes, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        self._apply(self.routes_env, {"TELEGRAM_SEVERITY_ROUTES_JSON": _environment_json(encoded)}, actor, "routes_changed", "routes", None)

    def _apply(self, path: Path, updates: Mapping[str, str], actor: str, action: str, subject: str, token: str | None) -> None:
        if self.apply_service:
            self._submit_job(path, updates, actor, action, subject, token)
            return
        self._apply_direct(path, updates, actor, action, subject, token)

    def _apply_direct(self, path: Path, updates: Mapping[str, str], actor: str, action: str, subject: str, token: str | None) -> None:
        self.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.rollback_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        rollback = self.rollback_dir / f"{int(time.time())}-{secrets.token_hex(4)}"
        rollback.mkdir(mode=0o700)
        backup = rollback / path.name
        shutil.copy2(path, backup)
        try:
            _atomic_environment_update(path, updates)
            self.restart()
        except Exception:
            shutil.copy2(backup, path)
            self.restart()
            raise
        self._audit({"timestamp": int(time.time()), "actor": actor, "action": action, "subject": subject, "token_fingerprint": self._fingerprint(token) if token else None, "rollback": str(rollback)})

    def _submit_job(self, path: Path, updates: Mapping[str, str], actor: str, action: str, subject: str, token: str | None) -> None:
        """Hand a root-only configuration job to the narrowly scoped helper."""
        target = "primary" if path == self.primary_env else "routes" if path == self.routes_env else None
        if target is None:
            raise ValidationError("unsupported configuration target")
        pending = self.state_dir / "pending"
        pending.mkdir(mode=0o700, parents=True, exist_ok=True)
        job_id = secrets.token_hex(16)
        job = pending / f"{job_id}.json"
        payload = {"target": target, "updates": dict(updates), "actor": actor, "action": action, "subject": subject, "token": token}
        handle, temporary = tempfile.mkstemp(prefix=f".{job_id}.", dir=str(pending))
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as file:
                json.dump(payload, file, sort_keys=True)
                file.flush()
                os.fsync(file.fileno())
            os.chmod(temporary, 0o600)
            os.replace(temporary, job)
            subprocess.run(["systemctl", "start", f"{self.apply_service}@{job_id}.service"], check=True, timeout=45)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
            if job.exists():
                job.unlink()

    def _audit(self, record: Mapping[str, Any]) -> None:
        self.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        with self.audit_path.open("a", encoding="utf-8") as file:
            file.write(json.dumps(record, sort_keys=True) + "\n")
            file.flush()
            os.fsync(file.fileno())
        os.chmod(self.audit_path, 0o600)

    @staticmethod
    def _token_for_project(scopes: Mapping[str, Mapping[str, str]], project: str) -> str:
        found = [token for token, scope in scopes.items() if scope["project"] == project]
        if len(found) != 1:
            raise ValidationError("project was not found")
        return found[0]

    @staticmethod
    def _fingerprint(token: str | None) -> str:
        return "sha256:" + hashlib.sha256(str(token or "").encode()).hexdigest()[:12]

    @staticmethod
    def _validate_project(project: str) -> None:
        if not PROJECT_PATTERN.fullmatch(project):
            raise ValidationError("project must use letters, digits, spaces, dot, underscore, or hyphen")

    @staticmethod
    def _validate_severity(severity: str) -> None:
        if severity not in SEVERITIES:
            raise ValidationError("unsupported max severity")


def apply_pending_job(job_id: str, primary_env: Path, routes_env: Path, state_dir: Path) -> None:
    """Apply one BFF-created job; used only by the root systemd helper unit."""
    if not re.fullmatch(r"[0-9a-f]{32}", job_id):
        raise ValidationError("invalid admin job")
    job = state_dir / "pending" / f"{job_id}.json"
    with job.open(encoding="utf-8") as file:
        payload = json.load(file)
    target = payload.get("target")
    path = primary_env if target == "primary" else routes_env if target == "routes" else None
    if path is None or not isinstance(payload.get("updates"), dict):
        raise ValidationError("invalid admin job")
    store = AdminConfigStore(primary_env, routes_env, state_dir)
    store._apply_direct(path, {str(key): str(value) for key, value in payload["updates"].items()}, str(payload.get("actor") or "sso:operator"), str(payload.get("action") or "configuration_changed"), str(payload.get("subject") or "configuration"), str(payload["token"]) if payload.get("token") else None)
