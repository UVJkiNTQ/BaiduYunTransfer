"""Core Baidu Pan OAuth2.0 share transfer client."""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import threading
import time
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable
from urllib.parse import parse_qs, unquote, urlencode, urljoin, urlparse

import requests

logger = logging.getLogger(__name__)

ALLOWED_BAIDU_HOSTS = frozenset({"pan.baidu.com", "yun.baidu.com"})

TOKEN_REFRESH_THRESHOLD_SECONDS = 27 * 24 * 60 * 60
TOKEN_LIFETIME_SECONDS = 30 * 24 * 60 * 60
REFRESH_TOKEN_MAX_AGE_SECONDS = 365 * 24 * 60 * 60 * 10

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Referer": "https://pan.baidu.com/",
}

UNIVERSAL_ERROR_CODES: dict[int, str] = {
    2: "参数错误（请检查必填字段或路径格式）",
    -6: "身份验证失败（access_token 无效或已过期，或应用权限不足）",
    31034: "命中接口频控，请稍后再试",
    42000: "访问过于频繁，请稍后再试",
    42001: "rand 校验失败",
    42999: "功能已下线",
    9100: "账号一级封禁",
    9200: "账号二级封禁",
    9300: "账号三级封禁",
    9400: "账号四级封禁",
    9500: "账号五级封禁",
}

VERIFY_ERROR_CODES: dict[int, str] = {
    105: "分享链接地址错误或已失效",
    -12: "提取码格式错误或非会员用户达到转存文件数目上限",
    -9: "提取码错误",
    2: "参数错误或缺少 Referer",
}

LIST_ERROR_CODES: dict[int, str] = {
    110: "有其他转存任务在进行中",
    105: "分享链接已失效或非会员用户达到转存文件数目上限",
    -7: "达到高级会员转存上限",
    -9: "提取码错误或未通过验证",
}

TRANSFER_ERROR_CODES: dict[int, str] = {
    111: "有其他转存任务在进行中",
    120: "非会员用户达到转存文件数目上限",
    130: "达到高级会员转存上限",
    -33: "达到转存文件数目上限",
    12: "批量操作失败（可能是目标目录已存在同名文件或正在转存自己分享的文件）",
    -3: "转存文件不存在",
    -9: "提取码错误",
    5: "分享内容包含禁止转存的文件",
}

MKDIR_ERROR_CODES: dict[int, str] = {
    -7: "目录名非法或无权访问",
}

RENAME_ERROR_CODES: dict[int, str] = {
    -8: "目标文件名已存在",
    -9: "源文件不存在",
    12: "批量重命名部分或全部失败",
}

SHARE_URL_PATTERN = re.compile(
    r"https?://(?:pan|yun)\.baidu\.com/(?:s/[0-9A-Za-z_-]+(?:\?[0-9A-Za-z_=&.%+-]+)?|share/init\?[0-9A-Za-z_=&.%+-]+)",
    re.IGNORECASE,
)
INLINE_PWD_PATTERN = re.compile(
    r"(?:提取码|密码|pwd|code)(?:\s*(?:code|pwd))?\s*[:：=]?\s*([0-9A-Za-z]{4})\b",
    re.IGNORECASE,
)


class BaiduTransferError(Exception):
    """Domain error raised when interacting with Baidu Pan APIs."""

    def __init__(
        self,
        message: str,
        errno: int | None = None,
        payload: dict | None = None,
    ) -> None:
        super().__init__(message)
        self.errno = errno
        self.payload = payload


@dataclass(frozen=True)
class ParsedShareLink:
    """Normalized Baidu Pan share link and optional extraction code."""

    url: str
    surl: str | None = None
    password: str = ""


@dataclass(frozen=True)
class TokenInfo:
    """OAuth2 token bundle persisted in TokenStore."""

    access_token: str
    refresh_token: str
    updated_at: int

    @property
    def age_seconds(self) -> int:
        return max(0, int(time.time()) - self.updated_at)

    @property
    def needs_refresh(self) -> bool:
        return self.age_seconds >= TOKEN_REFRESH_THRESHOLD_SECONDS

    @property
    def refresh_expired(self) -> bool:
        return self.age_seconds > REFRESH_TOKEN_MAX_AGE_SECONDS

    @property
    def expires_at(self) -> int:
        return self.updated_at + TOKEN_LIFETIME_SECONDS

    def to_dict(self) -> dict[str, str | int]:
        return {
            "access_token": self.access_token,
            "refresh_token": self.refresh_token,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: dict) -> TokenInfo:
        access_token = str(data.get("access_token", "")).strip()
        refresh_token = str(data.get("refresh_token", "")).strip()
        updated_at = int(data["updated_at"])
        if not access_token or not refresh_token:
            raise ValueError("Token payload missing access_token or refresh_token")
        return cls(
            access_token=access_token,
            refresh_token=refresh_token,
            updated_at=updated_at,
        )


@dataclass(frozen=True)
class ShareFile:
    """Single item in a Baidu Pan share root directory."""

    fs_id: int
    filename: str
    path: str
    isdir: bool
    size: int = 0


@dataclass
class TransferResult:
    """Structured outcome for a single share transfer operation."""

    success: bool
    share_link: str
    save_path: str
    files: list[str] = field(default_factory=list)
    renamed_files: list[tuple[str, str]] = field(default_factory=list)
    error: str | None = None
    errno: int | None = None
    logs: list[str] = field(default_factory=list)


def normalize_save_path(path: str | None, default: str = "/转存文件") -> str:
    """Normalize a Baidu Pan destination path to start with '/' without trailing slash."""
    raw = (path or "").strip()
    if not raw:
        raw = default
    raw = raw.replace("\\", "/")
    if not raw.startswith("/"):
        raw = "/" + raw
    parts = [segment for segment in raw.split("/") if segment and segment != "."]
    if any(segment == ".." for segment in parts):
        raise BaiduTransferError("转存路径不能包含 '..'")
    return "/" + "/".join(parts) if parts else "/"


def compute_share_subdir(identifier: str) -> str:
    """Compute a deterministic 8-char lowercase hex CRC32 directory name for a share link."""
    cleaned = (identifier or "").strip()
    if not cleaned:
        raise BaiduTransferError("无法为空链接生成子目录名")
    crc = zlib.crc32(cleaned.encode("utf-8")) & 0xFFFFFFFF
    return f"{crc:08x}"


def build_share_save_path(base_path: str, identifier: str) -> tuple[str, str]:
    """Combine fixed base_path with a CRC32 child folder name, returning (full_path, subdir)."""
    normalized_base = normalize_save_path(base_path)
    subdir = compute_share_subdir(identifier)
    full_path = f"/{subdir}" if normalized_base == "/" else f"{normalized_base}/{subdir}"
    return full_path, subdir


def validate_baidu_share_url(url: str) -> str:
    """Validate that URL targets an official Baidu Pan host to prevent SSRF."""
    candidate = (url or "").strip()
    if not candidate:
        raise BaiduTransferError("分享链接不能为空")
    parsed = urlparse(candidate)
    if parsed.scheme not in {"http", "https"}:
        raise BaiduTransferError("分享链接必须使用 http 或 https 协议")
    hostname = (parsed.hostname or "").lower()
    if hostname not in ALLOWED_BAIDU_HOSTS:
        raise BaiduTransferError(f"不支持的分享域名：{hostname or '未知'}，仅允许 pan.baidu.com / yun.baidu.com")
    # Upgrade http to https and strip fragment
    normalized = parsed._replace(scheme="https", fragment="").geturl()
    return normalized


def extract_surl_from_url(url: str) -> str | None:
    """Extract Baidu share surl directly from /share/init or /s/1... URLs."""
    parsed = urlparse(url)
    hostname = (parsed.hostname or "").lower()
    if hostname not in ALLOWED_BAIDU_HOSTS:
        return None

    if parsed.path.rstrip("/") == "/share/init":
        surl_values = parse_qs(parsed.query).get("surl")
        if surl_values and re.fullmatch(r"[0-9A-Za-z_-]+", surl_values[0]):
            return surl_values[0]
        return None

    short_match = re.fullmatch(r"/s/1([0-9A-Za-z_-]+)", parsed.path.rstrip("/"))
    if short_match:
        return short_match.group(1)

    return None


def _clean_password(password: str | None) -> str:
    if not password:
        return ""
    cleaned = password.strip().split("&")[0].split("#")[0].strip()
    match = re.match(r"([0-9A-Za-z]{4})", cleaned)
    return match.group(1) if match else cleaned


def parse_share_text(text: str, default_password: str = "") -> list[ParsedShareLink]:
    """Parse one or more Baidu Pan share links (and extraction codes) from freeform text.

    Supports:
    - Plain links: https://pan.baidu.com/s/1xxx
    - Links with query pwd: https://pan.baidu.com/s/1xxx?pwd=abcd
    - Share snippets: 链接: https://pan.baidu.com/s/1xxx 提取码: abcd
    - Multi-line batch input with mixed links and codes.
    """
    raw_text = (text or "").strip()
    if not raw_text:
        return []

    matches = list(SHARE_URL_PATTERN.finditer(raw_text))
    if not matches:
        return []

    fallback_pwd = _clean_password(default_password)
    results: list[ParsedShareLink] = []
    seen_keys: set[tuple[str, str]] = set()

    for idx, match in enumerate(matches):
        raw_url = match.group(0).rstrip(".,;!?，。；！？)）]】")
        try:
            validated_url = validate_baidu_share_url(raw_url)
        except BaiduTransferError:
            continue

        parsed = urlparse(validated_url)
        query_params = parse_qs(parsed.query)
        pwd = ""
        if "pwd" in query_params and query_params["pwd"]:
            pwd = _clean_password(query_params["pwd"][0])

        # Strip pwd from clean URL query while preserving surl if present
        clean_query_dict = {k: v[0] for k, v in query_params.items() if k != "pwd" and v}
        clean_query = urlencode(clean_query_dict)
        clean_url = parsed._replace(query=clean_query, fragment="").geturl()

        # Look between this URL and the next URL for an inline extraction code
        if not pwd:
            next_start = matches[idx + 1].start() if idx + 1 < len(matches) else len(raw_text)
            trailing_segment = raw_text[match.end() : next_start]
            pwd_match = INLINE_PWD_PATTERN.search(trailing_segment)
            if pwd_match:
                pwd = pwd_match.group(1)

        if not pwd and fallback_pwd:
            pwd = fallback_pwd

        surl = extract_surl_from_url(clean_url)
        dedup_key = (surl or clean_url, pwd)
        if dedup_key in seen_keys:
            continue
        seen_keys.add(dedup_key)
        results.append(ParsedShareLink(url=clean_url, surl=surl, password=pwd))

    return results


class TokenStore:
    """Thread-safe atomic token store with backward compatibility for legacy .conf files."""

    def __init__(self, path: str | Path, legacy_path: str | Path | None = None) -> None:
        self.path = Path(path)
        self.legacy_path = Path(legacy_path) if legacy_path else None
        self._lock = threading.RLock()
        # Serializes token refreshes without blocking readers during the network call.
        self.refresh_lock = threading.Lock()

    @property
    def lock(self) -> threading.RLock:
        return self._lock

    def load(self) -> TokenInfo | None:
        with self._lock:
            token = self._read_file(self.path)
            if token is not None:
                return token
            if self.legacy_path and self.legacy_path != self.path:
                legacy_token = self._read_file(self.legacy_path)
                if legacy_token is not None:
                    return legacy_token
            return None

    def save(self, token: TokenInfo) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            serialized = json.dumps(token.to_dict(), ensure_ascii=False, indent=2)
            fd, tmp_name = tempfile.mkstemp(
                prefix=".token_",
                suffix=".tmp",
                dir=str(self.path.parent),
            )
            try:
                os.chmod(tmp_name, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(serialized)
                os.replace(tmp_name, self.path)
                try:
                    os.chmod(self.path, 0o600)
                except OSError:
                    pass
            except Exception:
                if os.path.exists(tmp_name):
                    try:
                        os.unlink(tmp_name)
                    except OSError:
                        pass
                raise

    def clear(self) -> None:
        with self._lock:
            for candidate in (self.path, self.legacy_path):
                if candidate and candidate.exists():
                    candidate.unlink()

    @staticmethod
    def _read_file(file_path: Path) -> TokenInfo | None:
        if not file_path.exists():
            return None
        try:
            content = file_path.read_text(encoding="utf-8").strip()
        except OSError as exc:
            logger.warning("读取 token 文件失败 (%s): %s", file_path, exc)
            return None

        if not content:
            return None

        # Primary JSON format
        if content.startswith("{"):
            try:
                return TokenInfo.from_dict(json.loads(content))
            except (ValueError, KeyError, TypeError) as exc:
                logger.warning("解析 JSON token 文件失败 (%s): %s", file_path, exc)
                return None

        # Legacy line-based BaiduYunTransfer.conf format
        lines = [line.strip() for line in content.splitlines()]
        if len(lines) >= 6 and lines[0] == "[access_token]" and lines[2] == "[refresh_token]":
            try:
                return TokenInfo(
                    access_token=lines[1],
                    refresh_token=lines[3],
                    updated_at=int(lines[5]),
                )
            except (ValueError, IndexError) as exc:
                logger.warning("解析旧版 token 配置失败 (%s): %s", file_path, exc)
                return None

        return None


def resolve_default_config_path() -> Path:
    """Determine the default persistent token config path."""
    explicit = os.getenv("CONFIG_FILE")
    if explicit:
        return Path(explicit)
    data_dir = os.getenv("DATA_DIR")
    if data_dir:
        return Path(data_dir) / "token.json"
    return Path("data") / "token.json"


class BaiduPanClient:
    """Stateless-per-transfer Baidu Pan OAuth2 client with shared Session and auto-refresh."""

    OAUTH_AUTHORIZE_URL = "https://openapi.baidu.com/oauth/2.0/authorize"
    OAUTH_TOKEN_URL = "https://openapi.baidu.com/oauth/2.0/token"
    FILE_API_URL = "https://pan.baidu.com/rest/2.0/xpan/file"
    SHARE_API_URL = "https://pan.baidu.com/rest/2.0/xpan/share"

    def __init__(
        self,
        api_key: str,
        secret_key: str,
        token_store: TokenStore | None = None,
        timeout: float = 15.0,
        session: requests.Session | None = None,
        max_rate_limit_retries: int = 2,
    ) -> None:
        self.api_key = (api_key or "").strip()
        self.secret_key = (secret_key or "").strip()
        self.token_store = token_store or TokenStore(
            resolve_default_config_path(),
            legacy_path=Path("BaiduYunTransfer.conf"),
        )
        self.timeout = timeout
        self.max_rate_limit_retries = max_rate_limit_retries
        self.session = session or requests.Session()
        self.session.headers.update(DEFAULT_HEADERS)

    @property
    def is_configured(self) -> bool:
        return bool(self.api_key and self.secret_key)

    def _require_credentials(self) -> None:
        if not self.is_configured:
            raise BaiduTransferError(
                "未配置 BAIDU_API_KEY 或 BAIDU_SECRET_KEY，请先在环境变量或命令行参数中设置。"
            )

    def get_authorize_url(self, display: str = "page") -> str:
        self._require_credentials()
        query = urlencode(
            {
                "response_type": "code",
                "client_id": self.api_key,
                "redirect_uri": "oob",
                "scope": "netdisk",
                "display": display,
            }
        )
        return f"{self.OAUTH_AUTHORIZE_URL}?{query}"

    def exchange_code_for_token(self, code: str) -> TokenInfo:
        self._require_credentials()
        cleaned_code = (code or "").strip()
        if not cleaned_code:
            raise BaiduTransferError("授权码不能为空")

        params = {
            "grant_type": "authorization_code",
            "code": cleaned_code,
            "client_id": self.api_key,
            "client_secret": self.secret_key,
            "redirect_uri": "oob",
        }
        payload = self._request_json("GET", self.OAUTH_TOKEN_URL, params=params)
        if "error" in payload:
            desc = payload.get("error_description") or payload.get("error")
            raise BaiduTransferError(f"获取 token 失败：{desc}", payload=payload)

        access_token = payload.get("access_token")
        refresh_token = payload.get("refresh_token")
        if not access_token or not refresh_token:
            raise BaiduTransferError("授权响应缺少 access_token 或 refresh_token", payload=payload)

        token = TokenInfo(
            access_token=access_token,
            refresh_token=refresh_token,
            updated_at=int(time.time()),
        )
        self._persist_token(token)
        return token

    def _persist_token(self, token: TokenInfo) -> None:
        try:
            self.token_store.save(token)
        except OSError as exc:
            raise BaiduTransferError(
                f"保存 token 失败，请检查数据目录是否存在且可写（{self.token_store.path}）：{exc}"
            ) from exc

    def refresh_token(self, current_token: TokenInfo | None = None) -> TokenInfo:
        self._require_credentials()
        with self.token_store.refresh_lock:
            stored = self.token_store.load()
            # Double-check: if another thread just refreshed the token, reuse it
            if (
                current_token is not None
                and stored is not None
                and stored.access_token != current_token.access_token
                and not stored.needs_refresh
            ):
                return stored

            target = stored or current_token
            if target is None:
                raise BaiduTransferError("未找到本地授权信息，请先完成百度网盘授权")

            params = {
                "grant_type": "refresh_token",
                "refresh_token": target.refresh_token,
                "client_id": self.api_key,
                "client_secret": self.secret_key,
            }
            payload = self._request_json("GET", self.OAUTH_TOKEN_URL, params=params)
            if "error" in payload:
                desc = payload.get("error_description") or payload.get("error")
                raise BaiduTransferError(f"刷新 token 失败：{desc}", payload=payload)

            access_token = payload.get("access_token")
            refresh_token = payload.get("refresh_token")
            if not access_token or not refresh_token:
                raise BaiduTransferError("刷新响应缺少 token 字段", payload=payload)

            refreshed = TokenInfo(
                access_token=access_token,
                refresh_token=refresh_token,
                updated_at=int(time.time()),
            )
            with self.token_store.lock:
                # Authorization was cleared while the refresh was in flight: do not resurrect it.
                if stored is not None and self.token_store.load() is None:
                    raise BaiduTransferError("授权已被清除，请重新完成百度网盘授权")
                self._persist_token(refreshed)
            return refreshed

    def ensure_valid_token(
        self,
        interactive_auth: Callable[[str], str] | None = None,
    ) -> TokenInfo:
        self._require_credentials()
        token = self.token_store.load()
        if token is None or token.refresh_expired:
            if interactive_auth is not None:
                code = interactive_auth(self.get_authorize_url())
                return self.exchange_code_for_token(code)
            raise BaiduTransferError("尚未授权或授权已彻底过期，请先前往授权页面完成授权")

        if token.needs_refresh:
            return self.refresh_token(current_token=token)

        return token

    def get_auth_status(self) -> dict[str, object]:
        token = self.token_store.load()
        if token is None:
            return {
                "configured": self.is_configured,
                "authorized": False,
                "needs_refresh": False,
                "expired": False,
                "updated_at": None,
                "expires_at": None,
                "days_remaining": 0,
            }
        remaining_seconds = max(0, token.expires_at - int(time.time()))
        return {
            "configured": self.is_configured,
            "authorized": not token.refresh_expired,
            "needs_refresh": token.needs_refresh,
            "expired": token.refresh_expired,
            "updated_at": token.updated_at,
            "expires_at": token.expires_at,
            "days_remaining": round(remaining_seconds / 86400, 1),
        }

    def clear_auth(self) -> None:
        self.token_store.clear()

    def _request_json(
        self,
        method: str,
        url: str,
        *,
        params: dict | None = None,
        data: dict | None = None,
    ) -> dict:
        try:
            response = self.session.request(
                method,
                url,
                params=params,
                data=data,
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise BaiduTransferError(f"网络请求失败：{exc}") from exc

        try:
            payload = response.json()
        except ValueError as exc:
            raise BaiduTransferError(
                f"接口返回了非 JSON 响应（HTTP {response.status_code}）"
            ) from exc

        if not isinstance(payload, dict):
            raise BaiduTransferError("接口返回格式异常")
        return payload

    def _call_pan_api(
        self,
        method: str,
        url: str,
        *,
        token: TokenInfo,
        params: dict | None = None,
        data: dict | None = None,
        error_map: dict[int, str] | None = None,
        action_name: str = "接口调用",
        allowed_errnos: tuple[int, ...] = (0,),
    ) -> tuple[dict, TokenInfo]:
        current_token = token
        refreshed_once = False
        rate_retries = 0

        while True:
            req_params = dict(params or {})
            req_params["access_token"] = current_token.access_token
            payload = self._request_json(method, url, params=req_params, data=data)

            if "errno" not in payload:
                error_msg = payload.get("errmsg") or payload.get("error_msg") or str(payload)
                raise BaiduTransferError(f"{action_name}失败：{error_msg}", payload=payload)

            errno = int(payload["errno"])
            if errno in allowed_errnos:
                return payload, current_token

            # Passive auto-refresh on expired/invalid access_token
            if errno == -6 and not refreshed_once:
                logger.info("检测到 errno=-6，尝试自动刷新 token 并重试 %s", action_name)
                refreshed_once = True
                current_token = self.refresh_token(current_token=current_token)
                continue

            # Backoff retry on rate limits
            if errno in (31034, 42000) and rate_retries < self.max_rate_limit_retries:
                rate_retries += 1
                time.sleep(min(2.0 * rate_retries, 5.0))
                continue

            merged_errors = dict(UNIVERSAL_ERROR_CODES)
            if error_map:
                merged_errors.update(error_map)
            desc = merged_errors.get(errno, "未知错误")
            raise BaiduTransferError(
                f"{action_name}失败（错误码 {errno}）：{desc}",
                errno=errno,
                payload=payload,
            )

    def resolve_surl(self, share_link: str) -> str:
        """Resolve a Baidu Pan share link to its surl safely (with SSRF protection)."""
        validated = validate_baidu_share_url(share_link)
        direct = extract_surl_from_url(validated)
        if direct:
            return direct

        # Follow up to 5 hops manually, validating every hop targets Baidu Pan
        current_url = validated
        for _ in range(5):
            try:
                response = self.session.get(
                    current_url,
                    allow_redirects=False,
                    timeout=self.timeout,
                )
            except requests.RequestException as exc:
                raise BaiduTransferError(f"解析分享链接失败：{exc}") from exc

            if 300 <= response.status_code < 400 and "location" in response.headers:
                next_url = urljoin(current_url, response.headers["location"])
                next_url = validate_baidu_share_url(next_url)
                found = extract_surl_from_url(next_url)
                if found:
                    return found
                current_url = next_url
                continue

            break

        raise BaiduTransferError("无法从该链接提取 surl，链接可能已失效或格式不正确")

    def verify_share(
        self,
        surl: str,
        password: str,
        token: TokenInfo,
    ) -> tuple[str, TokenInfo]:
        """Verify share extraction code and return decoded sekey (empty for public shares)."""
        cleaned_pwd = _clean_password(password)
        if not cleaned_pwd:
            return "", token

        payload, token = self._call_pan_api(
            "POST",
            self.SHARE_API_URL,
            token=token,
            params={"method": "verify", "surl": surl},
            data={"pwd": cleaned_pwd},
            error_map=VERIFY_ERROR_CODES,
            action_name="验证提取码",
        )
        randsk = payload.get("randsk")
        if not randsk:
            raise BaiduTransferError("验证提取码成功但响应缺少 randsk", payload=payload)
        sekey = unquote(str(randsk), encoding="utf-8", errors="replace")
        return sekey, token

    def list_share_files(
        self,
        surl: str,
        token: TokenInfo,
        sekey: str = "",
        page_size: int = 100,
    ) -> tuple[int, int, list[ShareFile], TokenInfo]:
        """Fetch all root-level items from a share link with full pagination."""
        page = 1
        share_id: int | None = None
        uk: int | None = None
        files: list[ShareFile] = []
        seen_ids: set[int] = set()

        while True:
            params: dict[str, str | int] = {
                "method": "list",
                "shorturl": surl,
                "page": str(page),
                "num": str(page_size),
                "root": "1",
                "fid": "0",
            }
            if sekey:
                params["sekey"] = sekey

            payload, token = self._call_pan_api(
                "GET",
                self.SHARE_API_URL,
                token=token,
                params=params,
                error_map=LIST_ERROR_CODES,
                action_name="获取分享文件列表",
            )

            if share_id is None:
                share_id = int(payload["share_id"])
            if uk is None:
                uk = int(payload["uk"])

            items = payload.get("list") or []
            count_before = len(files)
            for item in items:
                fs_id = int(item["fs_id"])
                if fs_id in seen_ids:
                    continue
                seen_ids.add(fs_id)
                files.append(
                    ShareFile(
                        fs_id=fs_id,
                        filename=str(item.get("server_filename") or item.get("path") or fs_id),
                        path=str(item.get("path") or ""),
                        isdir=bool(int(item.get("isdir", 0))),
                        size=int(item.get("size", 0)),
                    )
                )

            if len(items) < page_size:
                break
            if len(files) == count_before:
                # The server repeated a page it already sent; stop instead of looping
                break
            page += 1
            if page > 100:
                logger.warning("分享根目录文件超过 10000 项，已停止继续分页")
                break

        if share_id is None or uk is None or not files:
            raise BaiduTransferError("分享链接中没有可转存的文件")

        return share_id, uk, files, token

    def mkdir(self, folderpath: str, token: TokenInfo) -> tuple[bool, TokenInfo]:
        """Create destination directory tree (idempotent if directories already exist)."""
        normalized = normalize_save_path(folderpath)
        if normalized == "/":
            return True, token

        segments = [seg for seg in normalized.split("/") if seg]
        created = False
        current = ""
        for segment in segments:
            current = f"{current}/{segment}"
            payload, token = self._call_pan_api(
                "POST",
                self.FILE_API_URL,
                token=token,
                params={"method": "create"},
                data={"size": 0, "isdir": 1, "path": current, "rtype": 0},
                error_map=MKDIR_ERROR_CODES,
                action_name="创建目标文件夹",
                allowed_errnos=(0, -8),
            )
            created = int(payload["errno"]) == 0
        return created, token

    def transfer_files(
        self,
        share_id: int,
        uk: int,
        fsid_list: list[int],
        folderpath: str,
        token: TokenInfo,
        sekey: str = "",
    ) -> tuple[list[str], TokenInfo]:
        """Transfer specified fs_ids to destination folder using HTTPS."""
        if not fsid_list:
            raise BaiduTransferError("没有待转存的文件 ID")

        normalized = normalize_save_path(folderpath)
        data: dict[str, str] = {
            "fsidlist": json.dumps(fsid_list),
            "path": normalized,
        }
        if sekey:
            data["sekey"] = sekey

        payload, token = self._call_pan_api(
            "POST",
            self.SHARE_API_URL,
            token=token,
            params={
                "method": "transfer",
                "shareid": share_id,
                "from": uk,
            },
            data=data,
            error_map=TRANSFER_ERROR_CODES,
            action_name="转存文件",
        )
        extra_list = payload.get("extra", {}).get("list") or []
        transferred_paths = [str(entry["to"]) for entry in extra_list if "to" in entry]
        return transferred_paths, token

    def rename_files(
        self,
        file_paths: list[str],
        new_names: list[str],
        token: TokenInfo,
        ondup: str = "newcopy",
    ) -> tuple[list[tuple[str, str]], TokenInfo]:
        """Batch-rename transferred files using safe JSON serialization."""
        if len(file_paths) != len(new_names):
            raise BaiduTransferError(
                f"重命名数量不匹配：转存了 {len(file_paths)} 个项目，但提供了 {len(new_names)} 个新名称"
            )

        filelist = [
            {"path": old_path, "newname": new_name.strip()}
            for old_path, new_name in zip(file_paths, new_names)
            if new_name.strip()
        ]
        if not filelist:
            return [], token

        _, token = self._call_pan_api(
            "POST",
            self.FILE_API_URL,
            token=token,
            params={"method": "filemanager", "opera": "rename"},
            data={
                "async": "0",
                "filelist": json.dumps(filelist, ensure_ascii=False),
                "ondup": ondup,
            },
            error_map=RENAME_ERROR_CODES,
            action_name="重命名文件",
        )
        renamed = [(item["path"], item["newname"]) for item in filelist]
        return renamed, token

    def transfer(
        self,
        share_link: str,
        password: str = "",
        folderpath: str = "/转存文件",
        new_name_list: list[str] | None = None,
        interactive_auth: Callable[[str], str] | None = None,
        on_progress: Callable[[str], None] | None = None,
    ) -> TransferResult:
        """Execute end-to-end transfer flow and return structured TransferResult."""
        logs: list[str] = []

        def emit(message: str) -> None:
            logs.append(message)
            if on_progress is not None:
                on_progress(message)

        try:
            normalized_path = normalize_save_path(folderpath)
        except BaiduTransferError as exc:
            emit(f"路径校验失败：{exc}")
            return TransferResult(
                success=False,
                share_link=share_link,
                save_path=folderpath,
                error=str(exc),
                errno=exc.errno,
                logs=logs,
            )

        try:
            emit("检查授权状态...")
            token = self.ensure_valid_token(interactive_auth=interactive_auth)

            emit("解析分享链接...")
            parsed_links = parse_share_text(share_link, default_password=password)
            if parsed_links:
                effective_link = parsed_links[0].url
                effective_pwd = parsed_links[0].password
                surl = parsed_links[0].surl or self.resolve_surl(effective_link)
            else:
                effective_link = validate_baidu_share_url(share_link)
                effective_pwd = _clean_password(password)
                surl = self.resolve_surl(effective_link)
            emit(f"已解析分享标识 surl={surl}")

            if effective_pwd:
                emit("验证提取码...")
                sekey, token = self.verify_share(surl, effective_pwd, token)
            else:
                emit("未提供提取码，按公开分享尝试访问...")
                sekey = ""

            emit("获取分享文件列表...")
            share_id, uk, share_files, token = self.list_share_files(surl, token, sekey=sekey)
            fsid_list = [item.fs_id for item in share_files]
            emit(f"共找到 {len(fsid_list)} 个根目录项目")

            emit(f"准备目标目录：{normalized_path}")
            created, token = self.mkdir(normalized_path, token)
            emit("已创建目标目录" if created else "目标目录已存在")

            emit("正在转存文件...")
            transferred_paths, token = self.transfer_files(
                share_id=share_id,
                uk=uk,
                fsid_list=fsid_list,
                folderpath=normalized_path,
                token=token,
                sekey=sekey,
            )
            emit(f"转存成功，共 {len(transferred_paths)} 个项目")

            renamed_files: list[tuple[str, str]] = []
            cleaned_names = [name.strip() for name in (new_name_list or []) if name.strip()]
            if cleaned_names:
                emit("正在重命名转存文件...")
                try:
                    renamed_files, token = self.rename_files(transferred_paths, cleaned_names, token)
                    emit(f"重命名完成，共 {len(renamed_files)} 个项目")
                except BaiduTransferError as exc:
                    # The files are already saved; a rename problem must not report the transfer as failed
                    emit(f"文件已转存成功，但重命名失败（保留原名）：{exc}")

            return TransferResult(
                success=True,
                share_link=effective_link,
                save_path=normalized_path,
                files=transferred_paths,
                renamed_files=renamed_files,
                logs=logs,
            )
        except BaiduTransferError as exc:
            emit(f"失败：{exc}")
            return TransferResult(
                success=False,
                share_link=share_link,
                save_path=normalized_path,
                error=str(exc),
                errno=exc.errno,
                logs=logs,
            )
        except Exception as exc:  # pragma: no cover - defensive fallback
            logger.exception("转存过程发生未预期异常")
            emit(f"未预期异常：{exc}")
            return TransferResult(
                success=False,
                share_link=share_link,
                save_path=normalized_path,
                error=f"未预期异常：{exc}",
                logs=logs,
            )
