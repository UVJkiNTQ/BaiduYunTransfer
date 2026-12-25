"""Unit tests for core baidu_transfer module and CLI."""

from __future__ import annotations

import json
import stat
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import BaiduYunTransfer as cli
from baidu_transfer import (
    BaiduPanClient,
    BaiduTransferError,
    TokenInfo,
    TokenStore,
    build_share_save_path,
    compute_share_subdir,
    extract_surl_from_url,
    normalize_save_path,
    parse_share_text,
    validate_baidu_share_url,
)


def _mock_response(payload: dict, status_code: int = 200, headers: dict | None = None):
    resp = MagicMock()
    resp.status_code = status_code
    resp.headers = headers or {}
    resp.json.return_value = payload
    return resp


class TestParsingAndValidation:
    def test_extract_surl_handles_underscore_and_hyphen_prefixes(self):
        assert extract_surl_from_url("https://pan.baidu.com/s/1_opp4V8INy522XK-TKh7QQ") == "_opp4V8INy522XK-TKh7QQ"
        assert extract_surl_from_url("https://pan.baidu.com/s/1-abc_123") == "-abc_123"
        assert extract_surl_from_url("https://pan.baidu.com/share/init?surl=_abc-123&pwd=1tvp") == "_abc-123"

    def test_validate_url_blocks_ssrf_hosts(self):
        with pytest.raises(BaiduTransferError):
            validate_baidu_share_url("http://127.0.0.1:8080/admin")
        with pytest.raises(BaiduTransferError):
            validate_baidu_share_url("http://169.254.169.254/latest/meta-data/")
        with pytest.raises(BaiduTransferError):
            validate_baidu_share_url("https://pan.baidu.com.evil.com/s/1abc")
        with pytest.raises(BaiduTransferError):
            validate_baidu_share_url("file:///etc/passwd")

        assert validate_baidu_share_url("http://pan.baidu.com/s/1abc#frag") == "https://pan.baidu.com/s/1abc"

    def test_parse_share_text_single_query_pwd_and_trailing_params(self):
        parsed = parse_share_text("https://pan.baidu.com/s/1LGDt_UQfdyQ9ga04bsnLKg?pwd=tgn9&from=share#top")
        assert len(parsed) == 1
        assert parsed[0].url == "https://pan.baidu.com/s/1LGDt_UQfdyQ9ga04bsnLKg?from=share"
        assert parsed[0].surl == "LGDt_UQfdyQ9ga04bsnLKg"
        assert parsed[0].password == "tgn9"

        glued = parse_share_text("分享链接https://pan.baidu.com/s/1abc_123?pwd=xy89，请尽快保存")
        assert len(glued) == 1
        assert glued[0].url == "https://pan.baidu.com/s/1abc_123"
        assert glued[0].surl == "abc_123"
        assert glued[0].password == "xy89"

        bilingual = parse_share_text("网盘链接 Link：https://pan.baidu.com/s/1dDRNPSzQnUacwefR_kNPwQ 提取码 Code：g6a3")
        assert len(bilingual) == 1
        assert bilingual[0].surl == "dDRNPSzQnUacwefR_kNPwQ"
        assert bilingual[0].password == "g6a3"

    def test_parse_share_text_multiline_chinese_snippets_and_public_link(self):
        text = (
            "链接: https://pan.baidu.com/s/1_opp4V8INy522XK-TKh7QQ 提取码: 1tvp 复制这段内容后打开百度网盘\n"
            "https://yun.baidu.com/share/init?surl=abcXYZ_-9 密码：ab12\n"
            "公开分享 https://pan.baidu.com/s/1PublicShareOnly\n"
        )
        parsed = parse_share_text(text)
        assert len(parsed) == 3
        assert parsed[0].surl == "_opp4V8INy522XK-TKh7QQ"
        assert parsed[0].password == "1tvp"
        assert parsed[1].surl == "abcXYZ_-9"
        assert parsed[1].password == "ab12"
        assert parsed[2].surl == "PublicShareOnly"
        assert parsed[2].password == ""

    def test_normalize_save_path(self):
        assert normalize_save_path("转存测试/") == "/转存测试"
        assert normalize_save_path("///a//b///") == "/a/b"
        assert normalize_save_path("") == "/转存文件"
        assert normalize_save_path("/") == "/"
        with pytest.raises(BaiduTransferError):
            normalize_save_path("/a/../secret")

    def test_compute_share_subdir_and_build_save_path(self):
        sub1 = compute_share_subdir("_opp4V8INy522XK-TKh7QQ")
        sub2 = compute_share_subdir("_opp4V8INy522XK-TKh7QQ")
        assert sub1 == sub2
        assert len(sub1) == 8
        assert all(c in "0123456789abcdef" for c in sub1)

        full_path, subdir = build_share_save_path("/转存文件", "_opp4V8INy522XK-TKh7QQ")
        assert subdir == sub1
        assert full_path == f"/转存文件/{sub1}"


class TestTokenStore:
    def test_save_load_json_and_permissions(self, tmp_path: Path):
        token_file = tmp_path / "data" / "token.json"
        store = TokenStore(token_file)
        original = TokenInfo(access_token="acc_123", refresh_token="ref_456", updated_at=1700000000)
        store.save(original)

        loaded = store.load()
        assert loaded == original
        mode = stat.S_IMODE(token_file.stat().st_mode)
        assert mode == 0o600

    def test_backward_compat_reads_legacy_conf(self, tmp_path: Path):
        legacy = tmp_path / "BaiduYunTransfer.conf"
        legacy.write_text(
            "[access_token]\nlegacy_acc\n[refresh_token]\nlegacy_ref\n[update_time]\n1700000123\n",
            encoding="utf-8",
        )
        store = TokenStore(tmp_path / "token.json", legacy_path=legacy)
        loaded = store.load()
        assert loaded == TokenInfo("legacy_acc", "legacy_ref", 1700000123)


class TestBaiduPanClient:
    def _make_client(self, tmp_path: Path, token: TokenInfo | None = None):
        store = TokenStore(tmp_path / "token.json")
        if token is not None:
            store.save(token)
        session = MagicMock()
        session.headers = {}
        client = BaiduPanClient("test_key", "test_secret", token_store=store, session=session, timeout=5)
        return client, session, store

    def test_exchange_code_uses_instance_credentials_and_persists(self, tmp_path: Path):
        client, session, store = self._make_client(tmp_path)
        session.request.return_value = _mock_response(
            {"access_token": "new_acc", "refresh_token": "new_ref"}
        )

        token = client.exchange_code_for_token("auth_code_1")
        assert token.access_token == "new_acc"
        assert store.load().refresh_token == "new_ref"

        _, kwargs = session.request.call_args
        assert kwargs["params"]["client_id"] == "test_key"
        assert kwargs["params"]["client_secret"] == "test_secret"
        assert kwargs["timeout"] == 5

    def test_end_to_end_transfer_pagination_https_and_json_rename(self, tmp_path: Path):
        valid_token = TokenInfo("acc_ok", "ref_ok", int(time.time()))
        client, session, _ = self._make_client(tmp_path, token=valid_token)

        # Page 1 has 2 items (we'll pass page_size via monkeypatch or simulate 100+1 items)
        page1_items = [{"fs_id": i, "server_filename": f"f{i}.txt", "isdir": 0} for i in range(1, 101)]
        page2_items = [{"fs_id": 101, "server_filename": "f101.txt", "isdir": 0}]

        session.request.side_effect = [
            # verify
            _mock_response({"errno": 0, "randsk": "abc%25def"}),
            # list page 1 (100 items -> fetches page 2)
            _mock_response({"errno": 0, "share_id": 999, "uk": 888, "list": page1_items}),
            # list page 2 (1 item -> stops)
            _mock_response({"errno": 0, "share_id": 999, "uk": 888, "list": page2_items}),
            # mkdir (-8 already exists)
            _mock_response({"errno": -8}),
            # transfer
            _mock_response({"errno": 0, "extra": {"list": [{"to": '/目标/quote"file.txt'}]}}),
            # rename
            _mock_response({"errno": 0}),
        ]

        result = client.transfer(
            share_link="https://pan.baidu.com/s/1_opp4V8INy522XK-TKh7QQ?pwd=1tvp",
            folderpath="/目标",
            new_name_list=['new"name\\1.txt'],
        )

        assert result.success is True
        assert result.files == ['/目标/quote"file.txt']
        assert result.renamed_files == [('/目标/quote"file.txt', 'new"name\\1.txt')]

        # Verify transfer call used HTTPS and passed all 101 fs_ids
        transfer_call = session.request.call_args_list[4]
        assert transfer_call.args[1].startswith("https://pan.baidu.com/")
        assert json.loads(transfer_call.kwargs["data"]["fsidlist"]) == list(range(1, 102))

        # Verify rename payload is valid JSON even with quotes and backslashes
        rename_call = session.request.call_args_list[5]
        parsed_filelist = json.loads(rename_call.kwargs["data"]["filelist"])
        assert parsed_filelist == [{"path": '/目标/quote"file.txt', "newname": 'new"name\\1.txt'}]

    def test_auto_refresh_on_errno_minus_6(self, tmp_path: Path):
        valid_token = TokenInfo("stale_acc", "ref_ok", int(time.time()))
        client, session, store = self._make_client(tmp_path, token=valid_token)

        session.request.side_effect = [
            # First mkdir attempt returns -6 (invalid access_token)
            _mock_response({"errno": -6}),
            # Refresh token succeeds
            _mock_response({"access_token": "fresh_acc", "refresh_token": "fresh_ref"}),
            # Retried mkdir succeeds
            _mock_response({"errno": 0}),
        ]

        created, new_token = client.mkdir("/新目录", valid_token)
        assert created is True
        assert new_token.access_token == "fresh_acc"
        assert store.load().access_token == "fresh_acc"

    def test_mkdir_creates_nested_directories_in_order(self, tmp_path: Path):
        valid_token = TokenInfo("acc_ok", "ref_ok", int(time.time()))
        client, session, _ = self._make_client(tmp_path, token=valid_token)
        session.request.side_effect = [
            _mock_response({"errno": -8}),  # /转存文件 already exists
            _mock_response({"errno": 0}),   # /转存文件/deadbeef created
        ]

        created, _ = client.mkdir("/转存文件/deadbeef", valid_token)
        assert created is True
        assert session.request.call_count == 2
        assert session.request.call_args_list[0].kwargs["data"]["path"] == "/转存文件"
        assert session.request.call_args_list[1].kwargs["data"]["path"] == "/转存文件/deadbeef"

    def test_public_share_skips_verify(self, tmp_path: Path):
        valid_token = TokenInfo("acc_ok", "ref_ok", int(time.time()))
        client, session, _ = self._make_client(tmp_path, token=valid_token)

        session.request.side_effect = [
            _mock_response({"errno": 0, "share_id": 10, "uk": 20, "list": [{"fs_id": 1, "server_filename": "a.zip"}]}),
            _mock_response({"errno": 0}),
            _mock_response({"errno": 0, "extra": {"list": [{"to": "/公开/a.zip"}]}}),
        ]

        result = client.transfer(
            share_link="https://pan.baidu.com/s/1PublicOnlyLink",
            password="",
            folderpath="/公开",
        )
        assert result.success is True
        assert session.request.call_count == 3  # list, mkdir, transfer (no verify)

    def test_resolve_surl_rejects_cross_host_redirect(self, tmp_path: Path):
        client, session, _ = self._make_client(tmp_path)
        session.get.return_value = _mock_response(
            {},
            status_code=302,
            headers={"location": "http://127.0.0.1/internal"},
        )
        with pytest.raises(BaiduTransferError, match="不支持的分享域名"):
            client.resolve_surl("https://pan.baidu.com/s/nonstandard")

    def test_cli_clear_auth(self, tmp_path: Path):
        cfg = tmp_path / "token.json"
        cfg.write_text('{"access_token":"a","refresh_token":"b","updated_at":1}', encoding="utf-8")
        exit_code = cli.main(["--config", str(cfg), "--clear-auth"])
        assert exit_code == 0
        assert not cfg.exists()
