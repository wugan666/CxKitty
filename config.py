import os
import warnings
from pathlib import Path

import yaml

# 配置文件路径, 可通过环境变量 CXKITTY_CONFIG 或命令行 --config 指定
# 便于多开时各实例使用不同配置
CONFIG_FILE = os.environ.get("CXKITTY_CONFIG", "config.yml")

try:
    with open(CONFIG_FILE, "r", encoding="utf8") as fp:
        conf = yaml.safe_load(fp) or {}
except FileNotFoundError:
    conf = {}
    warnings.warn(f"Config file not found: {CONFIG_FILE}", RuntimeWarning)

if not isinstance(conf, dict):
    raise ValueError(f"配置文件根节点必须是映射: {CONFIG_FILE}")


def _section(name: str, defaults: dict) -> dict:
    value = conf.get(name, {})
    if not isinstance(value, dict):
        raise ValueError(f"配置项 {name} 必须是映射")
    return {**defaults, **value}


# 路径配置
SESSIONS_PATH = Path(conf.get("session_path") or "session")
LOGS_PATH = Path(conf.get("log_path") or "logs")
EXPORT_PATH = Path(conf.get("export_path") or "export")
FACE_PATH = Path(conf.get("face_image_path") or "faces")

# 创建导出目录
EXPORT_PATH.mkdir(parents=True, exist_ok=True)

# 基本配置
MULTI_SESS: bool = conf.get("multi_session", True)
TUI_MAX_HEIGHT: int | None = conf.get("tui_max_height", 25)
MASKACC: bool = conf.get("mask_acc", True)
FETCH_UPLOADED_FACE: bool = conf.get("fetch_uploaded_face", True)
# 学习通请求代理；默认自动检测本地混合端口，不读取系统代理。
PROXY: str | None = conf.get("proxy", "auto")

# WebUI 多账号、多课程并发限制
CONCURRENCY = _section(
    "concurrency",
    {"max_jobs": 8, "max_per_account": 3, "video_lanes": 1, "light_lanes": 2, "scan_workers": 4},
)


def _positive(value, default: int, maximum: int = 64) -> int:
    try:
        return max(1, min(maximum, int(value)))
    except (TypeError, ValueError):
        return default


MAX_CONCURRENT_JOBS: int = _positive(CONCURRENCY.get("max_jobs"), 8)
MAX_CONCURRENT_PER_ACCOUNT: int = min(
    MAX_CONCURRENT_JOBS, _positive(CONCURRENCY.get("max_per_account"), 3)
)
# 单门课程内部并行：视频通道数、文档/测验通道数、章节扫描并发数
VIDEO_LANES: int = _positive(CONCURRENCY.get("video_lanes"), 1, 8)
LIGHT_LANES: int = _positive(CONCURRENCY.get("light_lanes"), 2, 8)
SCAN_WORKERS: int = _positive(CONCURRENCY.get("scan_workers"), 4, 16)

# 任务配置
WORK = _section(
    "work",
    {"enable": True, "export": False, "wait": 15, "fallback_fuzzer": False, "fallback_save": True},
)
VIDEO = _section("video", {"enable": True, "wait": 15, "speed": 1.0, "report_rate": 58})
DOCUMENT = _section("document", {"enable": True, "wait": 15})
EXAM = _section("exam", {"fallback_fuzzer": False, "persubmit_delay": 15, "confirm_submit": True})

# 任务使能配置
WORK_EN: bool = WORK.get("enable", True)
VIDEO_EN: bool = VIDEO.get("enable", True)
DOCUMENT_EN: bool = DOCUMENT.get("enable", True)

# 任务延时配置
WORK_WAIT: int = WORK.get("wait", 15)
VIDEO_WAIT: int = VIDEO.get("wait", 15)
DOCUMENT_WAIT: int = DOCUMENT.get("wait", 15)

# 搜索器配置
SEARCHERS = conf.get("searchers", [])
if SEARCHERS is None:
    SEARCHERS = []
if not isinstance(SEARCHERS, list):
    raise ValueError("配置项 searchers 必须是列表")
