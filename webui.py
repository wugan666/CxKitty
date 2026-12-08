#!/usr/bin/env python3
"""CxKitty 本地 WebUI 后端。

仅使用 Python 标准库提供 HTTP/进程管理，使用项目已有的 PyYAML 读写配置。
默认只监听 127.0.0.1；监听其他地址时自动启用访问令牌。

每个课程任务是一个独立的 ``main.py --headless`` 子进程，拥有独立的日志与结构化进度文件
（``logs/jobs/<job_id>/``）。调度器按全局与单账号上限排队启动，任务记录落盘，WebUI 重启后
历史任务仍可查看。前端通过 SSE (``/api/events``) 获取实时任务列表。
"""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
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
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

import yaml

FROZEN = bool(getattr(sys, "frozen", False))
PROJECT_ROOT = Path(sys.executable).resolve().parent if FROZEN else Path(__file__).resolve().parent
BUNDLE_ROOT = Path(getattr(sys, "_MEIPASS", PROJECT_ROOT)).resolve()
STATIC_ROOT = (BUNDLE_ROOT / "webui").resolve()
CONFIG_PATH = PROJECT_ROOT / "config.yml"
LOGS_ROOT = PROJECT_ROOT / "logs"
JOBS_ROOT = LOGS_ROOT / "jobs"
CLI_RUNS_ROOT = LOGS_ROOT / "runtime" / "runs"
MAX_BODY_SIZE = 1024 * 1024
MAX_LOG_LINES = 3000
MAX_HISTORY = 200
CLI_RUN_MAX_AGE = 24 * 3600
CLI_RUN_STALE_SECONDS = 300
PROGRESS_CACHE_MAX_ENTRIES = 512
COURSE_CACHE_TTL = 120.0


class WebUIError(Exception):
    """可转换为 JSON HTTP 响应的业务异常。"""

    def __init__(self, status: int, message: str, code: str = "request_failed") -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.code = code


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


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
        for key, upper in (
            ("max_jobs", 64),
            ("max_per_account", 64),
            ("video_lanes", 8),
            ("light_lanes", 8),
            ("scan_workers", 16),
        ):
            if key in concurrency and (
                type(concurrency[key]) is not int or not 0 < concurrency[key] <= upper
            ):
                raise ValueError(f"配置项 concurrency.{key} 必须是 1~{upper} 的整数")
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
        puid: str,
        password: str | None,
        *,
        remember_password: bool | None,
    ) -> dict[str, Any]:
        from cxapi import ChaoXingAPI
        from utils import find_session

        found = find_session(puid)
        if found is None:
            raise WebUIError(HTTPStatus.NOT_FOUND, "账号不存在", "account_invalid")
        session = found[1]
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



# ====================================================================== 任务调度

ACTIVE_JOB_STATES = frozenset({"queued", "starting", "running", "stopping"})
PROCESS_JOB_STATES = frozenset({"starting", "running", "stopping"})
TERMINAL_JOB_STATES = frozenset({"completed", "failed", "cancelled", "interrupted"})
PERSISTED_FIELDS = (
    "job_id",
    "run_id",
    "puid",
    "account_name",
    "course",
    "course_name",
    "kind",
    "state",
    "created_at",
    "started_at",
    "finished_at",
    "exit_code",
    "pid",
)


@dataclass
class JobRecord:
    """单次 CxKitty 运行记录。"""

    job_id: str
    run_id: str
    puid: str
    account_name: str
    course: str
    course_name: str | None
    kind: str  # course / exam
    state: str
    created_at: str
    process: subprocess.Popen[str] | None = None
    pid: int | None = None
    started_at: str | None = None
    finished_at: str | None = None
    exit_code: int | None = None
    stop_requested: bool = False
    next_log_seq: int = 1
    lines: deque[tuple[int, str]] = field(default_factory=deque)
    history_loaded: bool = False

    @property
    def root(self) -> Path:
        return JOBS_ROOT / self.job_id

    @property
    def progress_path(self) -> Path:
        return self.root / "progress.json"

    @property
    def log_path(self) -> Path:
        return self.root / "stdout.log"

    @property
    def task_key(self) -> tuple[str, str]:
        return self.puid, self.course

    def command(self) -> list[str]:
        command = [sys.executable]
        command.extend(["--worker"] if FROZEN else ["-u", "main.py"])
        command.extend(["--headless", "--puid", self.puid, "-c", self.course])
        return command


class JobManager:
    """带公平队列、并发限制、独立日志和历史持久化的多任务进程管理器。"""

    def __init__(
        self,
        *,
        max_jobs: int = 8,
        max_per_account: int = 3,
        max_lines: int = MAX_LOG_LINES,
        max_history: int = MAX_HISTORY,
        jobs_root: Path | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._jobs: dict[str, JobRecord] = {}
        self._active_by_key: dict[tuple[str, str], str] = {}
        self._queue: deque[str] = deque()
        self._max_lines = max(1, int(max_lines))
        self._max_history = max(1, int(max_history))
        self._max_jobs = max(1, int(max_jobs))
        self._max_per_account = min(self._max_jobs, max(1, int(max_per_account)))
        self._jobs_root = jobs_root or JOBS_ROOT
        self.version = 0
        self.changed = threading.Condition(self._lock)

    # ------------------------------------------------------------ 基础

    def _touch_locked(self) -> None:
        self.version += 1
        self.changed.notify_all()

    def configure(self, max_jobs: int, max_per_account: int) -> None:
        with self._lock:
            self._max_jobs = max(1, int(max_jobs))
            self._max_per_account = min(self._max_jobs, max(1, int(max_per_account)))
            self._schedule_locked()
            self._touch_locked()

    def limits(self) -> dict[str, int]:
        with self._lock:
            return self._limits_locked()

    def _limits_locked(self) -> dict[str, int]:
        return {
            "max_jobs": self._max_jobs,
            "max_per_account": self._max_per_account,
            "running": sum(1 for job in self._jobs.values() if job.state in PROCESS_JOB_STATES),
            "queued": len(self._queue),
        }

    def _append_line_locked(self, job: JobRecord, text: str) -> None:
        job.lines.append((job.next_log_seq, text))
        job.next_log_seq += 1
        while len(job.lines) > self._max_lines:
            job.lines.popleft()

    # ------------------------------------------------------------ 持久化

    def _persist_locked(self, job: JobRecord) -> None:
        data = {key: getattr(job, key) for key in PERSISTED_FIELDS}
        try:
            job.root.mkdir(parents=True, exist_ok=True)
            temp = job.root / ".job.json.tmp"
            temp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            os.replace(temp, job.root / "job.json")
        except OSError:
            pass

    def load_history(self) -> int:
        """读取上次运行留下的任务记录；当时仍在运行的任务标记为中断。"""
        if not self._jobs_root.is_dir():
            return 0
        records: list[JobRecord] = []
        for path in self._jobs_root.glob("*/job.json"):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                job = JobRecord(**{key: data.get(key) for key in PERSISTED_FIELDS})
            except (OSError, ValueError, TypeError):
                continue
            if not re.fullmatch(r"[0-9a-f]{32}", str(job.job_id)) or path.parent.name != job.job_id:
                continue
            job.puid = str(job.puid)
            if job.state not in TERMINAL_JOB_STATES:
                job.state = "interrupted"
                job.finished_at = job.finished_at or _utc_now()
            records.append(job)
        records.sort(key=lambda item: item.created_at or "", reverse=True)
        with self._lock:
            for job in records[: self._max_history]:
                if job.job_id in self._jobs:
                    continue
                self._jobs[job.job_id] = job
                self._persist_locked(job)
            self._touch_locked()
        return len(records)

    def _load_log_history_locked(self, job: JobRecord) -> None:
        if job.history_loaded or job.lines:
            return
        job.history_loaded = True
        try:
            with job.log_path.open("rb") as file:
                file.seek(0, os.SEEK_END)
                size = file.tell()
                file.seek(max(0, size - 512 * 1024))
                text = file.read().decode("utf-8", errors="replace")
        except OSError:
            return
        for line in text.splitlines()[-self._max_lines :]:
            self._append_line_locked(job, line)

    # ------------------------------------------------------------ 生命周期

    def _finalize_locked(self, job: JobRecord, process: subprocess.Popen[str], return_code: int) -> None:
        if job.process is not process or job.state in TERMINAL_JOB_STATES:
            return
        job.exit_code = return_code
        job.finished_at = _utc_now()
        job.process = None
        if job.stop_requested:
            job.state = "cancelled"
        else:
            job.state = "completed" if return_code == 0 else "failed"
        if self._active_by_key.get(job.task_key) == job.job_id:
            self._active_by_key.pop(job.task_key, None)
        self._persist_locked(job)
        self._prune_locked()
        self._schedule_locked()
        self._touch_locked()

    def _prune_locked(self) -> None:
        terminal = [job for job in self._jobs.values() if job.state in TERMINAL_JOB_STATES]
        overflow = len(terminal) - self._max_history
        if overflow <= 0:
            return
        terminal.sort(key=lambda item: item.finished_at or item.created_at or "")
        for job in terminal[:overflow]:
            self._jobs.pop(job.job_id, None)

    def _active_counts_locked(self) -> tuple[int, dict[str, int]]:
        total = 0
        per_account: dict[str, int] = {}
        for job in self._jobs.values():
            if job.state in PROCESS_JOB_STATES:
                total += 1
                per_account[job.puid] = per_account.get(job.puid, 0) + 1
        return total, per_account

    def _schedule_locked(self) -> None:
        total, per_account = self._active_counts_locked()
        while self._queue and total < self._max_jobs:
            selected: JobRecord | None = None
            for job_id in list(self._queue):
                job = self._jobs.get(job_id)
                if job is None or job.state != "queued":
                    self._queue.remove(job_id)
                    continue
                if per_account.get(job.puid, 0) >= self._max_per_account:
                    continue
                selected = job
                break
            if selected is None:
                break
            self._queue.remove(selected.job_id)
            if self._launch_locked(selected):
                total += 1
                per_account[selected.puid] = per_account.get(selected.puid, 0) + 1

    def _launch_locked(self, job: JobRecord) -> bool:
        job.state = "starting"
        env = {
            **os.environ,
            "PYTHONIOENCODING": "utf-8",
            "PYTHONUNBUFFERED": "1",
            "CXKITTY_JOB_ID": job.job_id,
            "CXKITTY_RUN_ID": job.run_id,
            "CXKITTY_PROGRESS_PATH": str(job.progress_path),
            "CXKITTY_ACCOUNT_KEY": job.puid,
        }
        env.pop("CXKITTY_ACCOUNT_INDEX", None)
        options: dict[str, Any] = {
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
            options["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | getattr(
                subprocess, "CREATE_NO_WINDOW", 0
            )
        else:
            options["start_new_session"] = True

        try:
            job.root.mkdir(parents=True, exist_ok=True)
            process = subprocess.Popen(job.command(), **options)
        except OSError as error:
            job.state = "failed"
            job.finished_at = _utc_now()
            self._append_line_locked(job, f"启动任务失败: {error}")
            if self._active_by_key.get(job.task_key) == job.job_id:
                self._active_by_key.pop(job.task_key, None)
            self._persist_locked(job)
            return False

        job.process = process
        job.pid = process.pid
        job.started_at = _utc_now()
        job.state = "running"
        self._persist_locked(job)
        threading.Thread(
            target=self._read_output,
            args=(job.job_id, process),
            name=f"cxkitty-job-{process.pid}",
            daemon=True,
        ).start()
        return True

    def _read_output(self, job_id: str, process: subprocess.Popen[str]) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            log_path = job.log_path if job is not None else None
        log_file = None
        try:
            if log_path is not None:
                log_file = log_path.open("a", encoding="utf-8", buffering=1)
            if process.stdout is not None:
                for line in process.stdout:
                    text = line.rstrip("\r\n")
                    if log_file is not None:
                        log_file.write(text + "\n")
                    with self._lock:
                        job = self._jobs.get(job_id)
                        if job is not None:
                            self._append_line_locked(job, text)
        except (OSError, ValueError) as error:
            with self._lock:
                job = self._jobs.get(job_id)
                if job is not None:
                    self._append_line_locked(job, f"读取任务输出失败: {error}")
        finally:
            if process.stdout is not None:
                try:
                    process.stdout.close()
                except OSError:
                    pass
            if log_file is not None:
                log_file.close()

        return_code = process.wait()
        with self._lock:
            job = self._jobs.get(job_id)
            if job is not None:
                self._finalize_locked(job, process, return_code)

    # ------------------------------------------------------------ 查询

    def _snapshot_locked(self, job: JobRecord) -> dict[str, Any]:
        queue_position = None
        if job.state == "queued":
            try:
                queue_position = list(self._queue).index(job.job_id) + 1
            except ValueError:
                pass
        return {
            "job_id": job.job_id,
            "run_id": job.run_id,
            "puid": job.puid,
            "account_name": job.account_name,
            "course": job.course,
            "course_name": job.course_name,
            "kind": job.kind,
            "state": job.state,
            "active": job.state in ACTIVE_JOB_STATES,
            "pid": job.pid,
            "created_at": job.created_at,
            "started_at": job.started_at,
            "finished_at": job.finished_at,
            "exit_code": None if job.state in ACTIVE_JOB_STATES else job.exit_code,
            "queue_position": queue_position,
            "log_size": job.next_log_seq - 1,
        }

    def list_snapshots(self) -> list[dict[str, Any]]:
        with self._lock:
            jobs = sorted(self._jobs.values(), key=lambda item: item.created_at or "", reverse=True)
            return [self._snapshot_locked(job) for job in jobs]

    def get(self, job_id: str) -> JobRecord:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                raise WebUIError(HTTPStatus.NOT_FOUND, "任务不存在", "job_not_found")
            return job

    def get_snapshot(self, job_id: str) -> dict[str, Any]:
        with self._lock:
            return self._snapshot_locked(self.get(job_id))

    def logs(self, job_id: str, *, after: int = 0, limit: int = 500) -> dict[str, Any]:
        with self._lock:
            job = self.get(job_id)
            if job.state in TERMINAL_JOB_STATES:
                self._load_log_history_locked(job)
            first_sequence = job.lines[0][0] if job.lines else job.next_log_seq
            cursor = min(max(0, after), job.next_log_seq - 1)
            selected = [(seq, text) for seq, text in job.lines if seq > cursor][:limit]
            return {
                "job_id": job_id,
                "next_seq": selected[-1][0] if selected else cursor,
                "last_seq": job.next_log_seq - 1,
                "truncated": cursor < first_sequence - 1,
                "lines": [{"seq": seq, "text": text} for seq, text in selected],
            }

    # ------------------------------------------------------------ 操作

    def start_many(self, specs: list[dict[str, Any]]) -> dict[str, Any]:
        with self._lock:
            accepted: list[str] = []
            rejected: list[dict[str, Any]] = []
            for index, spec in enumerate(specs):
                key = (str(spec["puid"]), str(spec["course"]).strip())
                if existing := self._active_by_key.get(key):
                    rejected.append(
                        {
                            "index": index,
                            "code": "duplicate_active",
                            "job_id": existing,
                            "message": "该账号的这门课程已在运行或排队",
                        }
                    )
                    continue
                job = JobRecord(
                    job_id=uuid.uuid4().hex,
                    run_id=uuid.uuid4().hex,
                    puid=key[0],
                    account_name=str(spec.get("account_name") or ""),
                    course=key[1],
                    course_name=spec.get("course_name") or None,
                    kind="exam" if key[1].upper().startswith("EXAM") else "course",
                    state="queued",
                    created_at=_utc_now(),
                )
                self._jobs[job.job_id] = job
                self._active_by_key[key] = job.job_id
                self._queue.append(job.job_id)
                self._persist_locked(job)
                accepted.append(job.job_id)
            self._schedule_locked()
            self._prune_locked()
            self._touch_locked()
            return {
                "accepted": [self._snapshot_locked(self._jobs[job_id]) for job_id in accepted],
                "rejected": rejected,
                "limits": self._limits_locked(),
            }

    def retry(self, job_id: str) -> dict[str, Any]:
        with self._lock:
            job = self.get(job_id)
            if job.state in ACTIVE_JOB_STATES:
                raise WebUIError(HTTPStatus.CONFLICT, "任务仍在运行，无法重试", "job_active")
            spec = {
                "puid": job.puid,
                "account_name": job.account_name,
                "course": job.course,
                "course_name": job.course_name,
            }
        result = self.start_many([spec])
        if not result["accepted"]:
            raise WebUIError(HTTPStatus.CONFLICT, result["rejected"][0]["message"], "duplicate_active")
        return result["accepted"][0]

    def clear_history(self) -> dict[str, Any]:
        with self._lock:
            removed = [job_id for job_id, job in self._jobs.items() if job.state in TERMINAL_JOB_STATES]
            for job_id in removed:
                job = self._jobs.pop(job_id)
                try:
                    (job.root / "job.json").unlink(missing_ok=True)
                except OSError:
                    pass
            self._touch_locked()
            return {"removed": len(removed)}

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
        self._persist_locked(job)

    def stop_job(self, job_id: str) -> dict[str, Any]:
        with self._lock:
            job = self.get(job_id)
            if job.state in TERMINAL_JOB_STATES or job.state == "stopping":
                return self._snapshot_locked(job)
            if job.state == "queued":
                self._cancel_queued_locked(job)
                self._schedule_locked()
                self._touch_locked()
                return self._snapshot_locked(job)
            process = job.process
            if process is None:
                raise WebUIError(HTTPStatus.CONFLICT, "任务尚未创建子进程")
            job.stop_requested = True
            job.state = "stopping"
            self._touch_locked()

        try:
            self._terminate_process_tree(process)
            try:
                return_code = process.wait(timeout=8)
            except subprocess.TimeoutExpired:
                self._kill_process_tree(process)
                return_code = process.wait(timeout=3)
        except (OSError, subprocess.TimeoutExpired) as error:
            with self._lock:
                if job.process is process and process.poll() is None:
                    job.state = "running"
                    job.stop_requested = False
                    self._touch_locked()
            raise WebUIError(HTTPStatus.INTERNAL_SERVER_ERROR, f"停止任务失败: {error}") from error

        with self._lock:
            self._finalize_locked(job, process, return_code)
            return self._snapshot_locked(job)

    def stop_all(self) -> dict[str, Any]:
        with self._lock:
            cancelled: list[str] = []
            running: list[str] = []
            for job in self._jobs.values():
                if job.state == "queued":
                    self._cancel_queued_locked(job)
                    cancelled.append(job.job_id)
                elif job.state in PROCESS_JOB_STATES:
                    running.append(job.job_id)
            self._touch_locked()

        stopped: list[str] = []
        failed: list[dict[str, str]] = []
        if running:
            with concurrent.futures.ThreadPoolExecutor(max_workers=min(len(running), 16)) as executor:
                futures = {executor.submit(self.stop_job, job_id): job_id for job_id in running}
                for future in concurrent.futures.as_completed(futures):
                    try:
                        future.result()
                        stopped.append(futures[future])
                    except Exception as error:  # noqa: BLE001
                        failed.append({"job_id": futures[future], "message": str(error)})
        return {"stopped": stopped, "cancelled_queued": cancelled, "failed": failed}

    @staticmethod
    def _terminate_process_tree(process: subprocess.Popen[str]) -> None:
        if os.name == "nt":
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=8,
                    check=False,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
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


# ====================================================================== 进度

_PROGRESS_CACHE_LOCK = threading.Lock()
_PROGRESS_CACHE: dict[Path, tuple[int, int, dict[str, Any]]] = {}


def _read_json_cached(path: Path) -> dict[str, Any] | None:
    """按 (mtime, size) 缓存读取进度 JSON；文件未变化时只做一次 stat。"""
    try:
        stat = path.stat()
    except OSError:
        with _PROGRESS_CACHE_LOCK:
            _PROGRESS_CACHE.pop(path, None)
        return None
    signature = (stat.st_mtime_ns, stat.st_size)
    with _PROGRESS_CACHE_LOCK:
        cached = _PROGRESS_CACHE.get(path)
        if cached is not None and cached[:2] == signature:
            return cached[2]
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(value, dict):
        return None
    with _PROGRESS_CACHE_LOCK:
        _PROGRESS_CACHE[path] = (signature[0], signature[1], value)
        while len(_PROGRESS_CACHE) > PROGRESS_CACHE_MAX_ENTRIES:
            _PROGRESS_CACHE.pop(next(iter(_PROGRESS_CACHE)))
    return value


def _as_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    try:
        return max(0, int(value))
    except (TypeError, ValueError, OverflowError):
        return default


def _as_percent(value: Any) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return round(min(100.0, max(0.0, result)), 1) if math.isfinite(result) else 0.0


def normalize_progress(raw: dict[str, Any] | None) -> dict[str, Any]:
    """把子进程写出的进度 (v2/v3) 规整成前端使用的结构。"""
    raw = raw or {}

    def section(name: str) -> dict[str, Any]:
        value = raw.get(name)
        return value if isinstance(value, dict) else {}

    batch, course, chapter, chapters = section("batch"), section("course"), section("chapter"), section("chapters")
    task, counters = section("task"), section("counters")
    active_raw = raw.get("active_tasks")
    if isinstance(active_raw, dict):
        active_iter = list(active_raw.values())
    elif task.get("type"):
        active_iter = [{**task, "id": "task"}]
    else:
        active_iter = []
    active_tasks = [
        {
            "id": str(item.get("id") or index),
            "type": str(item.get("type") or ""),
            "title": str(item.get("title") or ""),
            "chapter": str(item.get("chapter") or ""),
            "current": _as_int(item.get("current")),
            "total": _as_int(item.get("total")),
            "percent": _as_percent(item.get("percent")),
            "unit": str(item.get("unit") or ""),
            "message": str(item.get("message") or ""),
        }
        for index, item in enumerate(active_iter)
        if isinstance(item, dict)
    ]
    chapter_total = _as_int(chapters.get("total")) or _as_int(chapter.get("total"))
    chapter_finished = _as_int(chapters.get("finished"))
    if not chapters and chapter_total:
        chapter_finished = max(0, _as_int(chapter.get("index")) - 1)
    return {
        "available": bool(raw),
        "state": str(raw.get("raw_state") or raw.get("state") or "idle"),
        "message": str(raw.get("message") or ""),
        "last_update": raw.get("last_update") or None,
        "started_at": raw.get("started_at") or None,
        "batch": {
            "current": _as_int(batch.get("current")),
            "total": _as_int(batch.get("total")),
            "completed": _as_int(batch.get("completed")),
            "failed": _as_int(batch.get("failed")),
        },
        "course": {
            "name": str(course.get("name") or ""),
            "index": _as_int(course.get("index")),
            "total": _as_int(course.get("total")),
        },
        "chapters": {
            "total": chapter_total,
            "finished": min(chapter_total, chapter_finished) if chapter_total else chapter_finished,
            "pending": _as_int(chapters.get("pending")),
            "current": f"{chapter.get('label') or ''} {chapter.get('name') or ''}".strip(),
        },
        "active_tasks": active_tasks,
        "counters": {
            key: _as_int(counters.get(key)) for key in ("videos", "documents", "questions", "failed_tasks")
        },
    }


def overall_percent(state: str, progress: dict[str, Any]) -> float:
    """课程整体进度 = (已完成章节 + 活动任务的部分进度) / 含任务点的章节数。"""
    if state == "completed":
        return 100.0
    chapters = progress["chapters"]
    finished, pending = chapters["finished"], chapters["pending"]
    required = finished + pending
    if required <= 0:
        return 0.0
    partial = min(float(pending), sum(task["percent"] for task in progress["active_tasks"]) / 100.0)
    return round(min(99.9, (finished + partial) / required * 100), 1)


def job_with_progress(snapshot: dict[str, Any]) -> dict[str, Any]:
    raw = _read_json_cached(JOBS_ROOT / snapshot["job_id"] / "progress.json")
    progress = normalize_progress(raw)
    snapshot["progress"] = progress
    snapshot["display_name"] = snapshot.get("course_name") or progress["course"]["name"] or snapshot["course"]
    if not snapshot.get("account_name") and raw:
        snapshot["account_name"] = str(raw.get("account_name") or "")
    snapshot["percent"] = overall_percent(snapshot["state"], progress)
    return snapshot


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        ctypes.windll.kernel32.CloseHandle(handle)
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def list_cli_runs() -> list[dict[str, Any]]:
    """命令行直接运行（非 WebUI 托管）的任务，只读展示。"""
    if not CLI_RUNS_ROOT.is_dir():
        return []
    now = time.time()
    runs: list[dict[str, Any]] = []
    try:
        paths = [path for path in CLI_RUNS_ROOT.glob("*.json") if now - path.stat().st_mtime < CLI_RUN_MAX_AGE]
    except OSError:
        return []
    for path in sorted(paths, key=lambda item: item.stat().st_mtime, reverse=True)[:20]:
        raw = _read_json_cached(path)
        if not raw or raw.get("managed"):
            continue
        state = str(raw.get("raw_state") or raw.get("state") or "idle")
        if state == "running" and (
            not _pid_alive(_as_int(raw.get("pid"))) or now - path.stat().st_mtime > CLI_RUN_STALE_SECONDS
        ):
            state = "interrupted"
        progress = normalize_progress(raw)
        runs.append(
            {
                "run_id": str(raw.get("run_id") or path.stem),
                "pid": raw.get("pid"),
                "state": state,
                "active": state == "running",
                "account_name": str(raw.get("account_name") or ""),
                "course": str(raw.get("selection") or ""),
                "display_name": progress["course"]["name"] or str(raw.get("selection") or "命令行任务"),
                "started_at": raw.get("started_at"),
                "finished_at": raw.get("finished_at"),
                "progress": progress,
                "percent": overall_percent(state, progress),
            }
        )
    return runs


# ====================================================================== 账号与课程

CONFIG_STORE = ConfigStore(CONFIG_PATH)


def _concurrency_limits(config: dict[str, Any]) -> tuple[int, int]:
    section = config.get("concurrency")
    section = section if isinstance(section, dict) else {}
    max_jobs = section.get("max_jobs", 8)
    max_per_account = section.get("max_per_account", 3)
    if type(max_jobs) is not int or max_jobs <= 0:
        max_jobs = 8
    if type(max_per_account) is not int or max_per_account <= 0:
        max_per_account = 3
    return max_jobs, min(max_jobs, max_per_account)


try:
    _initial_limits = _concurrency_limits(CONFIG_STORE.read())
except WebUIError:
    _initial_limits = (8, 3)
JOB_MANAGER = JobManager(max_jobs=_initial_limits[0], max_per_account=_initial_limits[1])
AUTH_MANAGER = AuthManager()
_COURSE_CACHE: dict[str, tuple[float, list[dict[str, Any]]]] = {}
_COURSE_CACHE_LOCK = threading.Lock()


def _load_accounts() -> list[Any]:
    from utils import sessions_load

    try:
        return sessions_load()
    except (OSError, ValueError, KeyError) as error:
        raise WebUIError(HTTPStatus.INTERNAL_SERVER_ERROR, f"读取账号会话失败: {error}") from error


def _find_account(puid: Any) -> Any:
    for account in _load_accounts():
        if str(account.puid) == str(puid):
            return account
    raise WebUIError(HTTPStatus.NOT_FOUND, "账号不存在或已删除", "account_not_found")


def get_accounts() -> list[dict[str, Any]]:
    from utils import mask_name, mask_phone

    jobs = JOB_MANAGER.list_snapshots()
    result = []
    for index, account in enumerate(_load_accounts()):
        puid = str(account.puid)
        mine = [job for job in jobs if job["puid"] == puid]
        result.append(
            {
                "index": index,
                "puid": puid,
                "name": mask_name(str(account.name or "")),
                "phone": mask_phone(str(account.phone)),
                "has_password": bool(account.passwd),
                "running": sum(1 for job in mine if job["state"] in PROCESS_JOB_STATES),
                "queued": sum(1 for job in mine if job["state"] == "queued"),
            }
        )
    return result


def _open_api(account: Any):
    from cxapi import ChaoXingAPI
    from utils import ck2dict

    api = ChaoXingAPI()
    api.session.ck_load(ck2dict(account.ck))
    if not api.accinfo():
        api.session.close()
        raise WebUIError(HTTPStatus.UNAUTHORIZED, "账号会话已失效，请重新登录", "session_expired")
    return api


def get_courses(puid: str, *, refresh: bool = False) -> list[dict[str, Any]]:
    with _COURSE_CACHE_LOCK:
        cached = _COURSE_CACHE.get(puid)
        if cached and not refresh and time.monotonic() - cached[0] < COURSE_CACHE_TTL:
            return cached[1]
    account = _find_account(puid)
    api = _open_api(account)
    try:
        classes = api.fetch_classes().classes
    except WebUIError:
        raise
    except Exception as error:  # noqa: BLE001
        raise WebUIError(HTTPStatus.BAD_GATEWAY, f"拉取课程失败: {error}") from error
    finally:
        api.session.close()
    id_counts: dict[int, int] = {}
    for item in classes:
        id_counts[item.course_id] = id_counts.get(item.course_id, 0) + 1
    courses = []
    for index, item in enumerate(classes):
        # 优先用课程 id 选择（课程顺序变化也不会选错），id 重复时退回序号
        selector = f"#{item.course_id}" if id_counts[item.course_id] == 1 else str(index)
        courses.append(
            {
                "index": index,
                "id": item.course_id,
                "class_id": item.class_id,
                "name": item.name,
                "teacher": item.teacher_name,
                "state": item.state.name,
                "selector": selector,
            }
        )
    with _COURSE_CACHE_LOCK:
        _COURSE_CACHE[puid] = (time.monotonic(), courses)
    return courses


def get_exams(puid: str, course_index: int) -> list[dict[str, Any]]:
    courses = get_courses(puid)
    if not 0 <= course_index < len(courses):
        raise WebUIError(HTTPStatus.BAD_REQUEST, "课程序号超出范围")
    course = courses[course_index]
    account = _find_account(puid)
    api = _open_api(account)
    try:
        classes = api.fetch_classes()
        index = next(
            (i for i, item in enumerate(classes.classes) if item.class_id == course["class_id"]),
            None,
        )
        if index is None:
            raise WebUIError(HTTPStatus.CONFLICT, "课程列表已变化，请刷新课程")
        exams = classes.get_exam_by_index(index)
    except WebUIError:
        raise
    except Exception as error:  # noqa: BLE001
        raise WebUIError(HTTPStatus.BAD_GATEWAY, f"拉取考试失败: {error}") from error
    finally:
        api.session.close()
    return [
        {
            "exam_id": exam.exam_id,
            "name": exam.name,
            "status": exam.status.value,
            "expire_time": exam.expire_time,
            "selector": f"EXAM(#{exam.exam_id})|{course['selector']}",
        }
        for exam in exams
    ]


def _prepare_job_specs(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list) or not value:
        raise WebUIError(HTTPStatus.BAD_REQUEST, "jobs 必须是非空数组")
    if len(value) > 100:
        raise WebUIError(HTTPStatus.BAD_REQUEST, "单次最多启动 100 个任务")
    accounts = {str(account.puid): account for account in _load_accounts()}
    specs: list[dict[str, Any]] = []
    for index, item in enumerate(value):
        if not isinstance(item, dict):
            raise WebUIError(HTTPStatus.BAD_REQUEST, f"jobs[{index}] 必须是 JSON 对象")
        puid = str(item.get("puid") or "")
        course = item.get("course")
        course_name = item.get("course_name")
        if puid not in accounts:
            raise WebUIError(HTTPStatus.BAD_REQUEST, f"jobs[{index}].puid 对应的账号不存在")
        if not isinstance(course, str) or not course.strip():
            raise WebUIError(HTTPStatus.BAD_REQUEST, f"jobs[{index}].course 必须是非空字符串")
        course = course.strip()
        if len(course) > 1024 or "\x00" in course or course.startswith("-"):
            raise WebUIError(HTTPStatus.BAD_REQUEST, f"jobs[{index}].course 选择语句无效")
        if course_name is not None and (
            not isinstance(course_name, str) or len(course_name) > 512 or "\x00" in course_name
        ):
            raise WebUIError(HTTPStatus.BAD_REQUEST, f"jobs[{index}].course_name 无效")
        specs.append(
            {
                "puid": puid,
                "account_name": str(accounts[puid].name or ""),
                "course": course,
                "course_name": course_name.strip() if isinstance(course_name, str) else None,
            }
        )
    return specs


def jobs_payload() -> dict[str, Any]:
    from utils import mask_name

    jobs = [job_with_progress(job) for job in JOB_MANAGER.list_snapshots()]
    for job in jobs:
        job["account_name"] = mask_name(job.get("account_name") or "")
    summary = {state: 0 for state in (*ACTIVE_JOB_STATES, *TERMINAL_JOB_STATES)}
    for job in jobs:
        summary[job["state"]] = summary.get(job["state"], 0) + 1
    cli_runs = list_cli_runs()
    for run in cli_runs:
        run["account_name"] = mask_name(run.get("account_name") or "")
    return {
        "jobs": jobs,
        "cli_runs": cli_runs,
        "summary": summary,
        "limits": JOB_MANAGER.limits(),
        "counters": {
            key: sum(job["progress"]["counters"][key] for job in jobs if job["state"] in ACTIVE_JOB_STATES)
            for key in ("videos", "documents", "questions")
        },
    }


# ====================================================================== HTTP

ACCESS_TOKEN: str | None = None
ALLOWED_HOSTS: set[str] = set()


class WebUIRequestHandler(BaseHTTPRequestHandler):
    server_version = "CxKittyWebUI/2.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        message = format % args
        if "/api/events" in message or "/logs?" in message or "GET /api/jobs " in message:
            return  # 轮询类请求不刷屏
        message = re.sub(r"(/api/auth/qr/)[A-Za-z0-9_-]{32}", r"\1<redacted>", message)
        message = re.sub(r"(token=)[^&\s]+", r"\1<redacted>", message)
        sys.stderr.write(
            f"[{datetime.now().astimezone().isoformat(timespec='seconds')}] "
            f"{self.client_address[0]} {message}\n"
        )

    # ------------------------------------------------------------ 响应

    def _send_bytes(self, status: int, payload: bytes, content_type: str, *, cache: str = "no-store") -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", cache)
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(payload)

    def _send_json(self, status: int, value: Any) -> None:
        payload = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self._send_bytes(status, payload, "application/json; charset=utf-8")

    def _send_error_json(self, status: int, message: str, code: str = "request_failed") -> None:
        self._send_json(status, {"error": message, "code": code})

    # ------------------------------------------------------------ 安全

    def _is_loopback(self) -> bool:
        try:
            return ipaddress.ip_address(self.client_address[0]).is_loopback
        except ValueError:
            return False

    def _check_access(self, path: str) -> None:
        # 防 DNS rebinding：只接受本机或显式监听的主机名
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]").lower()
        if ALLOWED_HOSTS and host not in ALLOWED_HOSTS:
            raise WebUIError(HTTPStatus.FORBIDDEN, "Host 不被允许", "host_forbidden")
        if ACCESS_TOKEN is None or self._is_loopback():
            return
        query_token = parse_qs(urlsplit(self.path).query).get("token", [""])[0]
        cookie = self.headers.get("Cookie") or ""
        cookie_token = next(
            (part.split("=", 1)[1] for part in cookie.split(";") if part.strip().startswith("cxk_token=")),
            "",
        )
        header_token = self.headers.get("X-CxKitty-Token") or ""
        for candidate in (header_token, cookie_token, query_token):
            if candidate and secrets.compare_digest(candidate.strip(), ACCESS_TOKEN):
                self._token_ok_via_query = candidate == query_token and not cookie_token
                return
        if path.startswith("/api/"):
            raise WebUIError(HTTPStatus.UNAUTHORIZED, "需要访问令牌", "token_required")
        raise WebUIError(HTTPStatus.UNAUTHORIZED, "需要访问令牌：请使用启动时输出的完整链接访问", "token_required")

    def _require_loopback(self) -> None:
        if ACCESS_TOKEN is None and not self._is_loopback():
            raise WebUIError(HTTPStatus.FORBIDDEN, "登录接口仅允许本机访问", "auth_loopback_required")

    def _read_json(self, *, optional: bool = False) -> Any:
        raw_length = self.headers.get("Content-Length")
        if optional and raw_length in (None, "", "0"):
            return {}
        content_type = self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
        if content_type != "application/json":
            raise WebUIError(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "Content-Type 必须是 application/json")
        try:
            length = int(raw_length or "")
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

    def _read_object(self, *, optional: bool = False) -> dict[str, Any]:
        body = self._read_json(optional=optional)
        if not isinstance(body, dict):
            raise WebUIError(HTTPStatus.BAD_REQUEST, "请求体必须是 JSON 对象")
        return body

    def _handle(self, callback) -> None:
        self._token_ok_via_query = False
        try:
            self._check_access(urlsplit(self.path).path)
            callback()
        except WebUIError as error:
            self.close_connection = True  # 请求体可能尚未读取，避免污染 keep-alive 连接
            self._send_error_json(error.status, error.message, error.code)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self.close_connection = True
        except Exception as error:  # noqa: BLE001
            traceback.print_exc()
            self._send_error_json(HTTPStatus.INTERNAL_SERVER_ERROR, f"服务器内部错误: {error}")

    def do_GET(self) -> None:
        self._handle(self._do_get)

    def do_HEAD(self) -> None:
        self._handle(self._do_get)

    def do_PUT(self) -> None:
        self._handle(self._do_put)

    def do_POST(self) -> None:
        self._handle(self._do_post)

    # ------------------------------------------------------------ GET

    def _do_get(self) -> None:
        parsed = urlsplit(self.path)
        path = parsed.path
        params = parse_qs(parsed.query)

        def param(name: str, default: str | None = None) -> str:
            values = params.get(name)
            if not values:
                if default is None:
                    raise WebUIError(HTTPStatus.BAD_REQUEST, f"缺少查询参数 {name}")
                return default
            return values[0]

        if path == "/api/health":
            self._send_json(HTTPStatus.OK, {"ok": True, "version": _app_version()})
        elif path == "/api/config":
            self._send_json(HTTPStatus.OK, CONFIG_STORE.read())
        elif path == "/api/accounts":
            self._send_json(HTTPStatus.OK, get_accounts())
        elif path == "/api/courses":
            self._send_json(HTTPStatus.OK, get_courses(param("puid"), refresh=param("refresh", "0") == "1"))
        elif path == "/api/exams":
            try:
                course_index = int(param("course"))
            except ValueError as error:
                raise WebUIError(HTTPStatus.BAD_REQUEST, "course 必须是整数") from error
            self._send_json(HTTPStatus.OK, get_exams(param("puid"), course_index))
        elif path == "/api/jobs":
            self._send_json(HTTPStatus.OK, jobs_payload())
        elif path == "/api/events":
            self._stream_events()
        elif match := re.fullmatch(r"/api/jobs/(?P<job_id>[0-9a-f]{32})(?P<logs>/logs)?", path):
            job_id = match.group("job_id")
            if match.group("logs"):
                try:
                    after = int(param("after", "0"))
                    limit = int(param("limit", "500"))
                except ValueError as error:
                    raise WebUIError(HTTPStatus.BAD_REQUEST, "after 与 limit 必须是整数") from error
                limit = max(1, min(limit, 2000))
                self._send_json(HTTPStatus.OK, JOB_MANAGER.logs(job_id, after=after, limit=limit))
            else:
                self._send_json(HTTPStatus.OK, job_with_progress(JOB_MANAGER.get_snapshot(job_id)))
        elif match := re.fullmatch(r"/api/auth/qr/(?P<auth_id>[A-Za-z0-9_-]{32})(?P<image>/image\.svg)?", path):
            self._require_loopback()
            auth_id = match.group("auth_id")
            if match.group("image"):
                svg = AUTH_MANAGER.qr_svg(auth_id).encode("utf-8")
                self._send_bytes(HTTPStatus.OK, svg, "image/svg+xml; charset=utf-8")
            else:
                self._send_json(HTTPStatus.OK, AUTH_MANAGER.poll_qr(auth_id))
        elif path.startswith("/api/"):
            raise WebUIError(HTTPStatus.NOT_FOUND, "API 不存在", "not_found")
        else:
            self._serve_static(path)

    def _stream_events(self) -> None:
        """SSE：任务列表变化或进度文件更新时推送；每 15 秒发送心跳。"""
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        last_digest = ""
        last_beat = time.monotonic()
        while not SHUTDOWN.is_set():
            payload = json.dumps(jobs_payload(), ensure_ascii=False, separators=(",", ":"))
            digest = hashlib.blake2b(payload.encode("utf-8"), digest_size=16).hexdigest()
            if digest != last_digest:
                last_digest = digest
                self.wfile.write(f"event: jobs\ndata: {payload}\n\n".encode("utf-8"))
                self.wfile.flush()
                last_beat = time.monotonic()
            elif time.monotonic() - last_beat > 15:
                self.wfile.write(b": ping\n\n")
                self.wfile.flush()
                last_beat = time.monotonic()
            with JOB_MANAGER.changed:
                JOB_MANAGER.changed.wait(timeout=1.0)

    # ------------------------------------------------------------ PUT / POST

    def _do_put(self) -> None:
        if urlsplit(self.path).path != "/api/config":
            raise WebUIError(HTTPStatus.NOT_FOUND, "API 不存在", "not_found")
        value = CONFIG_STORE.write(self._read_json())
        JOB_MANAGER.configure(*_concurrency_limits(value))
        self._send_json(HTTPStatus.OK, {"ok": True, "config": value})

    def _do_post(self) -> None:
        path = urlsplit(self.path).path
        if path == "/api/auth/password":
            self._require_loopback()
            body = self._read_object()
            phone, password = body.get("phone"), body.get("password")
            remember = body.get("remember_password", False)
            if not isinstance(phone, str) or not 6 <= len(phone.strip()) <= 64:
                raise WebUIError(HTTPStatus.BAD_REQUEST, "请输入正确的手机号", "phone_invalid")
            if not isinstance(password, str) or not 1 <= len(password) <= 1024:
                raise WebUIError(HTTPStatus.BAD_REQUEST, "请输入密码", "password_invalid")
            if type(remember) is not bool:
                raise WebUIError(HTTPStatus.BAD_REQUEST, "remember_password 必须是布尔值")
            result = AUTH_MANAGER.login_password(phone.strip(), password, remember_password=remember)
            _invalidate_courses()
            self._send_json(HTTPStatus.OK, result)
        elif path == "/api/auth/relogin":
            self._require_loopback()
            body = self._read_object()
            puid, password, remember = body.get("puid"), body.get("password"), body.get("remember_password")
            if not isinstance(puid, (str, int)) or not str(puid).strip():
                raise WebUIError(HTTPStatus.BAD_REQUEST, "puid 无效", "account_invalid")
            if password is not None and (not isinstance(password, str) or not 1 <= len(password) <= 1024):
                raise WebUIError(HTTPStatus.BAD_REQUEST, "password 必须是非空字符串或 null")
            if remember is not None and type(remember) is not bool:
                raise WebUIError(HTTPStatus.BAD_REQUEST, "remember_password 必须是布尔值")
            result = AUTH_MANAGER.relogin(str(puid), password, remember_password=remember)
            _invalidate_courses(str(puid))
            self._send_json(HTTPStatus.OK, result)
        elif path == "/api/auth/qr":
            self._require_loopback()
            self._read_object(optional=True)
            self._send_json(HTTPStatus.CREATED, AUTH_MANAGER.create_qr())
        elif match := re.fullmatch(r"/api/auth/qr/(?P<auth_id>[A-Za-z0-9_-]{32})/cancel", path):
            self._require_loopback()
            self._read_object(optional=True)
            self._send_json(HTTPStatus.OK, AUTH_MANAGER.cancel_qr(match.group("auth_id")))
        elif path == "/api/jobs/start":
            body = self._read_object()
            self._send_json(HTTPStatus.ACCEPTED, JOB_MANAGER.start_many(_prepare_job_specs(body.get("jobs"))))
        elif path == "/api/jobs/stop-all":
            self._read_object(optional=True)
            self._send_json(HTTPStatus.OK, JOB_MANAGER.stop_all())
        elif path == "/api/jobs/clear":
            self._read_object(optional=True)
            self._send_json(HTTPStatus.OK, JOB_MANAGER.clear_history())
        elif match := re.fullmatch(r"/api/jobs/(?P<job_id>[0-9a-f]{32})/(?P<action>stop|retry)", path):
            self._read_object(optional=True)
            job_id = match.group("job_id")
            if match.group("action") == "stop":
                self._send_json(HTTPStatus.OK, JOB_MANAGER.stop_job(job_id))
            else:
                self._send_json(HTTPStatus.ACCEPTED, JOB_MANAGER.retry(job_id))
        else:
            raise WebUIError(HTTPStatus.NOT_FOUND, "API 不存在", "not_found")

    # ------------------------------------------------------------ 静态资源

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
            raise WebUIError(HTTPStatus.NOT_FOUND, "静态资源不存在", "not_found")
        try:
            payload = candidate.read_bytes()
        except OSError as error:
            raise WebUIError(HTTPStatus.INTERNAL_SERVER_ERROR, f"读取静态资源失败: {error}") from error
        content_type = mimetypes.guess_type(candidate.name)[0] or "application/octet-stream"
        if candidate.suffix == ".js":
            content_type = "text/javascript"
        if content_type.startswith("text/") or content_type in ("application/json", "image/svg+xml"):
            content_type += "; charset=utf-8"
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        if self._token_ok_via_query and ACCESS_TOKEN:
            self.send_header("Set-Cookie", f"cxk_token={ACCESS_TOKEN}; Path=/; HttpOnly; SameSite=Strict")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(payload)


def _invalidate_courses(puid: str | None = None) -> None:
    with _COURSE_CACHE_LOCK:
        if puid is None:
            _COURSE_CACHE.clear()
        else:
            _COURSE_CACHE.pop(puid, None)


def _app_version() -> str:
    try:
        from utils import __version__

        return __version__
    except Exception:  # noqa: BLE001
        return "unknown"


SHUTDOWN = threading.Event()


class WebUIServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def _configure_access(host: str, token: str | None) -> None:
    global ACCESS_TOKEN
    ALLOWED_HOSTS.clear()
    ALLOWED_HOSTS.update({"localhost", "127.0.0.1", "::1"})
    try:
        loopback = ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = host == "localhost"
    if loopback:
        ACCESS_TOKEN = token
        return
    # 监听外部地址：必须使用访问令牌；Host 不做限制（局域网 IP / 域名均可）
    ACCESS_TOKEN = token or secrets.token_urlsafe(18)
    ALLOWED_HOSTS.clear()


def serve(host: str = "127.0.0.1", port: int = 8765, *, open_browser: bool = False, token: str | None = None) -> None:
    _configure_access(host, token)
    loaded = JOB_MANAGER.load_history()
    server = WebUIServer((host, port), WebUIRequestHandler)
    display_host = "127.0.0.1" if host in ("0.0.0.0", "::") else host
    url = f"http://{display_host}:{server.server_port}/"
    if ACCESS_TOKEN and not ALLOWED_HOSTS:
        url += f"?token={ACCESS_TOKEN}"
    print(f"CxKitty WebUI: {url}", flush=True)
    if loaded:
        print(f"已载入 {loaded} 条历史任务", flush=True)
    if open_browser:
        threading.Timer(0.5, webbrowser.open, args=(url,)).start()
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        SHUTDOWN.set()
        with JOB_MANAGER.changed:
            JOB_MANAGER.changed.notify_all()
        server.server_close()
        AUTH_MANAGER.close()
        JOB_MANAGER.stop_all()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="CxKitty 本地 WebUI 后端")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址，默认 127.0.0.1")
    parser.add_argument("--port", type=int, default=8765, help="监听端口，默认 8765")
    parser.add_argument("--open", action="store_true", help="启动后自动打开浏览器")
    parser.add_argument(
        "--token",
        default=os.environ.get("CXKITTY_WEBUI_TOKEN"),
        help="访问令牌；监听非本机地址时未指定会自动生成",
    )
    args = parser.parse_args()
    if not 0 <= args.port <= 65535:
        parser.error("--port 必须介于 0 和 65535 之间")
    return args


if __name__ == "__main__":
    arguments = parse_args()
    serve(arguments.host, arguments.port, open_browser=arguments.open, token=arguments.token)
