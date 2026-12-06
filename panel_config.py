"""Allow-listed dashboard editor for existing AstrBot plugin configuration."""
import hashlib
import json
import math

from .constants import CONFIG_GROUP_DEFAULTS, CONFIG_GROUPS, MAX_RETURN_FILE_SIZE_MB
from .utils import config_get

# Credentials, proxy URLs, extension approvals, and whitelist member IDs never cross this editor.
RULES = {
    "sandbox_scope": ("session", "group_member"),
    "enable_user_whitelist": bool,
    "user_daily_calls": (int, 0, None),
    "group_daily_calls": (int, 0, None),
    "user_daily_runtime": (int, 0, None),
    "group_daily_runtime": (int, 0, None),
    "global_daily_runtime": (int, 0, None),
    "user_cooldown_seconds": (int, 0, None),
    "group_cooldown_seconds": (int, 0, None),
    "max_running_sandboxes": (int, 1, 20),
    "timeout": (int, 5, None),
    "idle_pause_seconds": (int, 5, 3600),
    "paused_sandbox_retention_hours": (int, 1, 720),
    "max_queue_size": (int, 0, 100),
    "queue_wait_timeout": (int, 1, 120),
    "allow_keep_running": bool,
    "billing_preset": ("off", "e2b_2c512m", "e2b_2c1g", "e2b_2c4g", "e2b_4c8g", "e2b_8c8g", "custom"),
    "estimated_hourly_usd": (float, 0, None),
    "monthly_budget_usd": (float, 0, None),
    "max_output_length": (int, 200, 20000),
    "max_upload_file_size_mb": (int, 1, 100),
    "max_return_file_size_mb": (int, 1, MAX_RETURN_FILE_SIZE_MB),
    "file_retention_hours": (int, 1, 168),
    "execution_history_days": (int, 7, 365),
}
ROOT_DEFAULTS = {"sandbox_scope": "session", "enable_user_whitelist": True, "billing_preset": "off"}


def valid(key, value):
    if key not in RULES:
        return False
    rule = RULES[key]
    if rule is bool:
        return type(value) is bool
    if isinstance(rule[0], str):
        return type(value) is str and value in rule
    kind, low, high = rule
    if kind is int:
        if type(value) is not int or abs(value) > 2**53 - 1:
            return False
    elif type(value) not in (int, float) or abs(value) > 2**53 - 1 or not math.isfinite(value):
        return False
    return value >= low and (high is None or value <= high)


def public_settings(config):
    values = {}
    for key in RULES:
        default = ROOT_DEFAULTS.get(key, CONFIG_GROUP_DEFAULTS.get(key))
        raw = config_get(config, key, default)
        # Preserve compatibility if an older configuration uses an unusual value.
        # An invalid field is not sent as a value and must not be written back on a no-op.
        values[key] = raw if valid(key, raw) else None
    revision = hashlib.sha256(json.dumps(values, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return {"values": values, "revision": revision, "editable": callable(getattr(config, "save_config", None))}


class StaleSettingsError(Exception):
    pass


def save_settings(config, changes, expected_revision):
    if not isinstance(config, dict) or not callable(getattr(config, "save_config", None)):
        raise NotImplementedError
    if (not isinstance(changes, dict) or not changes or len(changes) > len(RULES)
            or not all(valid(key, value) for key, value in changes.items())):
        raise ValueError
    state = public_settings(config)
    if expected_revision != state["revision"]:
        raise StaleSettingsError
    # Share the same config instance with the runtime. Save with the host's
    # existing persistence implementation, not a separate file or SQLite copy.
    patch = {}
    for key, value in changes.items():
        group_name = CONFIG_GROUPS.get(key)
        # estimated_hourly_usd remains a top-level field in the host schema.
        if key == "estimated_hourly_usd" and not (
            isinstance(config.get(group_name), dict) and key in config[group_name]
        ):
            group_name = None
        if group_name:
            existing = config.get(group_name)
            group = patch.setdefault(group_name, dict(existing) if isinstance(existing, dict) else {})
            group[key] = value
            if key in config:
                patch[key] = value
        else:
            patch[key] = value
    missing = object()
    before = {key: config.get(key, missing) for key in patch}
    config.update(patch)
    try:
        config.save_config()
    except Exception:
        for key, value in before.items():
            if value is missing:
                config.pop(key, None)
            else:
                config[key] = value
        raise
    return public_settings(config)
