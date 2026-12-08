from __future__ import annotations

import contextlib
import json
import os
import random
import re
import tempfile
import time
import warnings
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import config

if TYPE_CHECKING:
    from cxapi.schema import AccountInfo

# 便携版启动时不依赖工作目录中的 pyproject.toml。
__version__ = "0.4.5"


@dataclass(slots=True)
class SessionModule:
    """会话数据模型"""

    phone: str
    puid: int
    passwd: str | None
    name: str
    ck: str


def dict2ck(dict_ck: dict[str, str]) -> str:
    """序列化dict形式的ck
    Args:
        dict_ck: cookie键值对
    Returns:
    """
    return "".join(f"{k}={v};" for k, v in dict_ck.items())


def ck2dict(ck: str) -> dict[str, str]:
    """解析ck到dict
    Args:
        ck: 序列化cookie字符串
    Returns:
        dict[str, str]: cookie键值对
    """
    result = {}
    for field in ck.strip().split(";"):
        if not field:
            continue
        key, value = field.split("=", 1)
        result[key.strip()] = value
    return result


def save_session(ck: dict, acc: AccountInfo, passwd: str | None = None) -> None:
    """存档会话数据为json
    Args:
        ck: cookie
        acc: 用户信息
        passwd: 密码
    """
    config.SESSIONS_PATH.mkdir(parents=True, exist_ok=True)
    file_path = config.SESSIONS_PATH / f"{acc.phone}.json"
    sessdata = {
        "phone": acc.phone,
        "puid": acc.puid,
        "passwd": passwd,
        "name": acc.name,
        "ck": dict2ck(ck),
    }
    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf8",
            dir=file_path.parent,
            prefix=f".{file_path.name}.",
            suffix=".tmp",
            delete=False,
        ) as temp_file:
            temp_path = Path(temp_file.name)
            json.dump(sessdata, temp_file, ensure_ascii=False)
            temp_file.flush()
            os.fsync(temp_file.fileno())
        os.replace(temp_path, file_path)
        temp_path = None
    finally:
        if temp_path is not None:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass


def sessions_load() -> list[SessionModule]:
    """从路径批量读档会话
    Returns:
        list[SessionModule]: 会话模型列表
    """
    sessions = []
    if not config.SESSIONS_PATH.is_dir():
        return []
    for file in sorted(config.SESSIONS_PATH.glob("*.json")):
        try:
            sessdata = json.loads(file.read_text(encoding="utf8"))
            sessions.append(
                SessionModule(
                    phone=sessdata["phone"],
                    puid=sessdata["puid"],
                    passwd=sessdata.get("passwd"),
                    name=sessdata["name"],
                    ck=sessdata["ck"],
                )
            )
        except (OSError, json.JSONDecodeError, KeyError, TypeError) as error:
            warnings.warn(f"忽略损坏的会话存档 {file.name}: {error}", RuntimeWarning)
            continue
    return sessions


def find_session(puid: int | str) -> tuple[int, SessionModule] | None:
    """按 puid 查找会话存档 (返回序号与会话)。序号会随新账号加入而变化，puid 不会。"""
    for index, session in enumerate(sessions_load()):
        if str(session.puid) == str(puid):
            return index, session
    return None


@contextlib.contextmanager
def account_lock(key: str | int, timeout: float = 120.0):
    """跨进程账号锁：同一账号的多个课程进程不会同时重登、互相覆盖会话存档。"""
    config.SESSIONS_PATH.mkdir(parents=True, exist_ok=True)
    lock_path = config.SESSIONS_PATH / f".{key}.lock"
    handle = open(lock_path, "a+b")
    deadline = time.monotonic() + timeout
    try:
        while True:
            try:
                if os.name == "nt":
                    import msvcrt

                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"等待账号锁超时: {key}")
                time.sleep(0.2)
        yield
    finally:
        try:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        handle.close()


def mask_name(name: str) -> str:
    """打码姓名
    Args:
        name: 姓名 (大于2汉字)
    Returns:
        str: 打码后的姓名
    """
    if not name:
        return ""
    return name[0] + ("*" * (len(name) - 2) + name[-1] if len(name) > 2 else "*")


def mask_phone(phone: str) -> str:
    """打码手机号
    Args:
        phone: 手机号 (必须为11位)
    Returns:
        str: 打码后的手机号
    """
    phone = str(phone)
    if len(phone) < 8:
        return phone[:2] + "****"
    return phone[:3] + "****" + phone[-4:]


def get_face_path_by_puid(puid: int) -> Path | None:
    """获取并随机选择该 puid 所属的人脸图片路径
    Args:
        puid: 用户 puid
    Returns:
        Path: 选定的人脸图片路径, 不存在时为 None
    """
    matched_image = []
    pattern = re.compile(rf"{puid}(?:_\d+)?")
    for f in config.FACE_PATH.glob(f"{puid}*.jpg"):
        # 必须完整匹配 puid 或 puid_序号，避免 12345 误选 123456.jpg
        if pattern.fullmatch(f.stem):
            matched_image.append(f)
    if matched_image:
        return random.choice(matched_image)
    return None


__all__ = [
    "find_session",
    "account_lock",
    "save_session",
    "SessionModule",
    "ck2dict",
    "sessions_load",
    "mask_name",
    "mask_phone",
    "get_face_path_by_puid",
]
