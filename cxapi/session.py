import re
import socket
import threading
import time
from enum import Enum, auto
from os import PathLike
from typing import Callable

import requests
import requests.utils
from bs4 import BeautifulSoup
from requests.models import Response
from requests.sessions import Session
from yarl import URL

import config
from logger import Logger

from .exception import HandleCaptchaError
from .face_detection import FaceDetectionDto
from .schema import AccountInfo
from .utils import get_ua

# 接口-获取验证码图片
API_CAPTCHA_IMG = "https://mooc1-api.chaoxing.com/processVerifyPng.ac"

# 接口-提交验证码并重定向至原请求
API_CAPTCHA_SUBMIT = "https://mooc1-api.chaoxing.com/html/processVerify.ac"

# 自动代理探测结果短暂复用，避免每个 HTTP 请求都建立一次 TCP 连接。
AUTO_PROXY_PROBE_TTL = 3.0
DEFAULT_REQUEST_TIMEOUT = (10.0, 60.0)
MAX_RETRY_DELAY = 30.0
SPECIAL_PAGE_MAX_RETRY = 5
SAFE_RETRY_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

_ocr = None


def _get_ocr():
    """首次识别验证码时再加载 OCR 模型。"""
    global _ocr
    if _ocr is None:
        from ddddocr import DdddOcr

        _ocr = DdddOcr(show_ad=False)
    return _ocr


class SpecialPageType(Enum):
    """特殊页类型"""

    NORMAL = auto()  # 正常
    CAPTCHA = auto()  # 人机验证码
    FACE = auto()  # 人脸识别


def identify_captcha(captcha_img: bytes) -> str:
    """验证码识别实现
    Args:
        captcha_img: 验证码图片数据 png 格式
    Returns:
        str: 识别的验证码文本
    """
    import cv2
    import numpy as np

    img = np.frombuffer(captcha_img, np.uint8)
    img = cv2.imdecode(img, cv2.IMREAD_GRAYSCALE)

    # 二值化
    _, img = cv2.threshold(img, 190, 255, cv2.THRESH_BINARY)

    # 反色
    img = cv2.bitwise_not(img)

    # 膨胀
    kernel = np.ones([3, 2], np.uint8)
    img = cv2.dilate(img, kernel, iterations=1)

    # 交给 OCR 识别
    _, img_data = cv2.imencode(".png", img)
    code = _get_ocr().classification(img_data.tobytes())
    return code


def get_special_type(resp: Response) -> SpecialPageType:
    """识别特殊响应页面
    Args:
        resp: 响应对象
    Returns:
        SpecialPageType: 特殊页面类型
    """
    resp_url = URL(resp.url)
    if "Location" in resp.headers:
        return SpecialPageType.NORMAL
    if resp_url.path.endswith("/antispiderShowVerify.ac"):
        return SpecialPageType.CAPTCHA
    if resp.headers.get("Content-Type", "").startswith("text/html"):
        # 绝大多数业务页面都是普通 HTML。先用人脸页独有文本快速过滤，
        # 避免网络层解析一次、业务层随后再解析一次相同 HTML。
        response_text = resp.text
        if "/knowledge/startface" not in response_text or "_CP_" not in response_text:
            return SpecialPageType.NORMAL
        html = BeautifulSoup(response_text, "lxml")
        if e := html.select_one("body.grayBg script"):
            if re.search(
                r"var url = \S+ \+ _CP_ \+ \"/knowledge/startface",
                e.text,
            ):
                return SpecialPageType.FACE
    return SpecialPageType.NORMAL


class SessionWrapper(Session):
    """requests.Session 的封装
    用于处理风控、序列化 ck 和自动重试
    """

    logger: Logger  # 日志记录器
    acc: AccountInfo  # 用户账号信息
    face_detection: FaceDetectionDto  # 人脸识别 Dto
    __cb_resolve_captcha_after: Callable[[int], None]  # 验证码识别前回调
    __cb_resolve_captcha_before: Callable[[bool, str], None]  # 验证码识别后回调
    __cb_resolve_face_after: Callable[[str], None]  # 人脸识别前回调
    __cb_resolve_face_before: Callable[[str, PathLike], None]  # 人脸识别后回调
    __captcha_max_retry: int  # 验证码最大重试
    __request_max_retry: int  # 连接最大重试
    __retry_delay: float  # 连接重试间隔

    def __init__(
        self,
        captcha_max_retry: int = 6,
        request_max_retry: int = 5,
        retry_delay: float = 5.0,
        **kwargs,
    ) -> None:
        """Constructor
        Args:
            captcha_max_retry: 验证码最大重试次数
            request_max_retry: 连接重试计数
            retry_delay: 连接重试间隔
        """
        if request_max_retry < 1:
            raise ValueError("request_max_retry 必须大于 0")
        if retry_delay < 0:
            raise ValueError("retry_delay 不能小于 0")
        self.logger = Logger("Session")
        super().__init__(**kwargs)
        # 显式使用配置中的代理，避免 Windows 将混合端口识别为 HTTPS 代理。
        self.trust_env = False
        self.__auto_proxy = config.PROXY == "auto"
        self.__auto_proxy_checked_at: float | None = None
        if config.PROXY and not self.__auto_proxy:
            # HTTPS 目标通过 HTTP CONNECT 建立隧道，代理地址仍使用 http://。
            self.proxies.update({"http": config.PROXY, "https": config.PROXY})
        # 默认使用 APP 的 UA, 因为一些接口为 APP 独占
        self.headers.update(
            {
                "User-Agent": get_ua("mobile"),
                "X-Requested-With": "com.chaoxing.mobile",
            }
        )
        # 课程内多个任务并行共用一个会话：风控（验证码/人脸）同一时间只处理一次，
        # 等待者发现已被其他线程处理后直接重试原请求。
        self._risk_lock = threading.Lock()
        self._risk_generation = 0
        self.__captcha_max_retry = captcha_max_retry
        self.__request_max_retry = request_max_retry
        self.__retry_delay = retry_delay
        self.face_detection = FaceDetectionDto(self)

    def __cb_resolve_captcha_after(self, times: int):
        """识别验证码前 默认回调
        Args:
            times: 识别循环次数
        """
        print(f"正在识别验证码，第 {times} 次...")

    def __cb_resolve_captcha_before(self, status: bool, code: str):
        """识别验证码后 默认回调
        Args:
            status: 识别状态
            code: 识别的验证码
        """
        if status is True:
            print(f"验证码识别成功：{code}，提交正确")
        else:
            print(f"验证码识别成功：{code}，提交错误，10S 后重试")

    def __cb_resolve_face_after(self, orig_url: str):
        """识别人脸前 默认回调
        Args:
            orig_url: 原始重定向 url
        """
        print(f"开始上传人脸 URL:{orig_url}")

    def __cb_resolve_face_before(self, object_id: str, image_path: PathLike):
        """识别人脸后 默认回调"""
        print(f"人脸提交成功：path={image_path}，objectId={object_id}")

    def reg_captcha_after(self, cb: Callable[[int], None]):
        """注册验证码识别前回调
        Args:
            cb: 回调函数
        """
        self.__cb_resolve_captcha_after = cb

    def reg_captcha_before(self, cb: Callable[[bool, str], None]):
        """注册验证码识别后回调
        Args:
            cb: 回调函数
        """
        self.__cb_resolve_captcha_before = cb

    def reg_face_after(self, cb: Callable[[str], None]):
        """注册人脸识别前回调
        Args:
            cb: 回调函数
        """
        self.__cb_resolve_face_after = cb

    def reg_face_before(self, cb: Callable[[str, PathLike], None]):
        """注册人脸识别后回调
        Args:
            cb: 回调函数
        """
        self.__cb_resolve_face_before = cb

    def __refresh_auto_proxy(self) -> None:
        """按 TTL 探测本地代理，并在代理启停后更新当前会话。"""
        if not self.__auto_proxy:
            return
        now = time.monotonic()
        if (
            self.__auto_proxy_checked_at is not None
            and now - self.__auto_proxy_checked_at < AUTO_PROXY_PROBE_TTL
        ):
            return

        try:
            with socket.create_connection(("127.0.0.1", 7890), timeout=0.2):
                proxy = "http://127.0.0.1:7890"
        except OSError:
            proxy = None
        self.__auto_proxy_checked_at = now
        proxies = {"http": proxy, "https": proxy} if proxy else {}
        if self.proxies != proxies:
            self.proxies = proxies
            self.logger.info("本地 7890 代理端口已开启，自动使用代理" if proxy else "本地 7890 代理端口未开启，自动直连")

    @staticmethod
    def __can_retry(method: str, error: requests.RequestException) -> bool:
        """只重试幂等请求，或尚未建立连接的请求。"""
        if error.response is not None:
            return False
        return method in SAFE_RETRY_METHODS or isinstance(error, requests.ConnectTimeout)

    def __send_with_retry(self, *args, **kwargs) -> Response:
        method = str(kwargs.get("method", args[0] if args else "GET")).upper()
        for attempt in range(1, self.__request_max_retry + 1):
            self.__refresh_auto_proxy()
            try:
                return super().request(*args, **kwargs)
            except (requests.ConnectionError, requests.Timeout) as error:
                if attempt >= self.__request_max_retry or not self.__can_retry(method, error):
                    raise
                if self.__auto_proxy:
                    if self.proxies:
                        # 端口可连接不代表代理链路可用；失败后先直连一次，
                        # TTL 到期后再恢复自动探测。
                        self.proxies = {}
                        self.__auto_proxy_checked_at = time.monotonic()
                        self.logger.warning("本地代理请求失败，下一次尝试改为直连")
                    else:
                        self.__auto_proxy_checked_at = None
                delay = min(self.__retry_delay * (2 ** (attempt - 1)), MAX_RETRY_DELAY)
                self.logger.warning(
                    f"请求失败，{delay:g}s 后重试 ({attempt}/{self.__request_max_retry}) "
                    f"{error.__class__.__name__}: {error}"
                )
                if delay > 0:
                    time.sleep(delay)
        raise RuntimeError("请求重试循环异常退出")

    def request(self, *args, **kwargs) -> Response:
        """为 requests 会话增加默认超时、有限重试和风控页面处理。"""
        kwargs.setdefault("timeout", DEFAULT_REQUEST_TIMEOUT)

        for special_attempt in range(SPECIAL_PAGE_MAX_RETRY + 1):
            generation = self._risk_generation
            resp = self.__send_with_retry(*args, **kwargs)
            special_type = get_special_type(resp)
            if special_type is SpecialPageType.NORMAL:
                return resp
            if special_attempt >= SPECIAL_PAGE_MAX_RETRY:
                raise HandleCaptchaError("风控页面重复出现，已达到处理次数上限")
            with self._risk_lock:
                if generation != self._risk_generation:
                    # 等锁期间其他任务已处理过风控，直接重试原请求
                    continue
                try:
                    if special_type is SpecialPageType.CAPTCHA:
                        self.__handle_anti_spider()
                    elif special_type is SpecialPageType.FACE:
                        self.__handle_face_detection(resp)
                finally:
                    self._risk_generation += 1

        raise RuntimeError("风控页面处理循环异常退出")

    def __handle_anti_spider(self) -> None:
        """处理风控验证码"""
        self.logger.info("开始处理验证码")
        for retry_times in range(self.__captcha_max_retry):
            self.logger.info(f"验证码处理第 {retry_times + 1} 次")
            self.__cb_resolve_captcha_after(retry_times + 1)

            # 这里过快可能导致 capthca 拉取识别，故延时
            time.sleep(5.0)
            captcha_img = self.__get_captcha_image()
            if captcha_img is None:
                continue
            captcha_code = identify_captcha(captcha_img)
            self.logger.info(f"验证码已识别 {captcha_code}")
            status = self.__submit_captcha(captcha_code)

            self.__cb_resolve_captcha_before(status, captcha_code)
            if status is True:
                # 识别成功退出 retry
                break
            # 失败后进行 retry
            time.sleep(5.0)
        else:
            # retry 超限
            raise HandleCaptchaError

    def __handle_face_detection(self, resp: Response):
        """处理风控人脸识别
        Args:
            resp: 响应对象
        """
        orig_url = URL(resp.url)
        self.logger.info(f'开始处理人脸识别 响应url:"{orig_url}"')
        html = BeautifulSoup(resp.text, "lxml")
        js_code = html.select_one("body.grayBg script").text
        face_url = URL(re.search(r"\"/knowledge/startface\?(\S+)\"", js_code).group(0))
        class_id = face_url.query.get("clazzid")
        # 尝试从原始url中提取courseId，防止人脸识别重定向页面中不包含该courseId
        course_id = (
            face_url.query.get("courseid")
            or orig_url.query.get("courseid")
            or orig_url.query.get("courseId")
        )
        knowledge_id = face_url.query.get("knowledgeid")
        cpi = face_url.query.get("cpi")

        self.__cb_resolve_face_after(orig_url)
        time.sleep(5.0)

        # 上传并提交人脸
        self.face_detection.get_upload_token()
        object_id, face_image_path = self.face_detection.upload_face_by_puid()
        self.face_detection.submit_face_new(class_id, course_id, knowledge_id, cpi, object_id)

        self.__cb_resolve_face_before(object_id, face_image_path)
        time.sleep(5.0)

    def __get_captcha_image(self) -> bytes | None:
        """获取验证码图片
        Returns:
            bytes: 验证码图片数据 png 格式
        """
        resp = self.get(API_CAPTCHA_IMG, params={"t": round(time.time() * 1000)})
        if not resp.ok or resp.headers["Content-Type"] != "image/png":
            self.logger.warning(f"验证码图片获取失败 {resp.status_code}")
            return None
        self.logger.info(f"验证码图片已获取 (大小 {len(resp.content) / 1024:.2f}KB)")
        return resp.content

    def __submit_captcha(self, code: str) -> bool:
        """提交验证码
        Args:
            code: 验证码
        """
        resp = self.post(
            API_CAPTCHA_SUBMIT,
            data={
                "app": 0,
                "ucode": code,
            },
            allow_redirects=False,  # 阻止重定向，以进一步操作
        )

        # HTTP 302 即验证正确，HTTP 202 即验证错误
        if resp.status_code == 302:
            self.logger.info(f"验证码验证成功 {code}")
            return True
        self.logger.warning(f"验证码验证失败 {code}")
        return False

    def ck_load(self, ck: dict[str, str]) -> None:
        """加载 dict 格式的 ck
        Args:
            ck: 欲导入的 key-value 格式的 Cookie
        """
        requests.utils.add_dict_to_cookiejar(self.cookies, ck)

    def ck_dump(self) -> dict[str, str]:
        """导出 dict 格式的 ck
        Returns:
            dict[str, str]: 欲导入的 key-value 格式的 Cookie
        """
        return requests.utils.dict_from_cookiejar(self.cookies)

    def ck_clear(self) -> None:
        """清除当前会话的 ck"""
        self.cookies.clear()


__all__ = ["SessionWrapper"]
