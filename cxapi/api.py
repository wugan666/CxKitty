import base64
import os
import tempfile
from hashlib import md5
from os import PathLike
from pathlib import Path

from bs4 import BeautifulSoup
from yarl import URL

from logger import Logger, set_log_filename

from .classes import ClassContainer
from .exception import APIError
from .schema import AccountInfo, AccountSex
from .session import SessionWrapper
from .utils import get_ts, get_ua, inf_enc_sign

# 接口-web端登录
API_LOGIN_WEB = "https://passport2.chaoxing.com/fanyalogin"

# 接口-激活二维码key并返回二维码图片
API_QRCREATE = "https://passport2.chaoxing.com/createqr"

# 接口-web端二维码登录
API_QRLOGIN = "https://passport2.chaoxing.com/getauthstatus"

# 接口-课程列表
API_CLASS_LST = "https://mooc1-api.chaoxing.com/mycourse/backclazzdata"

# 接口-SSO二步登录 (用作获取登录信息)
API_SSO_LOGIN = "https://sso.chaoxing.com/apis/login/userLogin4Uname.do"

# SSR页面-登录 用于提取二维码key
PAGE_LOGIN = "https://passport2.chaoxing.com/login"

# 接口-获取预上传人脸图片
API_FACE_IMAGE = "https://passport2-api.chaoxing.com/api/getUserFaceid"

# 二维码登录 url
URL_QRLOGIN = "https://passport2.chaoxing.com/toauthlogin"


class ChaoXingAPI:
    """学习通根接口类"""

    logger: Logger  # 日志记录器
    session: SessionWrapper  # HTTP 会话封装
    # 二维码登录用
    qr_uuid: str
    qr_enc: str

    def __init__(self) -> None:
        """constructor
        Args:
            session: HTTP 会话封装对象
        """
        self.logger = Logger("RootAPI")
        self.session = SessionWrapper()

    @property
    def acc(self) -> AccountInfo:
        return self.session.acc

    @acc.setter
    def acc(self, value: AccountInfo) -> None:
        self.session.acc = value

    def login_passwd(self, phone: str, passwd: str) -> tuple[bool, dict]:
        """以 web 方式使用手机号+密码账号
        Args:
            phone: 手机号
            passwd: 登录密码
        """
        from Crypto.Cipher import AES
        from Crypto.Util.Padding import pad

        KEY = b"u2oh6Vu^HWe4_AES"
        # 开始加密参数
        cryptor = AES.new(KEY, AES.MODE_CBC, KEY)
        phone = base64.b64encode(cryptor.encrypt(pad(phone.encode(), 16))).decode()
        cryptor = AES.new(KEY, AES.MODE_CBC, KEY)
        passwd = base64.b64encode(cryptor.encrypt(pad(passwd.encode(), 16))).decode()

        resp = self.session.post(
            API_LOGIN_WEB,
            data={
                "fid": -1,
                "uname": phone,
                "password": passwd,
                "t": "true",
                "forbidotherlogin": 0,
                "validate": "",
            },
        )
        resp.raise_for_status()
        json_content = resp.json()

        if json_content.get("status") != True:
            return False, json_content
        return True, json_content

    def qr_get(self) -> None:
        """获取用于二维码登录的 key"""
        self.session.cookies.clear()
        resp = self.session.get(
            PAGE_LOGIN,
            headers={
                "User-Agent": get_ua("web"),  # 这里不可以用移动端 UA 否则鉴权失败
            },
        )
        resp.raise_for_status()
        html = BeautifulSoup(resp.text, "lxml")
        self.qr_uuid = html.find("input", id="uuid")["value"]
        self.qr_enc = html.find("input", id="enc")["value"]

        # 激活 qr 并忽略返回的图片 bin
        resp = self.session.get(API_QRCREATE, params={"uuid": self.qr_uuid, "fid": -1})
        resp.raise_for_status()

    def qr_geturl(self) -> str:
        """合成二维码内容 url
        Returns:
            str: 登录二维码内容 url
        """
        return str(
            URL(URL_QRLOGIN).with_query(
                uuid=self.qr_uuid,
                enc=self.qr_enc,
                xxtrefer="",
                clientid="",
                mobiletip="",
            )
        )

    def login_qr(self) -> dict:
        """尝试使用二维码登录"""
        resp = self.session.post(
            API_QRLOGIN,
            data={
                "enc": self.qr_enc,
                "uuid": self.qr_uuid,
            },
        )
        resp.raise_for_status()
        content_json = resp.json()
        return content_json

    def accinfo(self) -> bool:
        """获取登录用户信息 同时判断会话有效
        Returns:
            bool: 会话是否有效
        """
        resp = self.session.get(API_SSO_LOGIN)
        resp.raise_for_status()
        try:
            json_content = resp.json()
        except ValueError:
            self.logger.warning("SSO 会话校验失败：响应不是有效 JSON")
            return False

        if not isinstance(json_content, dict):
            self.logger.warning("SSO 会话校验失败：JSON 根节点不是对象")
            return False

        result = json_content.get("result")
        result_succeeded = (
            result is True
            or (isinstance(result, int) and not isinstance(result, bool) and result == 1)
            or (isinstance(result, str) and result == "1")
        )
        if not result_succeeded:
            self.logger.warning("SSO 会话无效或响应异常：result 不是成功值")
            return False

        account_data = json_content.get("msg")
        if not isinstance(account_data, dict):
            self.logger.warning("SSO 账号信息无效：msg 不是对象")
            return False

        required_fields = ("puid", "name", "sex", "phone", "schoolname")
        missing_fields = [
            field
            for field in required_fields
            if field not in account_data or account_data[field] is None
        ]
        if missing_fields:
            self.logger.warning(f"SSO 账号信息不完整：缺少字段 {','.join(missing_fields)}")
            return False

        try:
            raw_puid = account_data["puid"]
            if isinstance(raw_puid, bool):
                raise ValueError("puid 类型错误")
            if not isinstance(raw_puid, (int, str)):
                raise ValueError("puid 类型错误")
            puid = int(raw_puid)
            if puid <= 0:
                raise ValueError("puid 必须为正整数")

            name = account_data["name"]
            school = account_data["schoolname"]
            if not isinstance(name, str) or not name.strip():
                raise ValueError("name 类型错误或为空")
            if not isinstance(school, str):
                raise ValueError("schoolname 类型错误")

            raw_phone = account_data["phone"]
            if isinstance(raw_phone, bool) or not isinstance(raw_phone, (str, int)):
                raise ValueError("phone 类型错误")
            phone = str(raw_phone).strip()
            if len(phone) < 4 or not phone.isdigit():
                raise ValueError("phone 格式错误")

            raw_sex = account_data["sex"]
            if isinstance(raw_sex, bool):
                raise ValueError("sex 类型错误")
            if not isinstance(raw_sex, (int, str)):
                raise ValueError("sex 类型错误")
            sex = AccountSex(int(raw_sex))

            raw_stu_id = account_data.get("uname")
            stu_id = str(raw_stu_id) if raw_stu_id is not None else None
        except (TypeError, ValueError):
            self.logger.warning("SSO 账号信息无效：字段类型或取值异常")
            return False

        self.acc = AccountInfo(
            puid=puid,
            name=name,
            sex=sex,
            phone=phone,
            school=school,
            stu_id=stu_id,
        )
        set_log_filename(self.acc.phone)
        self.logger.info(f"账号登录成功 puid={puid} phone_tail={phone[-4:]}")
        return True

    def fetch_classes(self) -> ClassContainer:
        """拉取所有课程
        Returns:
            ClassContainer: 课程容器对象
        """
        resp = self.session.get(API_CLASS_LST)
        resp.raise_for_status()
        json_content = resp.json()

        if json_content.get("result") != 1:
            message = json_content.get("msg") or "课程列表拉取失败"
            self.logger.error(message)
            raise APIError(message)

        self.logger.info(f"课程列表拉取成功 共 {len(json_content['channelList'])} 个")
        return ClassContainer(
            session=self.session,
            acc=self.acc,
            classes_lst=json_content["channelList"],
        )

    def fetch_face(self) -> str | None:
        """获取预上传人脸图片
        Returns:
            str: 人脸图片url, 若未上传为 None
        """
        resp = self.session.get(
            API_FACE_IMAGE,
            params=inf_enc_sign(
                {
                    "enc": md5(f"{self.acc.puid}uWwjeEKsri".encode()).hexdigest(),
                    "token": "4faa8662c59590c6f43ae9fe5b002b42",
                    "_time": get_ts(),
                }
            ),
        )
        resp.raise_for_status()
        json_content = resp.json()
        if json_content.get("result") != 1:
            message = json_content.get("msg")
            self.logger.warning(f"预上传人脸获取失败 {message}")
            return None
        if url := json_content["data"]["http"]:
            self.logger.info(f"预上传人脸获取成功 U.{url}")
            return url
        self.logger.info(f"用户未上传人脸")
        return None

    def save_face(self, face_url: str, path: str | PathLike) -> None:
        """保存预上传人脸图片
        Args:
            face_url: 人脸图片 url
            path: 保存路径
        """
        resp = self.session.get(face_url)
        resp.raise_for_status()
        path = Path(path)
        if not path.is_dir():
            path.mkdir(parents=True)
        file_path = path / f"{self.acc.puid}.jpg"
        temp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb",
                dir=path,
                prefix=f".{self.acc.puid}.",
                suffix=".jpg.tmp",
                delete=False,
            ) as temp_file:
                temp_path = Path(temp_file.name)
                temp_file.write(resp.content)
                temp_file.flush()
                os.fsync(temp_file.fileno())
            os.replace(temp_path, file_path)
        finally:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)
        self.logger.info(f'人脸保存成功 "{file_path}"')


__all__ = ["ChaoXingAPI"]
