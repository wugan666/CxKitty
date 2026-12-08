#!/usr/bin/env python3
"""CxKitty 本地 WebUI 后端。

仅使用 Python 标准库提供 HTTP/进程管理，使用项目已有的
PyYAML 读写配置。默认只监听 127.0.0.1。
"""

from __future__ import annotations

import argparse
import concurrent.futures
import importlib
import ipaddress
import json
import math
import mimetypes
import os
import re
import secrets
import signal
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import uuid
import webbrowser
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

import yaml

FROZEN = bool(getattr(sys, "frozen", False))
PROJECT_ROOT = (
    Path(sys.executable).resolve().parent if FROZEN else Path(__file__).resolve().parent
)
BUNDLE_ROOT = Path(getattr(sys, "_MEIPASS", PROJECT_ROOT)).resolve()
STATIC_ROOT = (BUNDLE_ROOT / "webui").resolve()
CONFIG_PATH = PROJECT_ROOT / "config.yml"
LOGS_ROOT = PROJECT_ROOT / "logs"
RUNTIME_STATUS_PATH = LOGS_ROOT / "runtime_status.json"
MAX_BODY_SIZE = 1024 * 1024
MAX_LOG_LINES = 2000
MAX_PROGRESS_LOG_BYTES = 8 * 1024 * 1024
RUNNING_LOG_MAX_AGE_SECONDS = 120
PROGRESS_CACHE_MAX_ENTRIES = 512

_PROGRESS_CACHE_LOCK = threading.RLock()
_PROGRESS_CACHE: dict[Path, tuple[int, int, dict[str, Any]]] = {}

LOG_LINE_RE = re.compile(
    r"^(?P<timestamp>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3}) "
    r"\[(?P<component>[^]]+)] (?P<level>[A-Z]+) -> ?(?P<message>.*)$"
)
COURSE_RE = re.compile(r"获取课程章节成功 \(共 (?P<total>\d+) 个\) \[(?P<name>.+?)\(Cou\.")
CHAPTER_RE = re.compile(
    r"(?:获取章节任务节点卡片成功 共 \d+ 个|"
    r"章节 任务节点解析成功 共 \d+ 个|忽略完成任务点) "
    r"\[(?P<label>[^]:]+):(?P<name>.+?)\(Id\.\d+\)]"
)
VIDEO_START_RE = re.compile(
    r"开始播放 .*?\[PointVideo\(title=(?P<title>.*?) duration=(?P<duration>\d+)\b"
)
VIDEO_REPORT_RE = re.compile(r"播放上报成功 (?P<current>\d+)/(?P<total>\d+)")
DOCUMENT_START_RE = re.compile(r"开始完成文档阅读 PointDocument\(title=(?P<title>.*?) jobid=")
QUESTION_TOTAL_RE = re.compile(r"已缓存共 (?P<total>\d+) 道题")


class WebUIError(Exception):
    """可转换为 JSON HTTP 响应的业务异常。"""

    def __init__(self, status: int, message: str, code: str = "request_failed") -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.code = code


def _expect_type(container: dict[str, Any], key: str, expected: type, path: str) -> None:
    if key in container and type(container[key]) is not expected:
        raise ValueError(f"配置项 {path}.{key} 必须是 {expected.__name__}")


def _expect_number(
    container: dict[str, Any],
    key: str,
    path: str,
    *,
    minimum: float | None = None,
) -> None:
    if key not in container:
        return
    value = container[key]
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"配置项 {path}.{key} 必须是有限数值")
    if minimum is not None and value < minimum:
        raise ValueError(f"配置项 {path}.{key} 不能小于 {minimum}")


def _validate_json_compatible(value: Any, path: str = "config") -> None:
    """确保 YAML 数据可以无损返回给 WebUI JSON 客户端。"""
    if value is None or isinstance(value, (str, bool, int)):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{path} 不能包含 NaN 或 Infinity")
        return
    if isinstance(value, list):
        for index, item in enumerate(value):
            _validate_json_compatible(item, f"{path}[{index}]")
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError(f"{path} 的字段名必须是字符串")
            _validate_json_compatible(item, f"{path}.{key}")
        return
    raise ValueError(f"{path} 包含不支持的类型: {type(value).__name__}")


def validate_config(value: Any) -> dict[str, Any]:
    """校验 WebUI 可编辑的配置结构，未知字段保留不动。"""
    if not isinstance(value, dict):
        raise ValueError("配置根节点必须是映射")
    _validate_json_compatible(value)

    for key in ("session_path", "log_path", "export_path", "face_image_path"):
        if key in value and (not isinstance(value[key], str) or not value[key].strip()):
            raise ValueError(f"配置项 {key} 必须是非空字符串")
    for key in ("multi_session", "mask_acc", "fetch_uploaded_face"):
        _expect_type(value, key, bool, "config")

    if "tui_max_height" in value:
        height = value["tui_max_height"]
        if height is not None and (type(height) is not int or height <= 0):
            raise ValueError("配置项 tui_max_height 必须是正整数或 null")
    if "proxy" in value and value["proxy"] is not None:
        proxy = value["proxy"]
        if not isinstance(proxy, str) or not proxy.strip():
            raise ValueError("配置项 proxy 必须是字符串或 null")

    section_rules = {
        "video": (
            ("enable", bool),
            ("wait", int),
        ),
        "work": (
            ("enable", bool),
            ("export", bool),
            ("wait", int),
            ("fallback_fuzzer", bool),
            ("fallback_save", bool),
        ),
        "document": (("enable", bool), ("wait", int)),
        "exam": (
            ("fallback_fuzzer", bool),
            ("confirm_submit", bool),
        ),
    }
    for section_name, rules in section_rules.items():
        if section_name not in value:
            continue
        section = value[section_name]
        if not isinstance(section, dict):
            raise ValueError(f"配置项 {section_name} 必须是映射")
        for key, expected in rules:
            if expected is bool:
                _expect_type(section, key, bool, section_name)
            elif key in section and (type(section[key]) is not int or section[key] < 0):
                raise ValueError(f"配置项 {section_name}.{key} 必须是非负整数")

    if isinstance(value.get("video"), dict):
        _expect_number(value["video"], "speed", "video", minimum=0.01)
        if "report_rate" in value["video"]:
            rate = value["video"]["report_rate"]
            if type(rate) is not int or rate <= 0:
                raise ValueError("配置项 video.report_rate 必须是正整数")
    if isinstance(value.get("exam"), dict):
        _expect_number(value["exam"], "persubmit_delay", "exam", minimum=0)

    concurrency = value.get("concurrency")
    if concurrency is not None:
        if not isinstance(concurrency, dict):
            raise ValueError("配置项 concurrency 必须是映射")
        for key in ("max_jobs", "max_per_account"):
            if key in concurrency and (type(concurrency[key]) is not int or concurrency[key] <= 0):
                raise ValueError(f"配置项 concurrency.{key} 必须是正整数")
        max_jobs = concurrency.get("max_jobs", 8)
        max_per_account = concurrency.get("max_per_account", 3)
        if max_per_account > max_jobs:
            raise ValueError("配置项 concurrency.max_per_account 不能大于 max_jobs")

    searchers = value.get("searchers", [])
    if searchers is None:
        searchers = []
        value["searchers"] = searchers
    if not isinstance(searchers, list):
        raise ValueError("配置项 searchers 必须是列表")
    for index, searcher in enumerate(searchers):
        if not isinstance(searcher, dict):
            raise ValueError(f"配置项 searchers[{index}] 必须是映射")
        if not isinstance(searcher.get("type"), str) or not searcher["type"].strip():
            raise ValueError(f"配置项 searchers[{index}].type 必须是非空字符串")
    return value


class ConfigStore:
    """带锁的 YAML 配置存储。"""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.RLock()

    def read(self) -> dict[str, Any]:
        with self._lock:
            try:
                with self.path.open("r", encoding="utf-8") as file:
                    value = yaml.safe_load(file) or {}
            except FileNotFoundError as error:
                raise WebUIError(HTTPStatus.NOT_FOUND, "配置文件 config.yml 不存在") from error
            except yaml.YAMLError as error:
                raise WebUIError(
                    HTTPStatus.INTERNAL_SERVER_ERROR, f"配置文件 YAML 无效: {error}"
                ) from error
            try:
                return validate_config(value)
            except ValueError as error:
                raise WebUIError(HTTPStatus.INTERNAL_SERVER_ERROR, f"当前配置无效: {error}") from error

    def write(self, value: Any) -> dict[str, Any]:
        try:
            validated = validate_config(value)
        except ValueError as error:
            raise WebUIError(HTTPStatus.BAD_REQUEST, str(error)) from error

        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temp_path: Path | None = None
            try:
                with tempfile.NamedTemporaryFile(
                    mode="w",
                    encoding="utf-8",
                    newline="\n",
                    dir=self.path.parent,
                    prefix=f".{self.path.name}.",
                    suffix=".tmp",
                    delete=False,
                ) as file:
                    temp_path = Path(file.name)
                    yaml.safe_dump(
                        validated,
                        file,
                        allow_unicode=True,
                        sort_keys=False,
                        default_flow_style=False,
                    )
                    file.flush()
                    os.fsync(file.fileno())
                os.replace(temp_path, self.path)
                importlib.invalidate_caches()
                if "config" in sys.modules:
                    importlib.reload(sys.modules["config"])
                else:
                    importlib.import_module("config")
            except OSError as error:
                raise WebUIError(HTTPStatus.INTERNAL_SERVER_ERROR, f"保存配置失败: {error}") from error
            except Exception as error:
                raise WebUIError(
                    HTTPStatus.INTERNAL_SERVER_ERROR, f"配置已写入，但重新加载失败: {error}"
                ) from error
            finally:
                if temp_path is not None and temp_path.exists():
                    try:
                        temp_path.unlink()
                    except OSError:
                        pass
            return validated


AUTH_TERMINAL_STATES = frozenset({"succeeded", "failed", "expired", "cancelled"})


@dataclass
class AuthFlow:
    """单个二维码登录流程；API/Session 不与其他流程共享。"""

    auth_id: str
    api: Any
    state: str
    created_at: str
    updated_at: str
    expires_at: str
    expires_monotonic: float
    message: str
    qr_content: str | None = None
    scanned_name: str | None = None
    account: dict[str, Any] | None = None
    error_code: str | None = None
    terminal_monotonic: float | None = None
    closed: bool = False
    cancel_event: threading.Event = field(default_factory=threading.Event)
    lock: threading.Lock = field(default_factory=threading.Lock)


class AuthManager:
    """本地、线程安全的登录流程管理器。"""

    def __init__(
        self,
        *,
        qr_ttl: int = 180,
        terminal_ttl: int = 300,
        max_flows: int = 20,
        max_network: int = 5,
    ) -> None:
        self._lock = threading.RLock()
        self._flows: dict[str, AuthFlow] = {}
        self._save_lock = threading.Lock()
        self._network = threading.BoundedSemaphore(max(1, max_network))
        self._qr_ttl = max(1, qr_ttl)
        self._terminal_ttl = max(1, terminal_ttl)
        self._max_flows = max(1, max_flows)
        self._closed = False
        self._stop_event = threading.Event()
        self._cleaner = threading.Thread(
            target=self._cleanup_loop,
            name="cxkitty-auth-cleaner",
            daemon=True,
        )
        self._cleaner.start()

    @staticmethod
    def _masked_account(account: Any, index: int | None) -> dict[str, Any]:
        from utils import mask_name, mask_phone

        raw_name = str(account.name or "")
        return {
            "index": index,
            "name": mask_name(raw_name) if raw_name else "",
            "phone": mask_phone(str(account.phone)),
            "puid": account.puid,
        }

    @staticmethod
    def _account_index(puid: Any) -> int | None:
        from utils import sessions_load

        for index, session in enumerate(sessions_load()):
            if session.puid == puid:
                return index
        return None

    def _save_authenticated(self, api: Any, password: str | None) -> dict[str, Any]:
        from utils import save_session

        try:
            with self._save_lock:
                save_session(api.session.ck_dump(), api.acc, password)
                index = self._account_index(api.acc.puid)
        except Exception as error:
            raise WebUIError(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                "登录成功，但保存本机会话失败",
                "session_save_failed",
            ) from error
        return self._masked_account(api.acc, index)

    def _acquire_network(self) -> None:
        if not self._network.acquire(timeout=1.0):
            raise WebUIError(
                HTTPStatus.TOO_MANY_REQUESTS,
                "当前登录请求较多，请稍后重试",
                "auth_busy",
            )

    @staticmethod
    def _close_api_locked(flow: AuthFlow) -> None:
        if flow.closed:
            return
        flow.closed = True
        try:
            flow.api.session.close()
        except Exception:
            pass

    def _finish_flow_locked(
        self,
        flow: AuthFlow,
        state: str,
        message: str,
        *,
        code: str | None = None,
        account: dict[str, Any] | None = None,
    ) -> None:
        flow.state = state
        flow.message = message
        flow.error_code = code
        flow.account = account
        flow.updated_at = _utc_now()
        flow.terminal_monotonic = time.monotonic()
        flow.qr_content = None
        self._close_api_locked(flow)

    @staticmethod
    def _snapshot_locked(flow: AuthFlow) -> dict[str, Any]:
        result: dict[str, Any] = {
            "auth_id": flow.auth_id,
            "state": flow.state,
            "message": flow.message,
            "created_at": flow.created_at,
            "updated_at": flow.updated_at,
            "expires_at": flow.expires_at,
            "poll_after_ms": 1000,
        }
        if flow.state in {"waiting", "scanned"}:
            result["image_url"] = f"/api/auth/qr/{flow.auth_id}/image.svg"
        if flow.scanned_name:
            result["nickname"] = flow.scanned_name
        if flow.account is not None:
            result["account"] = dict(flow.account)
        if flow.error_code:
            result["code"] = flow.error_code
        return result

    def _get_flow(self, auth_id: str) -> AuthFlow:
        with self._lock:
            flow = self._flows.get(auth_id)
        if flow is None:
            raise WebUIError(HTTPStatus.NOT_FOUND, "二维码登录流程不存在", "auth_not_found")
        return flow

    def _expire_if_needed_locked(self, flow: AuthFlow) -> bool:
        if flow.state in AUTH_TERMINAL_STATES:
            return True
        if flow.cancel_event.is_set():
            self._finish_flow_locked(
                flow,
                "cancelled",
                "二维码登录已取消",
                code="qr_cancelled",
            )
            return True
        if time.monotonic() >= flow.expires_monotonic:
            flow.cancel_event.set()
            self._finish_flow_locked(
                flow,
                "expired",
                "二维码已失效",
                code="qr_expired",
            )
            return True
        return False

    def login_password(
        self,
        phone: str,
        password: str,
        *,
        remember_password: bool,
    ) -> dict[str, Any]:
        from cxapi import ChaoXingAPI

        api = ChaoXingAPI()
        acquired = False
        try:
            self._acquire_network()
            acquired = True
            try:
                authenticated, _result = api.login_passwd(phone, password)
                if not authenticated:
                    raise WebUIError(
                        HTTPStatus.UNAUTHORIZED,
                        "手机号或密码错误",
                        "invalid_credentials",
                    )
                if api.accinfo() is not True:
                    raise WebUIError(
                        HTTPStatus.BAD_GATEWAY,
                        "登录成功，但无法获取账号信息",
                        "profile_fetch_failed",
                    )
            except WebUIError:
                raise
            except Exception as error:
                raise WebUIError(
                    HTTPStatus.BAD_GATEWAY,
                    "登录服务暂时不可用",
                    "provider_unavailable",
                ) from error
            finally:
                self._network.release()
                acquired = False
            account = self._save_authenticated(api, password if remember_password else None)
            return {"ok": True, "account": account}
        finally:
            if acquired:
                self._network.release()
            api.session.close()

    def relogin(
        self,
        account_index: int,
        password: str | None,
        *,
        remember_password: bool | None,
    ) -> dict[str, Any]:
        from cxapi import ChaoXingAPI
        from utils import sessions_load

        sessions = sessions_load()
        if account_index < 0 or account_index >= len(sessions):
            raise WebUIError(HTTPStatus.BAD_REQUEST, "账号序号超出范围", "account_invalid")
        session = sessions[account_index]
        supplied_password = password is not None
        login_password = password if supplied_password else session.passwd
        if not login_password:
            raise WebUIError(
                HTTPStatus.CONFLICT,
                "该账号没有已保存的密码，请输入密码",
                "password_required",
            )
        saved_password = (
            login_password if (not supplied_password or remember_password is True) else None
        )

        api = ChaoXingAPI()
        acquired = False
        try:
            api.session.ck_clear()
            self._acquire_network()
            acquired = True
            try:
                authenticated, _result = api.login_passwd(session.phone, login_password)
                if not authenticated:
                    raise WebUIError(
                        HTTPStatus.UNAUTHORIZED,
                        "手机号或密码错误",
                        "invalid_credentials",
                    )
                if api.accinfo() is not True:
                    raise WebUIError(
                        HTTPStatus.BAD_GATEWAY,
                        "重新登录成功，但无法获取账号信息",
                        "profile_fetch_failed",
                    )
            except WebUIError:
                raise
            except Exception as error:
                raise WebUIError(
                    HTTPStatus.BAD_GATEWAY,
                    "登录服务暂时不可用",
                    "provider_unavailable",
                ) from error
            finally:
                self._network.release()
                acquired = False
            account = self._save_authenticated(api, saved_password)
            return {"ok": True, "account": account}
        finally:
            if acquired:
                self._network.release()
            api.session.close()

    def create_qr(self) -> dict[str, Any]:
        from cxapi import ChaoXingAPI

        now = datetime.now(timezone.utc)
        auth_id = secrets.token_urlsafe(24)
        api = ChaoXingAPI()
        flow = AuthFlow(
            auth_id=auth_id,
            api=api,
            state="creating",
            created_at=now.isoformat(),
            updated_at=now.isoformat(),
            expires_at=(now + timedelta(seconds=self._qr_ttl)).isoformat(),
            expires_monotonic=time.monotonic() + self._qr_ttl,
            message="正在创建二维码",
        )
        with self._lock:
            if self._closed:
                api.session.close()
                raise WebUIError(
                    HTTPStatus.SERVICE_UNAVAILABLE,
                    "登录服务正在关闭",
                    "auth_closed",
                )
            terminal = sorted(
                (item for item in self._flows.values() if item.state in AUTH_TERMINAL_STATES),
                key=lambda item: item.terminal_monotonic or 0.0,
            )
            while len(self._flows) >= self._max_flows and terminal:
                self._flows.pop(terminal.pop(0).auth_id, None)
            if len(self._flows) >= self._max_flows:
                api.session.close()
                raise WebUIError(
                    HTTPStatus.TOO_MANY_REQUESTS,
                    "活动二维码数量已达上限",
                    "auth_limit",
                )
            self._flows[auth_id] = flow

        acquired = False
        try:
            self._acquire_network()
            acquired = True
            api.qr_get()
            qr_content = api.qr_geturl()
        except WebUIError:
            with self._lock:
                self._flows.pop(auth_id, None)
            api.session.close()
            raise
        except Exception as error:
            with self._lock:
                self._flows.pop(auth_id, None)
            api.session.close()
            raise WebUIError(
                HTTPStatus.BAD_GATEWAY,
                "二维码创建失败，请稍后重试",
                "provider_unavailable",
            ) from error
        finally:
            if acquired:
                self._network.release()

        with flow.lock:
            if self._expire_if_needed_locked(flow):
                return self._snapshot_locked(flow)
            flow.qr_content = qr_content
            flow.state = "waiting"
            flow.message = "等待扫码"
            flow.updated_at = _utc_now()
            return self._snapshot_locked(flow)

    def poll_qr(self, auth_id: str) -> dict[str, Any]:
        from utils import mask_name

        flow = self._get_flow(auth_id)
        with flow.lock:
            if self._expire_if_needed_locked(flow):
                return self._snapshot_locked(flow)

            acquired = False
            try:
                self._acquire_network()
                acquired = True
                result = flow.api.login_qr()
                if not isinstance(result, dict):
                    raise ValueError("二维码状态响应格式无效")
                if self._expire_if_needed_locked(flow):
                    return self._snapshot_locked(flow)

                if result.get("status") is True:
                    if flow.api.accinfo() is not True:
                        self._finish_flow_locked(
                            flow,
                            "failed",
                            "登录成功，但无法获取账号信息",
                            code="profile_fetch_failed",
                        )
                        raise WebUIError(
                            HTTPStatus.BAD_GATEWAY,
                            flow.message,
                            "profile_fetch_failed",
                        )
                    # accinfo 后、会话落盘前再次让取消和过期优先。
                    if self._expire_if_needed_locked(flow):
                        return self._snapshot_locked(flow)
                    try:
                        account = self._save_authenticated(flow.api, None)
                    except WebUIError as error:
                        self._finish_flow_locked(
                            flow,
                            "failed",
                            error.message,
                            code=error.code,
                        )
                        raise
                    self._finish_flow_locked(
                        flow,
                        "succeeded",
                        "登录成功",
                        account=account,
                    )
                else:
                    qr_type = str(result.get("type") or "")
                    if qr_type == "1":
                        self._finish_flow_locked(
                            flow,
                            "failed",
                            "二维码验证错误",
                            code="qr_invalid",
                        )
                    elif qr_type == "2":
                        self._finish_flow_locked(
                            flow,
                            "expired",
                            "二维码已失效",
                            code="qr_expired",
                        )
                    elif qr_type == "4":
                        nickname = str(result.get("nickname") or "").strip()
                        flow.scanned_name = mask_name(nickname) if nickname else None
                        flow.state = "scanned"
                        flow.message = "已扫码，请在手机确认"
                        flow.updated_at = _utc_now()
                    else:
                        flow.state = "waiting"
                        flow.message = "等待扫码"
                        flow.updated_at = _utc_now()
                return self._snapshot_locked(flow)
            except WebUIError:
                raise
            except Exception as error:
                if flow.state not in AUTH_TERMINAL_STATES:
                    flow.message = "二维码状态查询失败，请稍后重试"
                    flow.updated_at = _utc_now()
                raise WebUIError(
                    HTTPStatus.BAD_GATEWAY,
                    "二维码状态查询失败，请稍后重试",
                    "provider_unavailable",
                ) from error
            finally:
                if acquired:
                    self._network.release()

    def cancel_qr(self, auth_id: str) -> dict[str, Any]:
        flow = self._get_flow(auth_id)
        flow.cancel_event.set()
        with flow.lock:
            if flow.state not in AUTH_TERMINAL_STATES:
                self._finish_flow_locked(
                    flow,
                    "cancelled",
                    "二维码登录已取消",
                    code="qr_cancelled",
                )
            return self._snapshot_locked(flow)

    def qr_svg(self, auth_id: str) -> str:
        from qrcode import QRCode

        flow = self._get_flow(auth_id)
        with flow.lock:
            if self._expire_if_needed_locked(flow):
                raise WebUIError(
                    HTTPStatus.GONE,
                    flow.message,
                    flow.error_code or "qr_unavailable",
                )
            content = flow.qr_content
            if not content:
                raise WebUIError(HTTPStatus.GONE, "二维码不可用", "qr_unavailable")

        qr = QRCode(border=4, box_size=1)
        qr.add_data(content)
        qr.make(fit=True)
        matrix = qr.get_matrix()
        size = len(matrix)
        rectangles = "".join(
            f'<rect x="{x}" y="{y}" width="1" height="1"/>'
            for y, row in enumerate(matrix)
            for x, enabled in enumerate(row)
            if enabled
        )
        return (
            '<?xml version="1.0" encoding="UTF-8"?>'
            f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {size} {size}" '
            'shape-rendering="crispEdges">'
            f'<rect width="{size}" height="{size}" fill="#fff"/>'
            f'<g fill="#111">{rectangles}</g></svg>'
        )

    def _cleanup_loop(self) -> None:
        while not self._stop_event.wait(30.0):
            self._cleanup_once()

    def _cleanup_once(self) -> None:
        with self._lock:
            flows = list(self._flows.values())
        now = time.monotonic()
        removable: list[str] = []
        for flow in flows:
            if not flow.lock.acquire(blocking=False):
                continue
            try:
                self._expire_if_needed_locked(flow)
                if (
                    flow.terminal_monotonic is not None
                    and now - flow.terminal_monotonic >= self._terminal_ttl
                ):
                    removable.append(flow.auth_id)
            finally:
                flow.lock.release()
        if removable:
            with self._lock:
                for auth_id in removable:
                    flow = self._flows.get(auth_id)
                    if flow is not None and flow.terminal_monotonic is not None:
                        self._flows.pop(auth_id, None)

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            flows = list(self._flows.values())
        self._stop_event.set()
        self._cleaner.join(timeout=1.0)
        for flow in flows:
            flow.cancel_event.set()
            with flow.lock:
                if flow.state not in AUTH_TERMINAL_STATES:
                    self._finish_flow_locked(
                        flow,
                        "cancelled",
                        "登录服务已关闭",
                        code="auth_closed",
                    )


ACTIVE_JOB_STATES = frozenset({"queued", "starting", "running", "stopping"})
PROCESS_JOB_STATES = frozenset({"starting", "running", "stopping"})
TERMINAL_JOB_STATES = frozenset({"completed", "failed", "cancelled"})


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class JobRecord:
    """单次 CxKitty 运行记录。"""

    job_id: str
    run_id: str
    account: int
    account_name: str
    account_key: str
    course: str
    course_name: str | None
    state: str
    created_at: str
    command: list[str]
    progress_path: Path
    log_path: Path
    origin: str = "api"
    process: subprocess.Popen[str] | None = None
    pid: int | None = None
    started_at: str | None = None
    finished_at: str | None = None
    exit_code: int | None = None
    stop_requested: bool = False
    next_log_seq: int = 1
    lines: deque[tuple[int, str]] = field(default_factory=deque)

    @property
    def task_key(self) -> tuple[int, str]:
        return self.account, self.course


class JobManager:
    """带公平队列、并发限制和独立日志的多任务进程管理器。"""

    def __init__(
        self,
        max_lines: int = MAX_LOG_LINES,
        *,
        max_jobs: int = 8,
        max_per_account: int = 3,
        max_history: int = 200,
    ) -> None:
        self._lock = threading.RLock()
        self._jobs: dict[str, JobRecord] = {}
        self._active_by_key: dict[tuple[int, str], str] = {}
        self._queue: deque[str] = deque()
        self._legacy_job_id: str | None = None
        self._max_lines = max(1, int(max_lines))
        self._max_history = max(1, int(max_history))
        self._max_jobs = max(1, int(max_jobs))
        self._max_per_account = min(self._max_jobs, max(1, int(max_per_account)))

    def configure(self, max_jobs: int, max_per_account: int) -> None:
        with self._lock:
            self._max_jobs = max(1, int(max_jobs))
            self._max_per_account = min(
                self._max_jobs,
                max(1, int(max_per_account)),
            )
            self._schedule_locked()

    def limits(self) -> dict[str, int]:
        with self._lock:
            self._refresh_all_locked()
            return self._limits_locked()

    def _limits_locked(self) -> dict[str, int]:
        running = sum(1 for job in self._jobs.values() if job.state in PROCESS_JOB_STATES)
        return {
            "max_jobs": self._max_jobs,
            "max_per_account": self._max_per_account,
            "running": running,
            "queued": sum(1 for job in self._jobs.values() if job.state == "queued"),
        }

    def _append_line_locked(self, job: JobRecord, text: str) -> None:
        job.lines.append((job.next_log_seq, text))
        job.next_log_seq += 1
        while len(job.lines) > self._max_lines:
            job.lines.popleft()

    def _refresh_all_locked(self) -> None:
        finalized = False
        for job in list(self._jobs.values()):
            process = job.process
            if process is None or job.state not in PROCESS_JOB_STATES:
                continue
            return_code = process.poll()
            if return_code is not None:
                self._finalize_locked(job, process, return_code, schedule=False)
                finalized = True
        if finalized:
            self._schedule_locked()

    def _finalize_locked(
        self,
        job: JobRecord,
        process: subprocess.Popen[str],
        return_code: int,
        *,
        schedule: bool = True,
    ) -> None:
        if job.process is not process or job.state in TERMINAL_JOB_STATES:
            return
        job.exit_code = return_code
        job.finished_at = _utc_now()
        job.state = (
            "cancelled" if job.stop_requested else ("completed" if return_code == 0 else "failed")
        )
        if self._active_by_key.get(job.task_key) == job.job_id:
            self._active_by_key.pop(job.task_key, None)
        self._prune_locked()
        if schedule:
            self._schedule_locked()

    def _prune_locked(self) -> None:
        terminal = [job for job in self._jobs.values() if job.state in TERMINAL_JOB_STATES]
        overflow = len(terminal) - self._max_history
        if overflow <= 0:
            return
        terminal.sort(key=lambda item: item.finished_at or item.created_at)
        for job in terminal:
            if overflow <= 0:
                break
            if job.job_id == self._legacy_job_id:
                continue
            self._jobs.pop(job.job_id, None)
            overflow -= 1

    def _active_counts_locked(self) -> tuple[int, dict[int, int]]:
        total = 0
        per_account: dict[int, int] = {}
        for job in self._jobs.values():
            if job.state not in PROCESS_JOB_STATES:
                continue
            total += 1
            per_account[job.account] = per_account.get(job.account, 0) + 1
        return total, per_account

    def _schedule_locked(self) -> None:
        total, per_account = self._active_counts_locked()
        while self._queue and total < self._max_jobs:
            selected: JobRecord | None = None
            selected_id: str | None = None
            stale_ids: list[str] = []
            for job_id in self._queue:
                job = self._jobs.get(job_id)
                if job is None or job.state != "queued":
                    stale_ids.append(job_id)
                    continue
                if per_account.get(job.account, 0) >= self._max_per_account:
                    continue
                selected = job
                selected_id = job_id
                break
            for stale_id in stale_ids:
                try:
                    self._queue.remove(stale_id)
                except ValueError:
                    pass
            if selected is None:
                break
            if selected_id is not None:
                self._queue.remove(selected_id)

            if self._launch_locked(selected):
                total += 1
                per_account[selected.account] = per_account.get(selected.account, 0) + 1

    def _launch_locked(self, job: JobRecord) -> bool:
        job.state = "starting"
        env = {
            **os.environ,
            "PYTHONIOENCODING": "utf-8",
            "CXKITTY_JOB_ID": job.job_id,
            "CXKITTY_RUN_ID": job.run_id,
            "CXKITTY_PROGRESS_PATH": str(job.progress_path),
            "CXKITTY_ACCOUNT_INDEX": str(job.account),
            "CXKITTY_ACCOUNT_KEY": job.account_key,
        }
        process_options: dict[str, Any] = {
            "cwd": PROJECT_ROOT,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.STDOUT,
            "stdin": subprocess.DEVNULL,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "bufsize": 1,
            "env": env,
        }
        if os.name == "nt":
            process_options["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            process_options["start_new_session"] = True

        try:
            job.progress_path.parent.mkdir(parents=True, exist_ok=True)
            process = subprocess.Popen(job.command, **process_options)
        except OSError as error:
            job.state = "failed"
            job.exit_code = None
            job.finished_at = _utc_now()
            self._append_line_locked(job, f"启动任务失败: {error}")
            if self._active_by_key.get(job.task_key) == job.job_id:
                self._active_by_key.pop(job.task_key, None)
            return False

        job.process = process
        job.pid = process.pid
        job.started_at = _utc_now()
        job.state = "running"
        reader = threading.Thread(
            target=self._read_output,
            args=(job.job_id, process),
            name=f"cxkitty-job-{process.pid}",
            daemon=True,
        )
        reader.start()
        return True

    def _read_output(self, job_id: str, process: subprocess.Popen[str]) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            log_path = job.log_path if job is not None else None
        log_file = None
        try:
            if log_path is not None:
                log_path.parent.mkdir(parents=True, exist_ok=True)
                log_file = log_path.open("a", encoding="utf-8", buffering=1)
            if process.stdout is not None:
                for line in process.stdout:
                    text = line.rstrip("\r\n")
                    if log_file is not None:
                        log_file.write(text + "\n")
                    with self._lock:
                        job = self._jobs.get(job_id)
                        if job is not None and job.process is process:
                            self._append_line_locked(job, text)
        except OSError as error:
            with self._lock:
                job = self._jobs.get(job_id)
                if job is not None and job.process is process:
                    self._append_line_locked(job, f"读取任务输出失败: {error}")
        finally:
            if process.stdout is not None:
                process.stdout.close()
            if log_file is not None:
                log_file.close()

        return_code = process.wait()
        with self._lock:
            job = self._jobs.get(job_id)
            if job is not None:
                self._finalize_locked(job, process, return_code)

    def _snapshot_locked(self, job: JobRecord, *, include_lines: bool = False) -> dict[str, Any]:
        queue_position = None
        if job.state == "queued":
            try:
                queue_position = list(self._queue).index(job.job_id) + 1
            except ValueError:
                queue_position = None
        snapshot = {
            "job_id": job.job_id,
            "run_id": job.run_id,
            "account": job.account,
            "account_name": job.account_name,
            "course": job.course,
            "course_name": job.course_name,
            "state": job.state,
            "running": job.state in PROCESS_JOB_STATES,
            "pid": job.pid,
            "created_at": job.created_at,
            "started_at": job.started_at,
            "finished_at": job.finished_at,
            "exit_code": None if job.state in ACTIVE_JOB_STATES else job.exit_code,
            "command": list(job.command),
            "queue_position": queue_position,
        }
        if include_lines:
            snapshot["lines"] = [text for _sequence, text in job.lines]
        return snapshot

    def start_many(self, specs: list[dict[str, Any]], *, origin: str = "api") -> dict[str, Any]:
        with self._lock:
            self._refresh_all_locked()
            accepted_ids: list[str] = []
            rejected: list[dict[str, Any]] = []
            for index, spec in enumerate(specs):
                account = int(spec["account"])
                course = str(spec["course"]).strip()
                key = (account, course)
                existing_id = self._active_by_key.get(key)
                if existing_id is not None:
                    rejected.append(
                        {
                            "index": index,
                            "code": "duplicate_active",
                            "job_id": existing_id,
                            "message": "相同账号与课程已有活动任务",
                        }
                    )
                    continue

                job_id = uuid.uuid4().hex
                run_id = uuid.uuid4().hex
                job_root = LOGS_ROOT / "jobs" / job_id
                command = [sys.executable]
                if FROZEN:
                    command.append("--worker")
                else:
                    command.extend(["-u", "main.py"])
                command.extend(["-a", str(account), "-c", course])
                job = JobRecord(
                    job_id=job_id,
                    run_id=run_id,
                    account=account,
                    account_name=str(spec.get("account_name") or ""),
                    account_key=str(spec.get("account_key") or ""),
                    course=course,
                    course_name=(
                        str(spec["course_name"]).strip() if spec.get("course_name") else None
                    ),
                    state="queued",
                    created_at=_utc_now(),
                    command=command,
                    progress_path=job_root / "progress.json",
                    log_path=job_root / "stdout.log",
                    origin=origin,
                )
                self._jobs[job_id] = job
                self._active_by_key[key] = job_id
                self._queue.append(job_id)
                accepted_ids.append(job_id)

            self._schedule_locked()
            return {
                "accepted": [self._snapshot_locked(self._jobs[job_id]) for job_id in accepted_ids],
                "rejected": rejected,
                "limits": self._limits_locked(),
            }

    def start_legacy(
        self,
        account: int,
        course: str,
        *,
        account_name: str,
        account_key: str,
        course_name: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            self._refresh_all_locked()
            if self._legacy_job_id is not None:
                previous = self._jobs.get(self._legacy_job_id)
                if previous is not None and previous.state in ACTIVE_JOB_STATES:
                    raise WebUIError(HTTPStatus.CONFLICT, "已有兼容任务正在运行或排队")
            total, per_account = self._active_counts_locked()
            if total >= self._max_jobs or per_account.get(account, 0) >= self._max_per_account:
                raise WebUIError(HTTPStatus.TOO_MANY_REQUESTS, "任务并发已达上限")

            result = self.start_many(
                [
                    {
                        "account": account,
                        "account_name": account_name,
                        "account_key": account_key,
                        "course": course,
                        "course_name": course_name,
                    }
                ],
                origin="legacy",
            )
            if not result["accepted"]:
                message = result["rejected"][0]["message"] if result["rejected"] else "任务启动失败"
                raise WebUIError(HTTPStatus.CONFLICT, message)
            job_id = result["accepted"][0]["job_id"]
            job = self._jobs[job_id]
            if job.state == "failed" and job.started_at is None:
                message = job.lines[-1][1] if job.lines else "启动任务失败"
                raise WebUIError(HTTPStatus.INTERNAL_SERVER_ERROR, message)
            self._legacy_job_id = job_id
            return self._legacy_snapshot_locked(job)

    def list_snapshots(self) -> list[dict[str, Any]]:
        with self._lock:
            self._refresh_all_locked()
            jobs = sorted(self._jobs.values(), key=lambda item: item.created_at, reverse=True)
            return [self._snapshot_locked(job) for job in jobs]

    def get_snapshot(self, job_id: str, *, include_lines: bool = False) -> dict[str, Any]:
        with self._lock:
            self._refresh_all_locked()
            job = self._jobs.get(job_id)
            if job is None:
                raise WebUIError(HTTPStatus.NOT_FOUND, "任务不存在")
            snapshot = self._snapshot_locked(job, include_lines=include_lines)
            snapshot["progress_path"] = str(job.progress_path)
            return snapshot

    def get_progress_path(self, job_id: str) -> Path:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                raise WebUIError(HTTPStatus.NOT_FOUND, "任务不存在")
            return job.progress_path

    def logs(self, job_id: str, *, after: int = 0, limit: int = 200) -> dict[str, Any]:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                raise WebUIError(HTTPStatus.NOT_FOUND, "任务不存在")
            first_sequence = job.lines[0][0] if job.lines else job.next_log_seq
            cursor = min(after, job.next_log_seq - 1)
            available = [(seq, text) for seq, text in job.lines if seq > cursor]
            selected = available[:limit]
            return {
                "job_id": job_id,
                "from_seq": selected[0][0] if selected else max(cursor + 1, first_sequence),
                "next_seq": selected[-1][0] if selected else cursor,
                "truncated": after < first_sequence - 1,
                "lines": [{"seq": seq, "text": text} for seq, text in selected],
            }

    def _cancel_queued_locked(self, job: JobRecord) -> None:
        try:
            self._queue.remove(job.job_id)
        except ValueError:
            pass
        job.stop_requested = True
        job.state = "cancelled"
        job.finished_at = _utc_now()
        if self._active_by_key.get(job.task_key) == job.job_id:
            self._active_by_key.pop(job.task_key, None)

    def stop_job(self, job_id: str) -> dict[str, Any]:
        with self._lock:
            self._refresh_all_locked()
            job = self._jobs.get(job_id)
            if job is None:
                raise WebUIError(HTTPStatus.NOT_FOUND, "任务不存在")
            if job.state in TERMINAL_JOB_STATES:
                return self._snapshot_locked(job)
            if job.state == "stopping":
                return self._snapshot_locked(job)
            if job.state == "queued":
                self._cancel_queued_locked(job)
                self._schedule_locked()
                return self._snapshot_locked(job)
            process = job.process
            if process is None:
                raise WebUIError(HTTPStatus.CONFLICT, "任务尚未创建子进程")
            job.stop_requested = True
            job.state = "stopping"

        try:
            self._terminate_process_tree(process)
            try:
                return_code = process.wait(timeout=8)
            except subprocess.TimeoutExpired:
                self._kill_process_tree(process)
                return_code = process.wait(timeout=3)
        except (OSError, subprocess.TimeoutExpired) as error:
            with self._lock:
                current = self._jobs.get(job_id)
                if current is not None and current.process is process:
                    return_code = process.poll()
                    if return_code is None:
                        current.state = "running"
                        current.stop_requested = False
                    else:
                        self._finalize_locked(current, process, return_code)
            raise WebUIError(HTTPStatus.INTERNAL_SERVER_ERROR, f"停止任务失败: {error}") from error

        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                raise WebUIError(HTTPStatus.NOT_FOUND, "任务不存在")
            self._finalize_locked(job, process, return_code)
            return self._snapshot_locked(job)

    def stop_all(self) -> dict[str, Any]:
        with self._lock:
            self._refresh_all_locked()
            cancelled_queued: list[str] = []
            running_ids: list[str] = []
            for job in self._jobs.values():
                if job.state == "queued":
                    self._cancel_queued_locked(job)
                    cancelled_queued.append(job.job_id)
                elif job.state in PROCESS_JOB_STATES:
                    running_ids.append(job.job_id)

        stopped: list[str] = []
        failed: list[dict[str, str]] = []
        if running_ids:
            with concurrent.futures.ThreadPoolExecutor(
                max_workers=min(len(running_ids), self._max_jobs)
            ) as executor:
                futures = {executor.submit(self.stop_job, job_id): job_id for job_id in running_ids}
                for future in concurrent.futures.as_completed(futures):
                    job_id = futures[future]
                    try:
                        future.result()
                        stopped.append(job_id)
                    except Exception as error:
                        failed.append({"job_id": job_id, "message": str(error)})
        return {
            "stopped": stopped,
            "cancelled_queued": cancelled_queued,
            "failed": failed,
        }

    def _legacy_snapshot_locked(self, job: JobRecord | None) -> dict[str, Any]:
        if job is None:
            return {
                "running": False,
                "pid": None,
                "started_at": None,
                "exit_code": None,
                "command": None,
                "lines": [],
            }
        return {
            "running": job.state in PROCESS_JOB_STATES,
            "pid": job.pid,
            "started_at": job.started_at,
            "exit_code": None if job.state in ACTIVE_JOB_STATES else job.exit_code,
            "command": list(job.command),
            "lines": [text for _sequence, text in job.lines],
        }

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            self._refresh_all_locked()
            return self._legacy_snapshot_locked(self._jobs.get(self._legacy_job_id or ""))

    def progress_context(self) -> dict[str, Any]:
        with self._lock:
            self._refresh_all_locked()
            job = self._jobs.get(self._legacy_job_id or "")
            context = self._legacy_snapshot_locked(job)
            context["finished_at"] = job.finished_at if job is not None else None
            context["job_id"] = job.job_id if job is not None else None
            context["progress_path"] = str(job.progress_path) if job is not None else None
            return context

    def stop_legacy(self, *, ignore_missing: bool = False) -> dict[str, Any]:
        with self._lock:
            job_id = self._legacy_job_id
            job = self._jobs.get(job_id or "")
            if job is None or job.state not in ACTIVE_JOB_STATES:
                if ignore_missing:
                    return self._legacy_snapshot_locked(job)
                raise WebUIError(HTTPStatus.CONFLICT, "当前没有正在运行的兼容任务")
        self.stop_job(job_id)
        return self.snapshot()

    @staticmethod
    def _terminate_process_tree(process: subprocess.Popen[str]) -> None:
        if os.name == "nt":
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=8,
                    check=False,
                    creationflags=flags,
                )
            except (OSError, subprocess.TimeoutExpired):
                process.terminate()
            return

        try:
            os.killpg(os.getpgid(process.pid), signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            process.terminate()

    @staticmethod
    def _kill_process_tree(process: subprocess.Popen[str]) -> None:
        if os.name == "nt":
            process.kill()
            return
        try:
            os.killpg(os.getpgid(process.pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            process.kill()


CONFIG_STORE = ConfigStore(CONFIG_PATH)


def _concurrency_limits(config: dict[str, Any]) -> tuple[int, int]:
    section = config.get("concurrency")
    if not isinstance(section, dict):
        section = {}
    max_jobs = section.get("max_jobs", 8)
    max_per_account = section.get("max_per_account", 3)
    if type(max_jobs) is not int or max_jobs <= 0:
        max_jobs = 8
    if type(max_per_account) is not int or max_per_account <= 0:
        max_per_account = 3
    return max_jobs, min(max_jobs, max_per_account)


try:
    _initial_max_jobs, _initial_max_per_account = _concurrency_limits(CONFIG_STORE.read())
except WebUIError:
    _initial_max_jobs, _initial_max_per_account = 8, 3
JOB_MANAGER = JobManager(
    max_jobs=_initial_max_jobs,
    max_per_account=_initial_max_per_account,
)
AUTH_MANAGER = AuthManager()


def _empty_progress() -> dict[str, Any]:
    return {
        "detected": False,
        "running": False,
        "state": "idle",
        "source": "none",
        "pid": None,
        "last_update": None,
        "message": "暂未检测到运行记录",
        "selection": None,
        "batch": {"current": 0, "total": 0, "completed": 0, "failed": 0, "percent": 0},
        "course": {"name": None, "index": 0, "total": 0},
        "chapter": {"label": None, "name": None, "index": 0, "total": 0},
        "task": {
            "type": None,
            "title": None,
            "current": 0,
            "total": 0,
            "percent": 0,
            "unit": None,
        },
        "counters": {"videos": 0, "documents": 0, "questions": 0},
    }


def _as_int(value: Any, default: int = 0, *, minimum: int = 0) -> int:
    if isinstance(value, bool):
        return default
    try:
        result = int(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return max(minimum, result)


def _as_percent(value: Any, current: int = 0, total: int = 0) -> float:
    if value is None:
        value = (current / total * 100) if total > 0 else 0
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        result = 0.0
    if not math.isfinite(result):
        result = 0.0
    return round(min(100.0, max(0.0, result)), 1)


def _parse_datetime(value: Any) -> datetime | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        timestamp = float(value)
        if timestamp > 10_000_000_000:
            timestamp /= 1000
        try:
            return datetime.fromtimestamp(timestamp, timezone.utc).astimezone()
        except (OSError, OverflowError, ValueError):
            return None
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    try:
        if text.endswith("Z"):
            parsed = datetime.fromisoformat(text[:-1] + "+00:00")
        else:
            parsed = datetime.fromisoformat(text)
    except ValueError:
        try:
            parsed = datetime.strptime(text, "%Y-%m-%d %H:%M:%S,%f")
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.astimezone()
    return parsed


def _iso_datetime(value: Any, fallback: datetime | None = None) -> str | None:
    parsed = _parse_datetime(value) or fallback
    return parsed.isoformat(timespec="milliseconds") if parsed is not None else None


def _normalize_runtime_status(value: Any, modified_at: datetime) -> dict[str, Any] | None:
    """校验并补齐 runtime_status.json；结构不可识别时返回 None。"""
    if not isinstance(value, dict):
        return None
    raw_state = value.get("state", value.get("status"))
    if raw_state is None and isinstance(value.get("running"), bool):
        raw_state = "running" if value["running"] else "idle"
    if raw_state not in {"running", "completed", "failed", "idle", "interrupted"}:
        return None

    progress = _empty_progress()
    state = "failed" if raw_state == "interrupted" else str(raw_state)
    raw_pid = _as_int(value.get("pid"), minimum=1) if value.get("pid") is not None else 0
    raw_selection = value.get("selection")
    progress.update(
        {
            "detected": bool(value.get("detected", state != "idle")),
            "running": state == "running",
            "state": state,
            "source": "runtime_status",
            "pid": raw_pid or None,
            "last_update": _iso_datetime(
                value.get("last_update", value.get("updated_at")), modified_at
            ),
            "message": str(
                value.get("message") or ("任务已中断" if raw_state == "interrupted" else "已读取结构化运行状态")
            ),
            "selection": str(raw_selection) if raw_selection is not None else None,
        }
    )

    raw_batch = value.get("batch")
    if raw_batch is not None and not isinstance(raw_batch, dict):
        return None
    raw_batch = raw_batch or {}
    batch_current = _as_int(raw_batch.get("current"))
    batch_total = _as_int(raw_batch.get("total"))
    progress["batch"] = {
        "current": batch_current,
        "total": batch_total,
        "completed": _as_int(raw_batch.get("completed")),
        "failed": _as_int(raw_batch.get("failed")),
        "percent": _as_percent(raw_batch.get("percent"), batch_current, batch_total),
    }

    for key, string_fields in (
        ("course", ("name",)),
        ("chapter", ("label", "name")),
    ):
        raw_section = value.get(key)
        if raw_section is not None and not isinstance(raw_section, dict):
            return None
        raw_section = raw_section or {}
        section = progress[key]
        for field in string_fields:
            field_value = raw_section.get(field)
            section[field] = str(field_value) if field_value is not None else None
        section["index"] = _as_int(raw_section.get("index"))
        section["total"] = _as_int(raw_section.get("total"))

    raw_task = value.get("task")
    if raw_task is not None and not isinstance(raw_task, dict):
        return None
    raw_task = raw_task or {}
    task_current = _as_int(raw_task.get("current"))
    task_total = _as_int(raw_task.get("total"))
    progress["task"] = {
        "type": str(raw_task["type"]) if raw_task.get("type") is not None else None,
        "title": str(raw_task["title"]) if raw_task.get("title") is not None else None,
        "current": task_current,
        "total": task_total,
        "percent": _as_percent(raw_task.get("percent"), task_current, task_total),
        "unit": str(raw_task["unit"]) if raw_task.get("unit") is not None else None,
    }

    raw_counters = value.get("counters")
    if raw_counters is not None and not isinstance(raw_counters, dict):
        return None
    raw_counters = raw_counters or {}
    progress["counters"] = {
        key: _as_int(raw_counters.get(key)) for key in ("videos", "documents", "questions")
    }
    return progress


def _read_progress_file(path: Path) -> dict[str, Any] | None:
    try:
        stat = path.stat()
    except (FileNotFoundError, OSError):
        with _PROGRESS_CACHE_LOCK:
            _PROGRESS_CACHE.pop(path, None)
        return None

    signature = (stat.st_mtime_ns, stat.st_size)
    with _PROGRESS_CACHE_LOCK:
        cached = _PROGRESS_CACHE.get(path)
        if cached is not None and cached[:2] == signature:
            return cached[2]

    try:
        with path.open("r", encoding="utf-8") as file:
            value = json.load(file)
    except (FileNotFoundError, OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    modified_at = datetime.fromtimestamp(stat.st_mtime, timezone.utc).astimezone()
    progress = _normalize_runtime_status(value, modified_at)
    if progress is not None:
        with _PROGRESS_CACHE_LOCK:
            _PROGRESS_CACHE[path] = (signature[0], signature[1], progress)
            while len(_PROGRESS_CACHE) > PROGRESS_CACHE_MAX_ENTRIES:
                _PROGRESS_CACHE.pop(next(iter(_PROGRESS_CACHE)))
    return progress


def _read_runtime_progress() -> dict[str, Any] | None:
    return _read_progress_file(RUNTIME_STATUS_PATH)


def _read_log_tail(path: Path) -> str:
    with path.open("rb") as file:
        file.seek(0, os.SEEK_END)
        size = file.tell()
        start = max(0, size - MAX_PROGRESS_LOG_BYTES)
        file.seek(start)
        data = file.read()
    text = data.decode("utf-8", errors="replace")
    if start > 0:
        text = text.partition("\n")[2]
    return text


def _selection_from_command(command: Any) -> str | None:
    if not isinstance(command, list):
        return None
    try:
        index = command.index("-c")
        selection = command[index + 1]
    except (ValueError, IndexError):
        return None
    return str(selection)


def _selection_total(selection: str | None) -> int:
    if not selection:
        return 0
    total = 0
    for segment in selection.split(","):
        segment = segment.strip()
        range_match = re.search(r"(?<![#\d])(?P<start>\d+)-(?P<end>\d+)$", segment)
        if range_match:
            start = int(range_match.group("start"))
            end = int(range_match.group("end"))
            total += max(0, end - start + 1)
        elif segment:
            total += 1
    return total


def _job_only_progress(job: dict[str, Any]) -> dict[str, Any]:
    progress = _empty_progress()
    has_job = job.get("pid") is not None or job.get("started_at") is not None
    if not has_job:
        return progress
    running = bool(job.get("running"))
    exit_code = job.get("exit_code")
    state = "running" if running else ("completed" if exit_code == 0 else "failed")
    selection = _selection_from_command(job.get("command"))
    total = _selection_total(selection)
    progress.update(
        {
            "detected": True,
            "running": running,
            "state": state,
            "source": "job",
            "pid": job.get("pid"),
            "last_update": job.get("started_at"),
            "message": "任务已启动，等待运行日志" if running else "任务进程已结束",
            "selection": selection,
        }
    )
    progress["batch"]["total"] = total
    if not running and exit_code == 0:
        progress["batch"].update({"current": total, "completed": total, "percent": 100.0})
    elif not running and exit_code is not None:
        progress["batch"]["failed"] = 1
    progress["course"]["total"] = total
    return progress


def _parse_log_progress(path: Path, job: dict[str, Any]) -> dict[str, Any] | None:
    try:
        text = _read_log_tail(path)
    except OSError:
        return None
    start_marker = "-----*任务开始执行*-----"
    start_position = text.rfind(start_marker)
    segment = text[start_position:] if start_position >= 0 else text

    parsed_lines: list[tuple[datetime, str, str, str]] = []
    latest_timestamp: datetime | None = None
    for line in segment.splitlines():
        match = LOG_LINE_RE.match(line)
        if not match:
            continue
        timestamp = _parse_datetime(match.group("timestamp"))
        if timestamp is None:
            continue
        latest_timestamp = timestamp
        parsed_lines.append(
            (timestamp, match.group("component"), match.group("level"), match.group("message"))
        )

    recognized = start_position >= 0 or any(
        marker in segment
        for marker in (
            "获取课程章节成功",
            "获取章节任务节点卡片成功",
            "开始播放",
            "开始完成文档阅读",
        )
    )
    if not recognized or latest_timestamp is None:
        return None

    complete_marker = "-----*任务执行完毕, 程序退出*-----"
    failed_marker = "-----*程序运行异常退出*-----"
    exit_match = list(re.finditer(r"-----\*任务执行结束，退出码 (?P<code>\d+)\*-----", segment))
    terminated_completed = segment.rfind(complete_marker) >= 0
    terminated_failed = segment.rfind(failed_marker) >= 0 or bool(exit_match)

    now = datetime.now().astimezone()
    age_seconds = max(0.0, (now - latest_timestamp.astimezone()).total_seconds())
    if terminated_failed:
        state = "failed"
        running = False
        message = "任务异常结束"
    elif terminated_completed:
        state = "completed"
        running = False
        message = "任务执行完成"
    elif age_seconds <= RUNNING_LOG_MAX_AGE_SECONDS:
        state = "running"
        running = True
        message = "任务正在运行"
    else:
        state = "failed"
        running = False
        message = f"运行日志已超过 {RUNNING_LOG_MAX_AGE_SECONDS} 秒未更新"

    job_started = _parse_datetime(job.get("started_at"))
    job_finished = _parse_datetime(job.get("finished_at"))
    log_belongs_to_job = job_started is not None and latest_timestamp >= job_started.replace(
        microsecond=0
    )
    if log_belongs_to_job and job_finished is not None:
        log_belongs_to_job = latest_timestamp <= job_finished

    selection = _selection_from_command(job.get("command")) if log_belongs_to_job else None
    selection_count = _selection_total(selection)
    progress = _empty_progress()
    progress.update(
        {
            "detected": True,
            "running": running,
            "state": state,
            "source": "log",
            "pid": None,
            "last_update": latest_timestamp.isoformat(timespec="milliseconds"),
            "message": message,
            "selection": selection,
        }
    )

    course_names: list[str] = []
    chapter_keys: set[tuple[str | None, str, str]] = set()
    current_course: str | None = None
    chapter_total = 0
    batch_failed = 0
    videos = 0
    documents = 0
    questions = 0

    for _timestamp, component, level, log_message in parsed_lines:
        if course_match := COURSE_RE.search(log_message):
            current_course = course_match.group("name").strip()
            chapter_total = int(course_match.group("total"))
            if current_course not in course_names:
                course_names.append(current_course)
            progress["course"].update(
                {"name": current_course, "index": len(course_names), "total": selection_count}
            )
            progress["chapter"] = {
                "label": None,
                "name": None,
                "index": 0,
                "total": chapter_total,
            }
            progress["task"] = _empty_progress()["task"]

        if chapter_match := CHAPTER_RE.search(log_message):
            label = chapter_match.group("label").strip()
            name = chapter_match.group("name").strip()
            key = (current_course, label, name)
            chapter_keys.add(key)
            course_chapter_count = sum(1 for item in chapter_keys if item[0] == current_course)
            progress["chapter"].update(
                {
                    "label": label,
                    "name": name,
                    "index": course_chapter_count,
                    "total": chapter_total,
                }
            )
            progress["task"] = _empty_progress()["task"]

        if video_match := VIDEO_START_RE.search(log_message):
            duration = int(video_match.group("duration"))
            title = video_match.group("title").strip()
            progress["task"] = {
                "type": "video",
                "title": title,
                "current": 0,
                "total": duration,
                "percent": 0,
                "unit": "秒",
            }
            progress["message"] = f"正在播放视频《{title}》"
        elif video_report := VIDEO_REPORT_RE.search(log_message):
            current = int(video_report.group("current"))
            total = int(video_report.group("total"))
            if progress["task"]["type"] == "video":
                progress["task"].update(
                    {
                        "current": min(current, total),
                        "total": total,
                        "percent": _as_percent(None, current, total),
                    }
                )
        elif "播放完毕" in log_message and component == "MediaPlayResolver":
            videos += 1
            if progress["task"]["type"] == "video":
                progress["task"]["current"] = progress["task"]["total"]
                progress["task"]["percent"] = 100.0
        elif document_match := DOCUMENT_START_RE.search(log_message):
            title = document_match.group("title").strip()
            progress["task"] = {
                "type": "document",
                "title": title,
                "current": 0,
                "total": 1,
                "percent": 0,
                "unit": "个",
            }
            progress["message"] = f"正在完成文档《{title}》"
        elif "文档上报成功" in log_message:
            documents += 1
            if progress["task"]["type"] == "document":
                progress["task"].update({"current": 1, "percent": 100.0})
        elif "开始完成试题" in log_message:
            progress["task"] = {
                "type": "question",
                "title": log_message.partition("开始完成试题")[2].strip() or None,
                "current": 0,
                "total": 0,
                "percent": 0,
                "unit": "题",
            }
            progress["message"] = "正在处理试题"
        elif question_total_match := QUESTION_TOTAL_RE.search(log_message):
            if progress["task"]["type"] == "question":
                total = int(question_total_match.group("total"))
                progress["task"]["total"] = total
                progress["task"]["percent"] = _as_percent(None, progress["task"]["current"], total)
        elif log_message.startswith("提交成功 [") and component == "QuestionResolver":
            questions += 1
            if progress["task"]["type"] == "question":
                progress["task"]["current"] += 1
                progress["task"]["percent"] = _as_percent(
                    None, progress["task"]["current"], progress["task"]["total"]
                )

        if re.search(r"(?:批次 \d+|课程《.*?》|考试 #\d+)执行失败", log_message):
            batch_failed += 1
        elif "课程仍有" in log_message or "试题未完成" in log_message:
            batch_failed = max(batch_failed, 1)
        elif level == "ERROR" and "任务点自动接管执行异常" in log_message:
            batch_failed = max(batch_failed, 1)

    if selection_count > 0:
        current_batch = len(course_names)
        batch_total = selection_count
        if state == "completed":
            completed = max(0, batch_total - batch_failed)
            current_batch = batch_total
        else:
            completed = max(0, current_batch - 1 - batch_failed)
        within_course = 0.0
        if progress["chapter"]["total"] > 0:
            within_course = min(
                1.0,
                progress["chapter"]["index"] / progress["chapter"]["total"],
            )
        batch_percent = min(
            100.0,
            ((max(0, current_batch - 1) + within_course) / batch_total) * 100,
        )
        if state == "completed":
            batch_percent = 100.0
    else:
        # 外部旧任务没有结构化 selection，不能用日志里出现过的课程数
        # 冒充批次总量；此时只展示可靠的课程、章节与任务进度。
        current_batch = 0
        batch_total = 0
        completed = 0
        batch_percent = 0.0
        progress["course"]["index"] = None
    progress["batch"] = {
        "current": current_batch,
        "total": batch_total,
        "completed": completed,
        "failed": batch_failed,
        "percent": round(batch_percent, 1),
    }
    progress["course"]["total"] = batch_total
    progress["counters"] = {
        "videos": videos,
        "documents": documents,
        "questions": questions,
    }

    if log_belongs_to_job:
        progress["pid"] = job.get("pid")
        if job.get("running") and state not in {"completed", "failed"}:
            progress["running"] = True
            progress["state"] = "running"
        elif (
            not job.get("running")
            and job.get("exit_code") is not None
            and not (terminated_completed or terminated_failed)
        ):
            progress["running"] = False
            progress["state"] = "completed" if job.get("exit_code") == 0 else "failed"
    return progress


def _progress_for_job_snapshot(
    job: dict[str, Any],
    progress: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """将独立进度文件与真实子进程状态合并。"""
    if progress is None:
        progress = _job_only_progress(job)
    else:
        progress = dict(progress)

    state = str(job.get("state") or "idle")
    progress_was_running = bool(progress.get("running"))
    if state == "queued":
        progress.update(
            {
                "detected": True,
                "running": False,
                "state": "idle",
                "message": "任务正在排队",
            }
        )
    elif state in PROCESS_JOB_STATES:
        progress["detected"] = True
        progress["running"] = True
        progress["state"] = "running"
        if state == "starting":
            progress["message"] = "正在启动子进程"
        elif state == "stopping":
            progress["message"] = "任务正在停止"
    elif state in TERMINAL_JOB_STATES:
        progress["detected"] = True
        progress["running"] = False
        if state == "completed":
            progress["state"] = "completed"
            if not progress.get("message") or progress.get("message") == "已读取结构化运行状态":
                progress["message"] = "任务执行完成"
        elif state == "cancelled":
            progress["state"] = "failed"
            progress["message"] = "任务已取消"
        else:
            progress["state"] = "failed"
            if not progress.get("message") or progress_was_running:
                progress["message"] = "任务执行失败"

    progress["job_id"] = job.get("job_id")
    progress["run_id"] = job.get("run_id")
    progress["account"] = job.get("account")
    progress["account_name"] = job.get("account_name")
    progress["course_expression"] = job.get("course")
    progress["course_name"] = job.get("course_name")
    progress["pid"] = job.get("pid")
    if not progress.get("last_update"):
        progress["last_update"] = (
            job.get("finished_at") or job.get("started_at") or job.get("created_at")
        )
    return progress


def get_job_progress(job_id: str) -> dict[str, Any]:
    job = JOB_MANAGER.get_snapshot(job_id)
    progress = _read_progress_file(JOB_MANAGER.get_progress_path(job_id))
    return _progress_for_job_snapshot(job, progress)


def get_progress() -> dict[str, Any]:
    job = JOB_MANAGER.progress_context()
    job_id = job.get("job_id")
    if job_id:
        job_snapshot = JOB_MANAGER.get_snapshot(str(job_id))
        job_progress = _read_progress_file(JOB_MANAGER.get_progress_path(str(job_id)))
        if job_progress is not None:
            return _progress_for_job_snapshot(job_snapshot, job_progress)

        # 兼容尚未支持独立进度路径的旧子进程；只接受 PID 匹配的数据。
        runtime_progress = _read_runtime_progress()
        if runtime_progress is not None and runtime_progress.get("pid") == job.get("pid"):
            return _progress_for_job_snapshot(job_snapshot, runtime_progress)
    else:
        # 没有 WebUI 兼容任务时，保留外部命令行任务探测。
        runtime_progress = _read_runtime_progress()
        if runtime_progress is not None:
            return runtime_progress

    try:
        candidates = [path for path in LOGS_ROOT.glob("cxkitty_*.log") if path.is_file()]
        latest_log = max(candidates, key=lambda path: path.stat().st_mtime) if candidates else None
    except OSError:
        latest_log = None

    if latest_log is not None:
        log_progress = _parse_log_progress(latest_log, job)
        if log_progress is not None:
            job_started = _parse_datetime(job.get("started_at"))
            log_updated = _parse_datetime(log_progress.get("last_update"))
            if (
                job.get("running")
                and job_started is not None
                and (log_updated is None or log_updated < job_started.replace(microsecond=0))
            ):
                return _job_only_progress(job)
            return log_progress
    if job_id:
        return _progress_for_job_snapshot(job_snapshot)
    return _job_only_progress(job)


def _load_accounts() -> list[Any]:
    from utils import sessions_load

    try:
        return sessions_load()
    except (OSError, ValueError, KeyError, json.JSONDecodeError) as error:
        raise WebUIError(HTTPStatus.INTERNAL_SERVER_ERROR, f"读取账号会话失败: {error}") from error


def get_accounts() -> list[dict[str, Any]]:
    from utils import mask_phone

    accounts = _load_accounts()
    return [
        {
            "index": index,
            "name": account.name,
            "phone": mask_phone(account.phone),
            "puid": account.puid,
            "has_password": bool(account.passwd),
        }
        for index, account in enumerate(accounts)
    ]


def get_courses(account_index: int) -> list[dict[str, Any]]:
    from cxapi import ChaoXingAPI
    from utils import ck2dict

    accounts = _load_accounts()
    if account_index < 0 or account_index >= len(accounts):
        raise WebUIError(HTTPStatus.BAD_REQUEST, "账号序号超出范围")

    api = ChaoXingAPI()
    try:
        api.session.ck_load(ck2dict(accounts[account_index].ck))
        if not api.accinfo():
            raise WebUIError(HTTPStatus.UNAUTHORIZED, "账号会话已失效，请先重新登录")
        classes = api.fetch_classes()
        return [
            {"index": index, "id": item.course_id, "name": item.name}
            for index, item in enumerate(classes.classes)
        ]
    except WebUIError:
        raise
    except Exception as error:
        raise WebUIError(HTTPStatus.BAD_GATEWAY, f"拉取课程失败: {error}") from error
    finally:
        api.session.close()


def _prepare_job_specs(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list) or not value:
        raise WebUIError(HTTPStatus.BAD_REQUEST, "jobs 必须是非空数组")
    if len(value) > 100:
        raise WebUIError(HTTPStatus.BAD_REQUEST, "单次最多启动 100 个任务")

    accounts = _load_accounts()
    specs: list[dict[str, Any]] = []
    for index, item in enumerate(value):
        if not isinstance(item, dict):
            raise WebUIError(HTTPStatus.BAD_REQUEST, f"jobs[{index}] 必须是 JSON 对象")
        account = item.get("account")
        course = item.get("course")
        course_name = item.get("course_name")
        if type(account) is not int or account < 0 or account >= len(accounts):
            raise WebUIError(HTTPStatus.BAD_REQUEST, f"jobs[{index}].account 超出范围")
        if not isinstance(course, str) or not course.strip():
            raise WebUIError(HTTPStatus.BAD_REQUEST, f"jobs[{index}].course 必须是非空字符串")
        course = course.strip()
        if len(course) > 1024 or "\x00" in course:
            raise WebUIError(
                HTTPStatus.BAD_REQUEST,
                f"jobs[{index}].course 选择语句过长或包含非法字符",
            )
        if course_name is not None and (
            not isinstance(course_name, str) or len(course_name) > 512 or "\x00" in course_name
        ):
            raise WebUIError(HTTPStatus.BAD_REQUEST, f"jobs[{index}].course_name 无效")
        account_data = accounts[account]
        specs.append(
            {
                "account": account,
                "account_name": str(account_data.name),
                "account_key": str(account_data.puid),
                "course": course,
                "course_name": course_name.strip() if isinstance(course_name, str) else None,
            }
        )
    return specs


def _jobs_payload() -> dict[str, Any]:
    jobs = JOB_MANAGER.list_snapshots()
    summary = {state: 0 for state in (*ACTIVE_JOB_STATES, *TERMINAL_JOB_STATES)}
    for job in jobs:
        state = str(job["state"])
        summary[state] = summary.get(state, 0) + 1
        job["progress"] = get_job_progress(str(job["job_id"]))
    return {
        "jobs": jobs,
        "summary": summary,
        "limits": JOB_MANAGER.limits(),
    }


class WebUIRequestHandler(BaseHTTPRequestHandler):
    server_version = "CxKittyWebUI/1.0"

    def log_message(self, format: str, *args: Any) -> None:
        message = format % args
        message = re.sub(
            r"(/api/auth/qr/)[A-Za-z0-9_-]{32}",
            r"\1<redacted>",
            message,
        )
        sys.stderr.write(
            f"[{datetime.now().astimezone().isoformat(timespec='seconds')}] "
            f"{self.client_address[0]} {message}\n"
        )

    def _send_json(self, status: int, value: Any) -> None:
        payload = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(payload)

    def _send_error_json(self, status: int, message: str, code: str = "request_failed") -> None:
        self._send_json(status, {"error": message, "code": code})

    def _send_svg(self, status: int, value: str) -> None:
        payload = value.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "image/svg+xml; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(payload)

    def _require_loopback(self) -> None:
        try:
            is_loopback = ipaddress.ip_address(self.client_address[0]).is_loopback
        except ValueError:
            is_loopback = False
        if not is_loopback:
            raise WebUIError(
                HTTPStatus.FORBIDDEN,
                "登录接口仅允许本机访问",
                "auth_loopback_required",
            )

    def _read_json(self) -> Any:
        content_type = self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
        if content_type != "application/json":
            raise WebUIError(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "Content-Type 必须是 application/json")
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError as error:
            raise WebUIError(HTTPStatus.BAD_REQUEST, "Content-Length 无效") from error
        if length <= 0:
            raise WebUIError(HTTPStatus.BAD_REQUEST, "请求体不能为空")
        if length > MAX_BODY_SIZE:
            raise WebUIError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "请求体过大")
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise WebUIError(HTTPStatus.BAD_REQUEST, f"JSON 请求体无效: {error}") from error

    def _handle(self, callback) -> None:
        try:
            callback()
        except WebUIError as error:
            self._send_error_json(error.status, error.message, error.code)
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as error:
            traceback.print_exc()
            self._send_error_json(HTTPStatus.INTERNAL_SERVER_ERROR, f"服务器内部错误: {error}")

    def do_GET(self) -> None:
        self._handle(self._do_get)

    def _do_get(self) -> None:
        parsed = urlsplit(self.path)
        if parsed.path == "/api/health":
            self._send_json(HTTPStatus.OK, {"ok": True})
        elif parsed.path == "/api/config":
            self._send_json(HTTPStatus.OK, CONFIG_STORE.read())
        elif parsed.path == "/api/accounts":
            self._send_json(HTTPStatus.OK, get_accounts())
        elif parsed.path == "/api/courses":
            params = parse_qs(parsed.query)
            values = params.get("account", [])
            if len(values) != 1:
                raise WebUIError(HTTPStatus.BAD_REQUEST, "查询参数 account 必须且只能提供一次")
            try:
                account_index = int(values[0])
            except ValueError as error:
                raise WebUIError(HTTPStatus.BAD_REQUEST, "查询参数 account 必须是整数") from error
            self._send_json(HTTPStatus.OK, get_courses(account_index))
        elif parsed.path == "/api/job":
            self._send_json(HTTPStatus.OK, JOB_MANAGER.snapshot())
        elif parsed.path == "/api/progress":
            self._send_json(HTTPStatus.OK, get_progress())
        elif match := re.fullmatch(
            r"/api/auth/qr/(?P<auth_id>[A-Za-z0-9_-]{32})(?P<image>/image\.svg)?",
            parsed.path,
        ):
            self._require_loopback()
            auth_id = match.group("auth_id")
            if match.group("image"):
                self._send_svg(HTTPStatus.OK, AUTH_MANAGER.qr_svg(auth_id))
            else:
                self._send_json(HTTPStatus.OK, AUTH_MANAGER.poll_qr(auth_id))
        elif parsed.path == "/api/jobs":
            self._send_json(HTTPStatus.OK, _jobs_payload())
        elif match := re.fullmatch(
            r"/api/jobs/(?P<job_id>[0-9a-f]{32})(?:/(?P<resource>logs|progress))?",
            parsed.path,
        ):
            job_id = match.group("job_id")
            resource = match.group("resource")
            if resource == "logs":
                params = parse_qs(parsed.query)
                try:
                    after = int(params.get("after", ["0"])[0])
                    limit = int(params.get("limit", ["200"])[0])
                except ValueError as error:
                    raise WebUIError(
                        HTTPStatus.BAD_REQUEST,
                        "日志参数 after 和 limit 必须是整数",
                    ) from error
                if after < 0 or not 1 <= limit <= 1000:
                    raise WebUIError(
                        HTTPStatus.BAD_REQUEST,
                        "after 不能小于 0，limit 必须介于 1 和 1000",
                    )
                self._send_json(
                    HTTPStatus.OK,
                    JOB_MANAGER.logs(job_id, after=after, limit=limit),
                )
            elif resource == "progress":
                self._send_json(HTTPStatus.OK, get_job_progress(job_id))
            else:
                job = JOB_MANAGER.get_snapshot(job_id)
                job["progress"] = get_job_progress(job_id)
                self._send_json(HTTPStatus.OK, job)
        elif parsed.path.startswith("/api/"):
            self._send_error_json(HTTPStatus.NOT_FOUND, "API 不存在")
        else:
            self._serve_static(parsed.path)

    def do_PUT(self) -> None:
        self._handle(self._do_put)

    def _do_put(self) -> None:
        if urlsplit(self.path).path != "/api/config":
            raise WebUIError(HTTPStatus.NOT_FOUND, "API 不存在")
        value = CONFIG_STORE.write(self._read_json())
        max_jobs, max_per_account = _concurrency_limits(value)
        JOB_MANAGER.configure(max_jobs, max_per_account)
        self._send_json(HTTPStatus.OK, {"ok": True, "config": value})

    def do_POST(self) -> None:
        self._handle(self._do_post)

    def _do_post(self) -> None:
        path = urlsplit(self.path).path
        if path == "/api/auth/password":
            self._require_loopback()
            body = self._read_json()
            if not isinstance(body, dict):
                raise WebUIError(HTTPStatus.BAD_REQUEST, "请求体必须是 JSON 对象")
            phone = body.get("phone")
            password = body.get("password")
            remember_password = body.get("remember_password", False)
            if not isinstance(phone, str) or not 6 <= len(phone.strip()) <= 64:
                raise WebUIError(
                    HTTPStatus.BAD_REQUEST,
                    "phone 长度必须介于 6 和 64 个字符",
                    "phone_invalid",
                )
            if not isinstance(password, str) or not 1 <= len(password) <= 1024:
                raise WebUIError(
                    HTTPStatus.BAD_REQUEST,
                    "password 长度必须介于 1 和 1024 个字符",
                    "password_invalid",
                )
            if type(remember_password) is not bool:
                raise WebUIError(
                    HTTPStatus.BAD_REQUEST,
                    "remember_password 必须是布尔值",
                    "remember_password_invalid",
                )
            self._send_json(
                HTTPStatus.OK,
                AUTH_MANAGER.login_password(
                    phone.strip(),
                    password,
                    remember_password=remember_password,
                ),
            )
        elif path == "/api/auth/relogin":
            self._require_loopback()
            body = self._read_json()
            if not isinstance(body, dict):
                raise WebUIError(HTTPStatus.BAD_REQUEST, "请求体必须是 JSON 对象")
            account = body.get("account")
            password = body.get("password")
            remember_password = body.get("remember_password")
            if type(account) is not int:
                raise WebUIError(
                    HTTPStatus.BAD_REQUEST,
                    "account 必须是整数",
                    "account_invalid",
                )
            if password is not None and (
                not isinstance(password, str) or not 1 <= len(password) <= 1024
            ):
                raise WebUIError(
                    HTTPStatus.BAD_REQUEST,
                    "password 必须是非空字符串或 null",
                    "password_invalid",
                )
            if remember_password is not None and type(remember_password) is not bool:
                raise WebUIError(
                    HTTPStatus.BAD_REQUEST,
                    "remember_password 必须是布尔值",
                    "remember_password_invalid",
                )
            self._send_json(
                HTTPStatus.OK,
                AUTH_MANAGER.relogin(
                    account,
                    password,
                    remember_password=remember_password,
                ),
            )
        elif path == "/api/auth/qr":
            self._require_loopback()
            body = self._read_json()
            if not isinstance(body, dict):
                raise WebUIError(HTTPStatus.BAD_REQUEST, "请求体必须是 JSON 对象")
            self._send_json(HTTPStatus.CREATED, AUTH_MANAGER.create_qr())
        elif match := re.fullmatch(
            r"/api/auth/qr/(?P<auth_id>[A-Za-z0-9_-]{32})/cancel",
            path,
        ):
            self._require_loopback()
            content_length = self.headers.get("Content-Length")
            if content_length not in (None, "", "0"):
                self._read_json()
            self._send_json(
                HTTPStatus.OK,
                AUTH_MANAGER.cancel_qr(match.group("auth_id")),
            )
        elif path == "/api/job/start":
            body = self._read_json()
            if not isinstance(body, dict):
                raise WebUIError(HTTPStatus.BAD_REQUEST, "请求体必须是 JSON 对象")
            spec = _prepare_job_specs([body])[0]
            self._send_json(
                HTTPStatus.CREATED,
                JOB_MANAGER.start_legacy(
                    spec["account"],
                    spec["course"],
                    account_name=spec["account_name"],
                    account_key=spec["account_key"],
                    course_name=spec["course_name"],
                ),
            )
        elif path == "/api/job/stop":
            content_length = self.headers.get("Content-Length")
            if content_length not in (None, "", "0"):
                self._read_json()
            self._send_json(HTTPStatus.OK, JOB_MANAGER.stop_legacy())
        elif path == "/api/jobs/start":
            body = self._read_json()
            if not isinstance(body, dict):
                raise WebUIError(HTTPStatus.BAD_REQUEST, "请求体必须是 JSON 对象")
            specs = _prepare_job_specs(body.get("jobs"))
            self._send_json(
                HTTPStatus.ACCEPTED,
                JOB_MANAGER.start_many(specs),
            )
        elif path == "/api/jobs/stop-all":
            content_length = self.headers.get("Content-Length")
            if content_length not in (None, "", "0"):
                self._read_json()
            self._send_json(HTTPStatus.OK, JOB_MANAGER.stop_all())
        elif match := re.fullmatch(r"/api/jobs/(?P<job_id>[0-9a-f]{32})/stop", path):
            content_length = self.headers.get("Content-Length")
            if content_length not in (None, "", "0"):
                self._read_json()
            self._send_json(
                HTTPStatus.OK,
                JOB_MANAGER.stop_job(match.group("job_id")),
            )
        else:
            raise WebUIError(HTTPStatus.NOT_FOUND, "API 不存在")

    def _serve_static(self, request_path: str) -> None:
        relative = unquote(request_path).lstrip("/") or "index.html"
        if "\x00" in relative:
            raise WebUIError(HTTPStatus.BAD_REQUEST, "静态资源路径无效")
        candidate = (STATIC_ROOT / relative).resolve()
        try:
            candidate.relative_to(STATIC_ROOT)
        except ValueError as error:
            raise WebUIError(HTTPStatus.FORBIDDEN, "禁止访问静态目录之外的路径") from error
        if not candidate.is_file():
            raise WebUIError(HTTPStatus.NOT_FOUND, "静态资源不存在")
        try:
            payload = candidate.read_bytes()
        except OSError as error:
            raise WebUIError(HTTPStatus.INTERNAL_SERVER_ERROR, f"读取静态资源失败: {error}") from error
        content_type = mimetypes.guess_type(candidate.name)[0] or "application/octet-stream"
        if content_type.startswith("text/") or content_type in (
            "application/javascript",
            "application/json",
            "image/svg+xml",
        ):
            content_type += "; charset=utf-8"
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(payload)


class WebUIServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def serve(host: str = "127.0.0.1", port: int = 8765, *, open_browser: bool = False) -> None:
    server = WebUIServer((host, port), WebUIRequestHandler)
    url = f"http://{host}:{server.server_port}"
    print(f"CxKitty WebUI: {url}", flush=True)
    if open_browser:
        threading.Timer(0.5, webbrowser.open, args=(url,)).start()
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        AUTH_MANAGER.close()
        JOB_MANAGER.stop_all()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="CxKitty 本地 WebUI 后端")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址，默认 127.0.0.1")
    parser.add_argument("--port", type=int, default=8765, help="监听端口，默认 8765")
    parser.add_argument("--open", action="store_true", help="启动后自动打开浏览器")
    args = parser.parse_args()
    if not 0 <= args.port <= 65535:
        parser.error("--port 必须介于 0 和 65535 之间")
    return args


if __name__ == "__main__":
    arguments = parse_args()
    serve(arguments.host, arguments.port, open_browser=arguments.open)
