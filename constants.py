"""插件全局默认参数、文件限制与自动依赖映射常量。"""

import re

# paused 表示云端确认休眠，idle 只表示本地任务已结束、由供应商自动管理待机。
INACTIVE_SESSION_STATES = frozenset(("paused", "idle"))

DEFAULT_EXEC_TIMEOUT = 60
DEFAULT_OUTPUT_LIMIT = 2000
DEFAULT_PROXY = ""
DEFAULT_TEMPLATE = ""
DEFAULT_SANDBOX_SCOPE = "session"
DEFAULT_UPLOAD_DIR = "/home/user/uploads"
DEFAULT_WORK_DIR = "/home/user"
DEFAULT_EXPORT_DIRNAME = "exports"
MAX_RESULT_LIMIT = 20000
MAX_SESSION_FILE_COUNT = 5
MAX_GENERATED_FILE_CANDIDATES = 3
MAX_CACHED_EXPORTS_PER_SESSION = 100
MAX_IMAGES_PER_EXECUTION = 5
PENDING_UPLOAD_TTL_SECONDS = 1800
DEFAULT_MAX_RETURN_FILE_SIZE_MB = 5
MAX_RETURN_FILE_SIZE_MB = 50
DEFAULT_MAX_UPLOAD_FILE_SIZE_MB = 20
DEFAULT_FILE_RETENTION_HOURS = 24
DEFAULT_SESSION_RETENTION_HOURS = 12
DEFAULT_SANDBOX_TIMEOUT = 600
DEFAULT_DUPLICATE_EXEC_WINDOW_SECONDS = 10
DEFAULT_MAX_RUNNING_SANDBOXES = 3
DEFAULT_MAX_QUEUE_SIZE = 10
DEFAULT_QUEUE_WAIT_TIMEOUT = 15
DEFAULT_IDLE_PAUSE_SECONDS = 30
DEFAULT_PAUSED_RETENTION_HOURS = 12
DEFAULT_EXECUTION_HISTORY_DAYS = 30
SANDBOX_API_TIMEOUT = 20
PLUGIN_NAME = "astrbot_plugin_e2b_sandbox"

# E2B 官方按秒计费规格预设（vCPU $0.000014/秒 + RAM $0.0000045/GiB/秒，折算为每小时美元）
BILLING_PRESETS = {
    "off": 0.0,
    "e2b_2c512m": 0.1089,   # 2 vCPU / 512 MiB（约 $0.000030/秒）
    "e2b_2c1g": 0.1170,     # 2 vCPU / 1 GiB（约 $0.000033/秒）
    "e2b_2c4g": 0.1656,     # 2 vCPU / 4 GiB（约 $0.000046/秒）
    "e2b_4c8g": 0.3312,     # 4 vCPU / 8 GiB（约 $0.000092/秒）
    "e2b_8c8g": 0.5328,     # 8 vCPU / 8 GiB（约 $0.000148/秒）
}

# 嵌套配置分组映射（兼容新版折叠配置与旧版平铺配置）
CONFIG_GROUPS = {
    "monthly_budget_usd": "quota_settings",
    "estimated_hourly_usd": "quota_settings",
    "user_daily_calls": "quota_settings",
    "group_daily_calls": "quota_settings",
    "user_daily_runtime": "quota_settings",
    "group_daily_runtime": "quota_settings",
    "global_daily_runtime": "quota_settings",
    "user_cooldown_seconds": "quota_settings",
    "group_cooldown_seconds": "quota_settings",
    "max_running_sandboxes": "runtime_settings",
    "timeout": "runtime_settings",
    "idle_pause_seconds": "runtime_settings",
    "paused_sandbox_retention_hours": "runtime_settings",
    "max_queue_size": "runtime_settings",
    "queue_wait_timeout": "runtime_settings",
    "allow_keep_running": "runtime_settings",
    "default_template": "tool_settings",
    "max_output_length": "file_settings",
    "max_upload_file_size_mb": "file_settings",
    "max_return_file_size_mb": "file_settings",
    "file_retention_hours": "file_settings",
    "execution_history_days": "file_settings",
    "prefer_e2b_for_code": "tool_settings",
    "hide_restricted_local_tools": "tool_settings",
    "e2b_api_key": "tool_settings",
    "routing_strategy": "provider_settings",
    "allow_paid_fallback": "provider_settings",
    "paid_mode": "provider_settings",
    "default_provider": "provider_settings",
    "provider_accounts": "provider_settings",
    "approved_extensions": "provider_settings",
}

# 兼容此前开发版使用的 advanced_settings 分组名
CONFIG_GROUP_FALLBACKS = {
    "file_settings": "advanced_settings",
    "tool_settings": "advanced_settings",
}

CONFIG_GROUP_DEFAULTS = {
    "monthly_budget_usd": 0.0,
    "estimated_hourly_usd": 0.0,
    "user_daily_calls": 0,
    "group_daily_calls": 0,
    "user_daily_runtime": 0,
    "group_daily_runtime": 0,
    "global_daily_runtime": 0,
    "user_cooldown_seconds": 0,
    "group_cooldown_seconds": 0,
    "max_running_sandboxes": DEFAULT_MAX_RUNNING_SANDBOXES,
    "timeout": DEFAULT_EXEC_TIMEOUT,
    "idle_pause_seconds": DEFAULT_IDLE_PAUSE_SECONDS,
    "paused_sandbox_retention_hours": DEFAULT_PAUSED_RETENTION_HOURS,
    "max_queue_size": DEFAULT_MAX_QUEUE_SIZE,
    "queue_wait_timeout": DEFAULT_QUEUE_WAIT_TIMEOUT,
    "allow_keep_running": False,
    "default_template": DEFAULT_TEMPLATE,
    "max_output_length": DEFAULT_OUTPUT_LIMIT,
    "max_upload_file_size_mb": DEFAULT_MAX_UPLOAD_FILE_SIZE_MB,
    "max_return_file_size_mb": DEFAULT_MAX_RETURN_FILE_SIZE_MB,
    "file_retention_hours": DEFAULT_FILE_RETENTION_HOURS,
    "execution_history_days": DEFAULT_EXECUTION_HISTORY_DAYS,
    "prefer_e2b_for_code": True,
    "hide_restricted_local_tools": True,
    "e2b_api_key": "",
    "routing_strategy": "free_first",
    "allow_paid_fallback": False,
    "paid_mode": "legacy",
    "default_provider": "",
    "provider_accounts": [],
    "approved_extensions": [],
}
SANDBOX_PATH_PATTERN = re.compile(r"(/home/user(?:/[\w\-. \u4e00-\u9fff]+)+)")

# 绘图相关模块与符号集合，用于按需触发 matplotlib 中文字体与图像回传引导
PLOT_MODULES = frozenset({"matplotlib", "pylab", "seaborn", "wordcloud", "plotly"})
PLOT_IDENTIFIERS = frozenset({
    "plt", "sns", "WordCloud", "savefig", "figure", "subplots",
    "imshow", "matshow", "boxplot", "hist", "scatter",
})

IMPORT_PACKAGE_MAP = {
    "PIL": "Pillow",
    "bs4": "beautifulsoup4",
    "cv2": "opencv-python",
    "dotenv": "python-dotenv",
    "jieba": "jieba",
    "matplotlib": "matplotlib",
    "numpy": "numpy",
    "openpyxl": "openpyxl",
    "pandas": "pandas",
    "requests": "requests",
    "seaborn": "seaborn",
    "sklearn": "scikit-learn",
    "wordcloud": "wordcloud",
}
