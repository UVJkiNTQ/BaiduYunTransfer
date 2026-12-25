"""Integration tests for the Flask WebUI (bdwebui.py)."""

from __future__ import annotations

import re
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from baidu_transfer import BaiduPanClient, TokenInfo, TokenStore, TransferResult, compute_share_subdir
from bdwebui import create_app


def _extract_csrf(html: str) -> str:
    match = re.search(r'name="csrf_token"\s+value="([^"]+)"', html)
    assert match, "CSRF token not found in rendered HTML"
    return match.group(1)


@pytest.fixture()
def fake_client(tmp_path: Path):
    store = TokenStore(tmp_path / "token.json")
    store.save(TokenInfo("acc_token", "ref_token", int(time.time())))
    client = BaiduPanClient("key", "secret", token_store=store, session=MagicMock())
    client.transfer = MagicMock(
        return_value=TransferResult(
            success=True,
            share_link="https://pan.baidu.com/s/1_opp4V8INy522XK-TKh7QQ",
            save_path="/测试目录",
            files=["/测试目录/demo.mp4"],
            logs=["检查授权状态...", "转存成功，共 1 个项目"],
        )
    )
    return client


@pytest.fixture()
def app_instance(tmp_path: Path, fake_client):
    app = create_app(
        {
            "SECRET_KEY": "test-flask-secret",
            "ADMIN_PASSWORD": "super-secret-password",
            "CONFIG_FILE": tmp_path / "token.json",
            "BAIDU_API_KEY": "key",
            "BAIDU_SECRET_KEY": "secret",
            "BAIDU_CLIENT": fake_client,
            "PUBLIC_TRANSFER_ACCESS": False,
        }
    )
    app.config["TESTING"] = True
    yield app
    app.extensions["task_manager"].shutdown()


def _login(client, password: str = "super-secret-password"):
    res = client.get("/login")
    csrf = _extract_csrf(res.get_data(as_text=True))
    return client.post(
        "/login",
        data={"csrf_token": csrf, "password": password},
        follow_redirects=False,
    )


def test_health_and_security_headers(app_instance):
    client = app_instance.test_client()
    res = client.get("/health")
    assert res.status_code == 200
    assert res.get_json() == {"status": "ok", "configured": True, "authorized": True}
    assert res.headers["X-Frame-Options"] == "DENY"
    assert res.headers["X-Content-Type-Options"] == "nosniff"
    assert "frame-ancestors 'none'" in res.headers["Content-Security-Policy"]
    assert "require-trusted-types-for 'script'" in res.headers["Content-Security-Policy"]


def test_unauthenticated_access_is_blocked_by_default(app_instance):
    client = app_instance.test_client()
    assert client.get("/").status_code == 302
    assert "/login" in client.get("/").headers["Location"]
    assert client.get("/auth").status_code == 302
    assert client.get("/api/tasks").status_code == 401


def test_csrf_protection_rejects_missing_token(app_instance):
    client = app_instance.test_client()
    client.get("/login")
    res = client.post("/login", data={"password": "super-secret-password"})
    assert res.status_code == 400


def test_login_logout_and_clear_site_data(app_instance):
    client = app_instance.test_client()
    bad = _login(client, password="wrong")
    assert bad.status_code == 200
    assert "管理员密码错误" in bad.get_data(as_text=True)

    ok = _login(client)
    assert ok.status_code == 302

    index_res = client.get("/")
    assert index_res.status_code == 200
    html = index_res.get_data(as_text=True)
    assert "已授权" in html
    csrf = _extract_csrf(html)

    logout_res = client.post("/logout", data={"csrf_token": csrf})
    assert logout_res.status_code == 302
    assert logout_res.headers.get("Clear-Site-Data") == '"storage", "cache"'


def test_auth_post_error_preserves_auth_url(app_instance):
    client = app_instance.test_client()
    _login(client)

    get_res = client.get("/auth")
    csrf = _extract_csrf(get_res.get_data(as_text=True))

    post_res = client.post("/auth", data={"csrf_token": csrf, "auth_code": ""})
    body = post_res.get_data(as_text=True)
    assert post_res.status_code == 200
    assert "openapi.baidu.com/oauth/2.0/authorize" in body


def test_api_batch_transfer_and_task_polling(app_instance, fake_client):
    client = app_instance.test_client()
    _login(client)
    csrf = _extract_csrf(client.get("/").get_data(as_text=True))

    res = client.post(
        "/api/transfer",
        json={
            "share_input": (
                "链接: https://pan.baidu.com/s/1_opp4V8INy522XK-TKh7QQ 提取码: 1tvp\n"
                "https://pan.baidu.com/s/1SecondLink?pwd=abcd"
            ),
            "save_path": "/测试目录",
        },
        headers={"X-CSRF-Token": csrf},
    )
    assert res.status_code == 202
    tasks = res.get_json()["tasks"]
    assert len(tasks) == 2

    # Wait briefly for background worker to finish both tasks
    deadline = time.time() + 3.0
    final_tasks = []
    while time.time() < deadline:
        poll = client.get("/api/tasks").get_json()["tasks"]
        if all(t["status"] in {"success", "failed"} for t in poll):
            final_tasks = poll
            break
        time.sleep(0.05)

    assert len(final_tasks) == 2
    assert all(t["status"] == "success" for t in final_tasks)
    assert final_tasks[0]["files"] == ["/测试目录/demo.mp4"]
    assert all(
        t["folder_url"].startswith("https://pan.baidu.com/disk/main#/index?category=all&path=")
        for t in final_tasks
    )
    assert fake_client.transfer.call_count == 2


def test_api_rejects_non_baidu_url(app_instance):
    client = app_instance.test_client()
    _login(client)
    csrf = _extract_csrf(client.get("/").get_data(as_text=True))

    res = client.post(
        "/api/transfer",
        json={"share_input": "http://127.0.0.1:8080/internal"},
        headers={"X-CSRF-Token": csrf},
    )
    assert res.status_code == 400
    assert "未识别到有效的百度网盘分享链接" in res.get_json()["error"]


def test_public_transfer_access_mode_still_protects_admin_routes(tmp_path: Path, fake_client):
    app = create_app(
        {
            "SECRET_KEY": "test-flask-secret",
            "ADMIN_PASSWORD": "admin-password",
            "CONFIG_FILE": tmp_path / "token.json",
            "BAIDU_API_KEY": "key",
            "BAIDU_SECRET_KEY": "secret",
            "BAIDU_CLIENT": fake_client,
            "PUBLIC_TRANSFER_ACCESS": True,
        }
    )
    try:
        client = app.test_client()
        assert client.get("/").status_code == 200
        assert client.get("/auth").status_code == 302
        assert client.get("/clear-auth").status_code == 302
    finally:
        app.extensions["task_manager"].shutdown()


def test_success_redirect_url_substitution_and_validation(tmp_path: Path, fake_client):
    app = create_app(
        {
            "SECRET_KEY": "test-flask-secret",
            "ADMIN_PASSWORD": "admin-password",
            "CONFIG_FILE": tmp_path / "token.json",
            "BAIDU_API_KEY": "key",
            "BAIDU_SECRET_KEY": "secret",
            "BAIDU_CLIENT": fake_client,
            "PUBLIC_TRANSFER_ACCESS": True,
            "SUCCESS_REDIRECT_URL": "https://alist.example.com{path}",
            "SUCCESS_REDIRECT_DELAY": 5,
        }
    )
    try:
        client = app.test_client()
        html = client.get("/").get_data(as_text=True)
        assert "https://alist.example.com/%E8%BD%AC%E5%AD%98%E6%96%87%E4%BB%B6" in html
        assert 'name="save_path"' not in html
        assert "/static/app.js?v=" in html
        assert "/static/style.css?v=" in html
        csrf = _extract_csrf(html)

        expected_subdir = compute_share_subdir("_opp4V8INy522XK-TKh7QQ")
        res = client.post(
            "/api/transfer",
            json={
                "share_input": "https://pan.baidu.com/s/1_opp4V8INy522XK-TKh7QQ?pwd=1tvp",
                "save_path": "/试图篡改路径",
            },
            headers={"X-CSRF-Token": csrf},
        )
        assert res.status_code == 202
        payload = res.get_json()
        assert payload["tasks"][0]["save_path"] == f"/转存文件/{expected_subdir}"
        assert payload["redirect_url"] == f"https://alist.example.com/%E8%BD%AC%E5%AD%98%E6%96%87%E4%BB%B6/{expected_subdir}"
        assert payload["redirect_delay"] == 5
        assert payload["tasks"][0]["redirect_url"] == payload["redirect_url"]
        assert payload["tasks"][0]["folder_url"] == payload["redirect_url"]

        # Batch submission redirects to base /转存文件 while each task keeps its own CRC32 subdir
        batch_res = client.post(
            "/api/transfer",
            json={
                "share_input": (
                    "https://pan.baidu.com/s/1_opp4V8INy522XK-TKh7QQ?pwd=1tvp\n"
                    "https://pan.baidu.com/s/1AnotherShareLink?pwd=abcd"
                )
            },
            headers={"X-CSRF-Token": csrf},
        )
        assert batch_res.status_code == 202
        batch_payload = batch_res.get_json()
        assert len(batch_payload["tasks"]) == 2
        assert batch_payload["redirect_url"] == "https://alist.example.com/%E8%BD%AC%E5%AD%98%E6%96%87%E4%BB%B6"
        assert batch_payload["tasks"][0]["save_path"] != batch_payload["tasks"][1]["save_path"]
    finally:
        app.extensions["task_manager"].shutdown()


def test_invalid_redirect_url_scheme_is_rejected(tmp_path: Path, fake_client):
    app = create_app(
        {
            "SECRET_KEY": "test-flask-secret",
            "ADMIN_PASSWORD": "admin-password",
            "CONFIG_FILE": tmp_path / "token.json",
            "BAIDU_API_KEY": "key",
            "BAIDU_SECRET_KEY": "secret",
            "BAIDU_CLIENT": fake_client,
            "PUBLIC_TRANSFER_ACCESS": True,
            "SUCCESS_REDIRECT_URL": "javascript:alert(1)",
        }
    )
    try:
        assert app.config["SUCCESS_REDIRECT_URL"] == ""
    finally:
        app.extensions["task_manager"].shutdown()


def test_tasks_are_isolated_per_submitter_and_visible_to_admin(tmp_path: Path, fake_client):
    app = create_app(
        {
            "SECRET_KEY": "test-flask-secret",
            "ADMIN_PASSWORD": "admin-password",
            "CONFIG_FILE": tmp_path / "token.json",
            "BAIDU_API_KEY": "key",
            "BAIDU_SECRET_KEY": "secret",
            "BAIDU_CLIENT": fake_client,
            "PUBLIC_TRANSFER_ACCESS": True,
        }
    )
    try:
        user_a = app.test_client()
        user_b = app.test_client()
        admin = app.test_client()

        csrf_a = _extract_csrf(user_a.get("/").get_data(as_text=True))
        res_a = user_a.post(
            "/api/transfer",
            json={"share_input": "https://pan.baidu.com/s/1UserALinkOnly?pwd=aaaa"},
            headers={"X-CSRF-Token": csrf_a},
        )
        assert res_a.status_code == 202
        task_a_id = res_a.get_json()["tasks"][0]["id"]

        csrf_b = _extract_csrf(user_b.get("/").get_data(as_text=True))
        res_b = user_b.post(
            "/api/transfer",
            json={"share_input": "https://pan.baidu.com/s/1UserBLinkOnly?pwd=bbbb"},
            headers={"X-CSRF-Token": csrf_b},
        )
        assert res_b.status_code == 202
        task_b_id = res_b.get_json()["tasks"][0]["id"]

        # User A only sees task A
        list_a = [t["id"] for t in user_a.get("/api/tasks").get_json()["tasks"]]
        assert list_a == [task_a_id]
        assert user_a.get(f"/api/tasks/{task_a_id}").status_code == 200
        assert user_a.get(f"/api/tasks/{task_b_id}").status_code == 404
        html_a = user_a.get("/").get_data(as_text=True)
        assert task_a_id in html_a
        assert task_b_id not in html_a

        # User B only sees task B
        list_b = [t["id"] for t in user_b.get("/api/tasks").get_json()["tasks"]]
        assert list_b == [task_b_id]
        assert user_b.get(f"/api/tasks/{task_a_id}").status_code == 404

        # Admin sees both tasks
        _login(admin, password="admin-password")
        list_admin = {t["id"] for t in admin.get("/api/tasks").get_json()["tasks"]}
        assert list_admin == {task_a_id, task_b_id}
        assert admin.get(f"/api/tasks/{task_a_id}").status_code == 200
        assert admin.get(f"/api/tasks/{task_b_id}").status_code == 200
    finally:
        app.extensions["task_manager"].shutdown()
