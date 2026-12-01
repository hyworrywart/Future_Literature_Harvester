"""User preferences and the providers available to the research controller."""

from __future__ import annotations

from functools import lru_cache
import os
import re
import subprocess
import sys
from threading import Lock
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints, field_validator

SourceName = Literal["arxiv", "crossref", "openalex", "dblp", "europepmc", "cnki"]
SOURCES = (
    {"id": "arxiv", "label": "arXiv", "description": "预印本，适合 AI、数学和物理，也可发现有明确许可的全文。"},
    {"id": "crossref", "label": "Crossref", "description": "查找 DOI、正式出版记录和来源提供的版本关系。"},
    {"id": "openalex", "label": "OpenAlex", "description": "跨学科检索，可补充摘要、出版信息和开放获取线索。"},
    {"id": "dblp", "label": "DBLP", "description": "计算机科学会议及期刊。部分网络会遇到人机验证，默认关闭。"},
    {"id": "europepmc", "label": "Europe PMC", "description": "生物医学和生命科学，提供 PubMed、PMC 等来源题录。"},
    {"id": "cnki", "label": "中国知网", "description": "使用专用 Chrome 的人大机构会话，每个检索式返回首屏题录。"},
)
SOURCE_IDS = tuple(source["id"] for source in SOURCES)
DEFAULT_SOURCES = ("arxiv", "crossref", "openalex", "europepmc")
LEGACY_SOURCES = ("arxiv", "crossref")
CNKI_INTERACTIONS = ("cnki_login", "cnki_unconfirmed", "cnki_verification", "cnki_browser")
_EMAIL = re.compile(r"[^\s@]+@[^\s@]+\.[^\s@]+")
_MODEL = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$"
_OPENALEX_KEYCHAIN_SERVICE = "com.literatureharvester.openalex"
_OPENALEX_KEYCHAIN_ACCOUNT = "api"
_OPENALEX_KEYCHAIN_LOCK = Lock()
_OPENALEX_KEY = re.compile(r"[!-~]{1,256}")


class OpenAlexKeychainError(Exception):
    pass


def can_save_openalex_key() -> bool:
    return sys.platform == "darwin"


@lru_cache(maxsize=1)
def _keychain_openalex_key() -> str:
    if not can_save_openalex_key():
        return ""
    try:
        result = subprocess.run(
            ["/usr/bin/security", "find-generic-password", "-a", _OPENALEX_KEYCHAIN_ACCOUNT, "-s",
             _OPENALEX_KEYCHAIN_SERVICE, "-w"],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=3,
        )
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return ""
    key = result.stdout.strip() if result.returncode == 0 else ""
    return key if _OPENALEX_KEY.fullmatch(key) else ""


def _openalex_credential() -> tuple[str, str]:
    if key := os.getenv("OPENALEX_API_KEY", "").strip():
        return key, "environment"
    with _OPENALEX_KEYCHAIN_LOCK:
        if key := _keychain_openalex_key():
            return key, "keychain"
    return "", "anonymous"


def openalex_api_key() -> str:
    return _openalex_credential()[0]


def openalex_credential_status() -> dict:
    _, source = _openalex_credential()
    return {"openalex_configured": source != "anonymous", "openalex_credential_source": source,
            "openalex_key_editable": can_save_openalex_key()}


def save_openalex_key(value: object) -> None:
    if not isinstance(value, str):
        raise ValueError("请输入 OpenAlex API 密钥。")
    key = value.strip()
    if not key:
        return
    if not _OPENALEX_KEY.fullmatch(key):
        raise ValueError("OpenAlex API 密钥必须由 1 至 256 个半角可见字符组成，且不能包含空格。")
    if not can_save_openalex_key():
        raise OpenAlexKeychainError("此系统请通过 OPENALEX_API_KEY 环境变量配置。")
    # The interactive tool receives hex on stdin so the secret is neither a
    # process argument nor subject to its command parser.
    command = (f"add-generic-password -U -a {_OPENALEX_KEYCHAIN_ACCOUNT} "
               f"-s {_OPENALEX_KEYCHAIN_SERVICE} -X {key.encode('ascii').hex()}\n")
    with _OPENALEX_KEYCHAIN_LOCK:
        try:
            result = subprocess.run(
                ["/usr/bin/security", "-q", "-i"], input=command, text=True,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5,
            )
        except (OSError, subprocess.SubprocessError) as error:
            raise OpenAlexKeychainError("无法写入 macOS 钥匙串，请检查登录钥匙串是否可用。") from error
        _keychain_openalex_key.cache_clear()
        if result.returncode != 0 or _keychain_openalex_key() != key:
            raise OpenAlexKeychainError("无法确认 OpenAlex 密钥已保存，请检查登录钥匙串。")


def unique_sources(value: list[SourceName]) -> list[SourceName]:
    if len(set(value)) != len(value):
        raise ValueError("检索来源不能重复")
    return value


SourceSelection = Annotated[list[SourceName], Field(min_length=1, max_length=len(SOURCES)),
                            AfterValidator(unique_sources)]


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    enabled_sources: SourceSelection
    contact_email: Annotated[str, StringConstraints(strip_whitespace=True, max_length=254)]
    deepseek_model: Annotated[str, StringConstraints(strip_whitespace=True, pattern=_MODEL)]

    @field_validator("contact_email")
    @classmethod
    def valid_email(cls, value: str) -> str:
        if value and not _EMAIL.fullmatch(value):
            raise ValueError("请输入有效的联系邮箱")
        return value


class SettingsChange(Settings):
    revision: Annotated[int, Field(ge=0)]


def defaults() -> dict:
    contact = os.getenv("HARVESTER_CONTACT_EMAIL", "").strip()
    model = os.getenv("DEEPSEEK_MODEL", "").strip()
    return {"enabled_sources": list(DEFAULT_SOURCES),
            "contact_email": contact if len(contact) <= 254 and _EMAIL.fullmatch(contact) else "",
            "deepseek_model": model if re.fullmatch(_MODEL, model) else "deepseek-flash"}


def run_sources(run: dict) -> tuple[str, ...]:
    return tuple(run.get("enabled_sources", LEGACY_SOURCES))


def catalog(enabled: tuple[str, ...]) -> list[dict]:
    return [source for source in SOURCES if source["id"] in enabled]
