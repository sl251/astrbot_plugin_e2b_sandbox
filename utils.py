"""通用轻量辅助函数与向后兼容配置读取。"""

import math

from .constants import BILLING_PRESETS, CONFIG_GROUP_DEFAULTS, CONFIG_GROUPS


def shlex_quote(value: str):
    """对传入远端 Shell 的参数做单引号安全转义。"""
    return "'" + str(value).replace("'", "'\"'\"'") + "'"


def config_get(config, key: str, default=None):
    """读取插件配置：支持新版折叠分组，同时兼容旧版平铺配置与动态覆盖。"""
    if not isinstance(config, dict):
        return default
    group_name = CONFIG_GROUPS.get(key)
    group = config.get(group_name) if group_name else None
    has_flat = key in config
    has_grouped = isinstance(group, dict) and key in group
    if has_flat and has_grouped:
        # 新分组被显式改离默认值时优先使用新分组；否则保留旧版平铺配置避免升级丢配置
        schema_default = CONFIG_GROUP_DEFAULTS.get(key)
        if group[key] != schema_default:
            return group[key]
        return config[key]
    if has_grouped:
        return group[key]
    if has_flat:
        return config[key]
    return default


def _positive_float(value):
    if isinstance(value, bool):
        return 0.0
    try:
        num = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return num if math.isfinite(num) and num > 0 else 0.0


def resolve_billing_rate(config):
    """根据计费规格预设或自定义费率解析 (preset_id, 每小时美元单价)。"""
    raw_preset = str(config_get(config, "billing_preset", "") or "").strip()
    custom_rate = _positive_float(config_get(config, "estimated_hourly_usd", 0.0))
    if raw_preset in BILLING_PRESETS and raw_preset != "off":
        return raw_preset, BILLING_PRESETS[raw_preset]
    if raw_preset == "custom":
        return ("custom", custom_rate) if custom_rate > 0 else ("off", 0.0)
    if raw_preset == "off":
        # 兼容从旧版升级的用户：旧配置曾在根级写过 estimated_hourly_usd，而新字段 billing_preset 刚填充为默认 off
        if isinstance(config, dict) and "estimated_hourly_usd" in config:
            legacy_rate = _positive_float(config.get("estimated_hourly_usd"))
            if legacy_rate > 0:
                return "custom", legacy_rate
        return "off", 0.0
    if custom_rate > 0:
        return "custom", custom_rate
    return "off", 0.0
