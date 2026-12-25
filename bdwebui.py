"""Flask WebUI for BaiduYunTransfer."""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import secrets
import threading
import time
import uuid
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse

from flask import (
    Flask,
    abort,
    flash,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from werkzeug.middleware.proxy_fix import ProxyFix

from baidu_transfer import (
    BaiduPanClient,
    BaiduTransferError,
    TokenStore,
    build_share_save_path,
    normalize_save_path,
    parse_share_text,
    resolve_default_config_path,
)

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("bdwebui")


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int) -> int:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        logger.warning("环境变量 %s 的值无效，已使用默认值 %s", name, default)
        return default


def _secure_equals(left: object, right: object) -> bool:
    """Constant-time comparison that also accepts non-ASCII text."""
    return hmac.compare_digest(str(left).encode("utf-8"), str(right).encode("utf-8"))


def _get_or_generate_admin_password(explicit: str | None = None) -> str:
    password = explicit if explicit is not None else os.getenv("ADMIN_PASSWORD", "")
    password = password.strip()
    if not password:
        password = secrets.token_urlsafe(16)
        banner = "\n".join(
            [
                "*" * 64,
                "* 重要: 未设置 ADMIN_PASSWORD，已自动生成本次启动的随机管理员密码：",
                f"* {password}",
                "* 建议在生产环境中显式设置 ADMIN_PASSWORD 环境变量",
                "*" * 64,
            ]
        )
        logger.warning("\n%s", banner)
    return password


def _format_ts(ts: float | int | None) -> str:
    if not ts:
        return "-"
    return datetime.fromtimestamp(float(ts), tz=timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S")


def _sanitize_redirect_template(raw_url: str | None) -> str:
    candidate = (raw_url or "").strip()
    if not candidate:
        return ""
    if candidate.startswith("/") and not candidate.startswith("//"):
        return candidate
    parsed = urlparse(candidate)
    if parsed.scheme in {"http", "https"} and parsed.netloc:
        return candidate
    logger.warning("忽略非法的 SUCCESS_REDIRECT_URL 配置（仅支持 http/https 或站内相对路径）")
    return ""


def _build_redirect_url(template: str, save_path: str, subdir: str = "") -> str:
    if not template:
        return ""
    result = template
    if "{path}" in result:
        encoded_path = quote(save_path, safe="/")
        result = result.replace("{path}", encoded_path)
    if "{subdir}" in result:
        result = result.replace("{subdir}", quote(subdir, safe=""))
    return result


def _build_baidu_folder_url(save_path: str) -> str:
    return f"https://pan.baidu.com/disk/main#/index?category=all&path={quote(save_path, safe='')}"


@dataclass
class TransferTask:
    """In-memory transfer job record tracked by TaskManager."""

    id: str
    share_link: str
    password: str
    save_path: str
    new_names: list[str] = field(default_factory=list)
    status: str = "pending"  # pending | running | success | failed
    step: str = "等待执行..."
    files: list[str] = field(default_factory=list)
    renamed_files: list[list[str]] = field(default_factory=list)
    redirect_url: str = ""
    folder_url: str = ""
    owner_id: str = ""
    error: str | None = None
    logs: list[str] = field(default_factory=list)
    created_at: float = field(default_factory=time.time)
    started_at: float | None = None
    finished_at: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "share_link": self.share_link,
            "save_path": self.save_path,
            "status": self.status,
            "step": self.step,
            "files": list(self.files),
            "renamed_files": [list(pair) for pair in self.renamed_files],
            "redirect_url": self.redirect_url,
            "folder_url": self.folder_url,
            "error": self.error,
            "logs": list(self.logs),
            "created_at": _format_ts(self.created_at),
            "finished_at": _format_ts(self.finished_at) if self.finished_at else "-",
        }


class TaskManager:
    """Bounded thread-pool manager for asynchronous transfer jobs."""

    def __init__(self, client: BaiduPanClient, max_workers: int = 3, max_history: int = 100) -> None:
        self._client = client
        self._executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="transfer")
        self._lock = threading.RLock()
        self._tasks: dict[str, TransferTask] = {}
        self._order: deque[str] = deque()
        self._max_history = max_history

    def submit(
        self,
        share_link: str,
        password: str,
        save_path: str,
        new_names: list[str] | None = None,
        redirect_url: str = "",
        folder_url: str = "",
        owner_id: str = "",
    ) -> TransferTask:
        task = TransferTask(
            id=uuid.uuid4().hex[:12],
            share_link=share_link,
            password=password,
            save_path=save_path,
            new_names=list(new_names or []),
            redirect_url=redirect_url,
            folder_url=folder_url or redirect_url,
            owner_id=owner_id,
        )
        with self._lock:
            self._tasks[task.id] = task
            self._order.appendleft(task.id)
            # Evict oldest finished tasks only; queued/running ones must stay so they still run
            excess = len(self._order) - self._max_history
            if excess > 0:
                for old_id in list(reversed(self._order)):
                    if excess <= 0:
                        break
                    old_task = self._tasks.get(old_id)
                    if old_task is not None and old_task.status in {"pending", "running"}:
                        continue
                    self._order.remove(old_id)
                    self._tasks.pop(old_id, None)
                    excess -= 1

        self._executor.submit(self._run_task, task.id)
        return task

    def _run_task(self, task_id: str) -> None:
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                return
            task.status = "running"
            task.started_at = time.time()
            task.step = "开始处理..."
            share_link = task.share_link
            password = task.password
            save_path = task.save_path
            new_names = list(task.new_names)

        def on_progress(message: str) -> None:
            with self._lock:
                current = self._tasks.get(task_id)
                if current is not None:
                    current.step = message
                    current.logs.append(message)

        result = self._client.transfer(
            share_link=share_link,
            password=password,
            folderpath=save_path,
            new_name_list=new_names,
            on_progress=on_progress,
        )

        with self._lock:
            current = self._tasks.get(task_id)
            if current is None:
                return
            current.finished_at = time.time()
            current.files = list(result.files)
            current.renamed_files = [[a, b] for a, b in result.renamed_files]
            if result.success:
                current.status = "success"
                current.step = f"转存成功（{len(result.files)} 项）"
                current.error = None
            else:
                current.status = "failed"
                current.step = "转存失败"
                current.error = result.error or "未知错误"

    def get(self, task_id: str, owner_id: str | None = None) -> dict[str, Any] | None:
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                return None
            if owner_id is not None and task.owner_id != owner_id:
                return None
            return task.to_dict()

    def list_tasks(self, limit: int = 100, owner_id: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            results: list[dict[str, Any]] = []
            for tid in self._order:
                task = self._tasks.get(tid)
                if task is None:
                    continue
                if owner_id is not None and task.owner_id != owner_id:
                    continue
                results.append(task.to_dict())
                if len(results) >= limit:
                    break
            return results

    def shutdown(self) -> None:
        self._executor.shutdown(wait=False)


def create_app(config_override: dict[str, Any] | None = None) -> Flask:
    """Create and configure the Flask WebUI application."""
    base_dir = Path(__file__).resolve().parent
    app = Flask(
        __name__,
        template_folder=str(base_dir / "templates"),
        static_folder=str(base_dir / "static"),
    )
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

    override = dict(config_override or {})

    secret_key = override.get("SECRET_KEY") or os.getenv("FLASK_SECRET_KEY", "").strip()
    if not secret_key:
        secret_key = secrets.token_hex(32)
        logger.warning("未设置 FLASK_SECRET_KEY，已自动生成随机密钥（重启后会话将失效）")
    app.secret_key = secret_key

    cookie_secure = bool(override.get("SESSION_COOKIE_SECURE", _env_bool("SESSION_COOKIE_SECURE", False)))
    app.config.update(
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=cookie_secure,
        SESSION_COOKIE_NAME="__Host-session" if cookie_secure else "bdt_session",
        ADMIN_PASSWORD=_get_or_generate_admin_password(override.get("ADMIN_PASSWORD")),
        PUBLIC_TRANSFER_ACCESS=bool(
            override.get("PUBLIC_TRANSFER_ACCESS", _env_bool("PUBLIC_TRANSFER_ACCESS", False))
        ),
        DEFAULT_SAVE_PATH=normalize_save_path(
            override.get(
                "DEFAULT_SAVE_PATH",
                os.getenv("DEFAULT_SAVE_PATH", "/转存文件"),
            )
        ),
        SUCCESS_REDIRECT_URL=_sanitize_redirect_template(
            override.get("SUCCESS_REDIRECT_URL", os.getenv("SUCCESS_REDIRECT_URL", ""))
        ),
        SUCCESS_REDIRECT_DELAY=max(
            0,
            int(override.get("SUCCESS_REDIRECT_DELAY", _env_int("SUCCESS_REDIRECT_DELAY", 3))),
        ),
    )

    api_key = override.get("BAIDU_API_KEY", os.getenv("BAIDU_API_KEY", ""))
    secret_key_baidu = override.get("BAIDU_SECRET_KEY", os.getenv("BAIDU_SECRET_KEY", ""))
    config_file = override.get("CONFIG_FILE") or resolve_default_config_path()

    token_store = TokenStore(config_file, legacy_path=base_dir / "BaiduYunTransfer.conf")
    client = override.get("BAIDU_CLIENT") or BaiduPanClient(
        api_key=api_key,
        secret_key=secret_key_baidu,
        token_store=token_store,
    )
    task_manager = TaskManager(
        client=client,
        max_workers=max(1, int(override.get("MAX_WORKERS", _env_int("MAX_WORKERS", 3)))),
    )

    app.extensions["baidu_client"] = client
    app.extensions["task_manager"] = task_manager

    asset_hasher = hashlib.sha256()
    for asset_name in ("style.css", "app.js"):
        asset_path = base_dir / "static" / asset_name
        if asset_path.exists():
            asset_hasher.update(asset_path.read_bytes())
    asset_version = asset_hasher.hexdigest()[:10]

    def get_csrf_token() -> str:
        token = session.get("_csrf_token")
        if not token:
            token = secrets.token_hex(32)
            session["_csrf_token"] = token
        return token

    def verify_csrf() -> None:
        expected = session.get("_csrf_token")
        provided = request.form.get("csrf_token") or request.headers.get("X-CSRF-Token")
        if not provided:
            json_body = request.get_json(silent=True)
            if isinstance(json_body, dict):
                provided = json_body.get("csrf_token")
        if not expected or not provided or not _secure_equals(expected, provided):
            abort(400, description="CSRF 校验失败，请刷新页面后重试")

    def is_admin_authenticated() -> bool:
        return bool(session.get("is_admin"))

    def get_client_id() -> str:
        client_id = session.get("_client_id")
        if not client_id:
            client_id = secrets.token_hex(16)
            session["_client_id"] = client_id
        return str(client_id)

    def get_visible_owner_filter() -> str | None:
        return None if is_admin_authenticated() else get_client_id()

    def require_admin(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            if not is_admin_authenticated():
                if request.path.startswith("/api/"):
                    return jsonify({"error": "请先登录管理员账号"}), 401
                return redirect(url_for("login", next=request.path))
            return view(*args, **kwargs)

        return wrapped

    def require_transfer_access(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            if not app.config["PUBLIC_TRANSFER_ACCESS"] and not is_admin_authenticated():
                if request.path.startswith("/api/"):
                    return jsonify({"error": "请先登录管理员账号"}), 401
                return redirect(url_for("login", next=request.path))
            return view(*args, **kwargs)

        return wrapped

    @app.before_request
    def prepare_request() -> None:
        g.csp_nonce = secrets.token_urlsafe(16)
        if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
            verify_csrf()

    @app.after_request
    def apply_security_headers(response):
        nonce = getattr(g, "csp_nonce", "")
        csp = "; ".join(
            [
                f"script-src 'nonce-{nonce}' 'strict-dynamic' 'report-sample'",
                "style-src 'self'",
                "img-src 'self' data:",
                "connect-src 'self'",
                "object-src 'none'",
                "base-uri 'none'",
                "frame-ancestors 'none'",
                "form-action 'self'",
                "require-trusted-types-for 'script'",
            ]
        )
        response.headers["Content-Security-Policy"] = csp
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["Permissions-Policy"] = "camera=(), geolocation=(), microphone=()"
        response.headers["Cross-Origin-Opener-Policy"] = "same-origin-allow-popups"
        response.headers["Cross-Origin-Resource-Policy"] = "same-origin"
        return response

    @app.context_processor
    def inject_globals() -> dict[str, Any]:
        return {
            "csrf_token": get_csrf_token(),
            "csp_nonce": getattr(g, "csp_nonce", ""),
            "is_admin": is_admin_authenticated(),
            "public_transfer_access": app.config["PUBLIC_TRANSFER_ACCESS"],
            "asset_version": asset_version,
        }

    def _safe_next_url(candidate: str | None) -> str:
        # Browsers treat "\\" like "/", so "/\\host" would leave the site
        if (
            candidate
            and candidate.startswith("/")
            and not candidate.startswith("//")
            and "\\" not in candidate
            and not any(ord(ch) < 0x20 for ch in candidate)
        ):
            return candidate
        return url_for("index")

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if is_admin_authenticated():
            return redirect(url_for("index"))

        next_url = _safe_next_url(request.args.get("next") or request.form.get("next"))
        if request.method == "POST":
            password = request.form.get("password", "")
            if _secure_equals(password, app.config["ADMIN_PASSWORD"]):
                session["is_admin"] = True
                session["_csrf_token"] = secrets.token_hex(32)
                flash("登录成功", "success")
                return redirect(next_url)
            flash("管理员密码错误", "error")

        return render_template("login.html", next_url=next_url)

    @app.route("/logout", methods=["POST"])
    def logout():
        session.clear()
        response = redirect(url_for("login"))
        # No "cookies" directive: it would also wipe cookies of sibling subdomains.
        # session.clear() above already expires this app's own session cookie.
        response.headers["Clear-Site-Data"] = '"storage", "cache"'
        return response

    @app.route("/health")
    def health():
        status = client.get_auth_status()
        return jsonify({"status": "ok", "configured": status["configured"], "authorized": status["authorized"]})

    @app.route("/auth", methods=["GET", "POST"])
    @require_admin
    def auth():
        auth_status = client.get_auth_status()
        auth_url = client.get_authorize_url(display="popup") if client.is_configured else ""

        if request.method == "POST":
            code = (request.form.get("auth_code") or "").strip()
            if not code:
                flash("请输入授权码", "error")
                return render_template("auth.html", auth_url=auth_url, auth_status=auth_status)

            try:
                client.exchange_code_for_token(code)
                flash("百度网盘授权成功，现在可以开始转存文件了。", "success")
                return redirect(url_for("index"))
            except BaiduTransferError as exc:
                flash(str(exc), "error")
                return render_template("auth.html", auth_url=auth_url, auth_status=auth_status)

        return render_template("auth.html", auth_url=auth_url, auth_status=auth_status)

    @app.route("/clear-auth", methods=["GET", "POST"])
    @require_admin
    def clear_auth():
        if request.method == "POST":
            password = request.form.get("password", "")
            if not _secure_equals(password, app.config["ADMIN_PASSWORD"]):
                flash("管理员密码错误", "error")
                return render_template("clear_auth.html")

            client.clear_auth()
            flash("授权信息已清除，请重新完成百度网盘授权。", "success")
            return redirect(url_for("auth"))

        return render_template("clear_auth.html")

    def _enqueue_from_payload(
        share_input: str,
        password: str,
        rename_raw: str,
    ) -> tuple[list[TransferTask], str, str | None]:
        auth_status = client.get_auth_status()
        if not auth_status["configured"]:
            return [], "", "服务端未配置 BAIDU_API_KEY / BAIDU_SECRET_KEY，请先检查环境变量。"
        if not auth_status["authorized"]:
            return [], "", "当前尚未完成百度网盘授权，请先前往“授权管理”页面完成授权。"

        base_path = normalize_save_path(app.config["DEFAULT_SAVE_PATH"])

        parsed_links = parse_share_text(share_input, default_password=password)
        if not parsed_links:
            return [], "", "未识别到有效的百度网盘分享链接（仅支持 pan.baidu.com / yun.baidu.com）。"

        new_names = [line.strip() for line in (rename_raw or "").splitlines() if line.strip()]
        if new_names and len(parsed_links) > 1:
            return [], "", "批量转存多条链接时不支持同时指定重命名列表，请留空重命名字段或单条提交。"

        owner_id = get_client_id()
        tasks: list[TransferTask] = []
        for item in parsed_links:
            target_path, subdir = build_share_save_path(base_path, item.surl or item.url)
            task_redirect = _build_redirect_url(
                app.config["SUCCESS_REDIRECT_URL"],
                target_path,
                subdir=subdir,
            )
            task_folder_url = task_redirect or _build_baidu_folder_url(target_path)
            tasks.append(
                task_manager.submit(
                    share_link=item.url,
                    password=item.password,
                    save_path=target_path,
                    new_names=new_names if len(parsed_links) == 1 else [],
                    redirect_url=task_redirect,
                    folder_url=task_folder_url,
                    owner_id=owner_id,
                )
            )

        if len(tasks) == 1:
            batch_redirect = tasks[0].redirect_url
        else:
            batch_redirect = _build_redirect_url(
                app.config["SUCCESS_REDIRECT_URL"],
                base_path,
                subdir="",
            )
        return tasks, batch_redirect, None

    @app.route("/", methods=["GET", "POST"])
    @require_transfer_access
    def index():
        auth_status = client.get_auth_status()
        form_values = {
            "share_input": "",
            "password": "",
            "rename_list": "",
        }

        if request.method == "POST":
            form_values["share_input"] = (request.form.get("share_input") or "").strip()
            form_values["password"] = (request.form.get("password") or "").strip()
            form_values["rename_list"] = (request.form.get("rename_list") or "").strip()

            tasks, _, error = _enqueue_from_payload(
                share_input=form_values["share_input"],
                password=form_values["password"],
                rename_raw=form_values["rename_list"],
            )
            if error:
                flash(error, "error")
            else:
                flash(f"已提交 {len(tasks)} 个转存任务，可在下方实时查看执行结果。", "success")
                return redirect(url_for("index"))

        return render_template(
            "index.html",
            auth_status=auth_status,
            auth_updated_at=_format_ts(auth_status["updated_at"]),
            form_values=form_values,
            base_save_path=app.config["DEFAULT_SAVE_PATH"],
            tasks=task_manager.list_tasks(owner_id=get_visible_owner_filter()),
            success_redirect_url=_build_redirect_url(
                app.config["SUCCESS_REDIRECT_URL"],
                app.config["DEFAULT_SAVE_PATH"],
            ),
            success_redirect_delay=app.config["SUCCESS_REDIRECT_DELAY"],
        )

    @app.route("/api/transfer", methods=["POST"])
    @require_transfer_access
    def api_transfer():
        body = request.get_json(silent=True)
        if body is None:
            body = request.form
        elif not isinstance(body, dict):
            return jsonify({"error": "请求体必须是 JSON 对象"}), 400

        def _text_field(*names: str) -> str:
            for name in names:
                value = body.get(name)
                if value:
                    return value.strip() if isinstance(value, str) else str(value).strip()
            return ""

        tasks, batch_redirect, error = _enqueue_from_payload(
            share_input=_text_field("share_input", "share_link"),
            password=_text_field("password"),
            rename_raw=_text_field("rename_list"),
        )
        if error:
            return jsonify({"error": error}), 400

        return (
            jsonify(
                {
                    "tasks": [task.to_dict() for task in tasks],
                    "redirect_url": batch_redirect,
                    "redirect_delay": app.config["SUCCESS_REDIRECT_DELAY"],
                }
            ),
            202,
        )

    @app.route("/api/tasks", methods=["GET"])
    @require_transfer_access
    def api_list_tasks():
        return jsonify({"tasks": task_manager.list_tasks(owner_id=get_visible_owner_filter())})

    @app.route("/api/tasks/<task_id>", methods=["GET"])
    @require_transfer_access
    def api_get_task(task_id: str):
        task = task_manager.get(task_id, owner_id=get_visible_owner_filter())
        if task is None:
            return jsonify({"error": "任务不存在"}), 404
        return jsonify({"task": task})

    return app


app = create_app()

if __name__ == "__main__":
    host = os.getenv("HOST", "127.0.0.1")
    port = int(os.getenv("PORT", "5000"))
    app.run(debug=False, host=host, port=port)
