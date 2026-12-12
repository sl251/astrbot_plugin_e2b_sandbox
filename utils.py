"""通用轻量辅助函数与向后兼容配置读取。"""

import copy
import inspect
import math

from .constants import (
    BILLING_PRESETS,
    CONFIG_GROUP_DEFAULTS,
    CONFIG_GROUP_FALLBACKS,
    CONFIG_GROUPS,
)


def shlex_quote(value: str):
    """对传入远端 Shell 的参数做单引号安全转义。"""
    return "'" + str(value).replace("'", "'\"'\"'") + "'"


def _config_value_equal(first, second):
    """区分布尔值与整数地比较两个配置值是否等价。"""
    if isinstance(first, bool) or isinstance(second, bool):
        return isinstance(first, bool) and isinstance(second, bool) and first is second
    return first == second


def config_get(config, key: str, default=None):
    """读取插件配置：支持新版折叠分组，同时兼容旧版平铺配置与动态覆盖。"""
    if not isinstance(config, dict):
        return default
    group_name = CONFIG_GROUPS.get(key)
    group = config.get(group_name) if group_name else None
    if (not isinstance(group, dict) or key not in group) and group_name in CONFIG_GROUP_FALLBACKS:
        fallback = config.get(CONFIG_GROUP_FALLBACKS[group_name])
        if isinstance(fallback, dict) and key in fallback:
            group = fallback
    has_flat = key in config
    has_grouped = isinstance(group, dict) and key in group
    if has_flat and has_grouped:
        # 新分组被显式改离默认值时优先使用新分组；否则保留旧版平铺配置避免升级丢配置
        schema_default = CONFIG_GROUP_DEFAULTS.get(key)
        if not _config_value_equal(group[key], schema_default):
            return group[key]
        return config[key]
    if has_grouped:
        return group[key]
    if has_flat:
        return config[key]
    return default


def migrate_legacy_grouped_config(config):
    """将旧版平铺配置中的非默认值无损迁入折叠分组，避免升级重置且不在界面重复显示。"""
    save_config = getattr(config, "save_config", None)
    if not isinstance(config, dict) or not callable(save_config):
        return False
    changed = False
    for key, group_name in CONFIG_GROUPS.items():
        # estimated_hourly_usd 仍放在顶层条件展示，不迁出平铺键
        if key == "estimated_hourly_usd":
            continue
        group = config.get(group_name)
        if not isinstance(group, dict) or key not in config:
            continue
        default_val = CONFIG_GROUP_DEFAULTS[key]
        flat_val = config[key]
        if _config_value_equal(flat_val, default_val):
            continue
        if key not in group or _config_value_equal(group.get(key), default_val):
            group[key] = copy.deepcopy(flat_val)
        config[key] = copy.deepcopy(default_val)
        changed = True
    if changed:
        save_config()
    return changed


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
        return "custom", custom_rate
    if raw_preset == "off":
        return "off", 0.0
    if custom_rate > 0:
        return "custom", custom_rate
    return "off", 0.0


async def invoke_provider_method(method, **kwargs):
    """兼容调用供应商异步方法：若方法未声明 options 或 **kwargs，则自动过滤避免 TypeError。"""
    if "options" in kwargs:
        try:
            params = inspect.signature(method).parameters
            supports_options = (
                "options" in params
                or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
            )
        except (TypeError, ValueError):
            supports_options = True
        if not supports_options:
            kwargs.pop("options", None)
    return await method(**kwargs)
