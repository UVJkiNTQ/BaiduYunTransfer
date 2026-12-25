#!/usr/bin/env python3
"""CLI entrypoint for BaiduYunTransfer."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from baidu_transfer import (
    BaiduPanClient,
    BaiduTransferError,
    TokenStore,
    TransferResult,
    parse_share_text,
    resolve_default_config_path,
)


class BaiduYunTransfer:
    """Backward-compatible wrapper around BaiduPanClient."""

    def __init__(
        self,
        api_key: str,
        secret_key: str,
        share_link: str,
        password: str = "",
        folderpath: str = "/转存文件",
        new_name_list: list[str] | None = None,
        config_file: str | Path | None = None,
        auto_run: bool = True,
    ) -> None:
        store = TokenStore(
            Path(config_file) if config_file else resolve_default_config_path(),
            legacy_path=Path("BaiduYunTransfer.conf"),
        )
        self.client = BaiduPanClient(api_key=api_key, secret_key=secret_key, token_store=store)
        self.share_link = share_link
        self.password = password
        self.folderpath = folderpath
        self.new_name_list = list(new_name_list or [])
        self.result: TransferResult | None = None

        if auto_run:
            self.result = self.run()

    def run(self) -> TransferResult:
        def prompt_auth(auth_url: str) -> str:
            print("请访问下面的链接登录百度账号并授权，然后将授权码粘贴到此处：")
            print(auth_url)
            return input("授权码: ").strip()

        self.result = self.client.transfer(
            share_link=self.share_link,
            password=self.password,
            folderpath=self.folderpath,
            new_name_list=self.new_name_list,
            interactive_auth=prompt_auth,
            on_progress=print,
        )
        return self.result


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="BaiduYunTransfer",
        description="百度网盘分享链接 OAuth2.0 自动转存工具（支持单条与批量转存）",
    )
    parser.add_argument(
        "links",
        nargs="*",
        help="分享链接或包含链接与提取码的完整分享文本（可传多个）",
    )
    parser.add_argument(
        "-p",
        "--password",
        default="",
        help="4 位提取码（若链接中已含 ?pwd= 或分享文案已包含提取码则可省略）",
    )
    parser.add_argument(
        "-d",
        "--dir",
        dest="save_path",
        default=os.getenv("DEFAULT_SAVE_PATH", "/转存文件"),
        help="转存目标目录（默认：/转存文件 或 DEFAULT_SAVE_PATH 环境变量）",
    )
    parser.add_argument(
        "-r",
        "--rename",
        action="append",
        default=[],
        help="转存后重命名目标文件/文件夹，可多次指定（按根目录顺序一一对应）",
    )
    parser.add_argument(
        "-f",
        "--file",
        type=Path,
        help="从文本文件读取多条分享链接（每行一条或完整分享文案）",
    )
    parser.add_argument(
        "--api-key",
        default=os.getenv("BAIDU_API_KEY", ""),
        help="百度网盘开放平台 API Key（也可通过 BAIDU_API_KEY 环境变量设置）",
    )
    parser.add_argument(
        "--secret-key",
        default=os.getenv("BAIDU_SECRET_KEY", ""),
        help="百度网盘开放平台 Secret Key（也可通过 BAIDU_SECRET_KEY 环境变量设置）",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=resolve_default_config_path(),
        help="Token 配置文件路径（默认：data/token.json）",
    )
    parser.add_argument(
        "--auth",
        action="store_true",
        help="仅执行交互式 OAuth 授权",
    )
    parser.add_argument(
        "--clear-auth",
        action="store_true",
        help="清除本地保存的授权 Token",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    store = TokenStore(args.config, legacy_path=Path("BaiduYunTransfer.conf"))
    client = BaiduPanClient(
        api_key=args.api_key,
        secret_key=args.secret_key,
        token_store=store,
    )

    if args.clear_auth:
        client.clear_auth()
        print("已清除本地授权信息。")
        return 0

    if args.auth:
        try:
            url = client.get_authorize_url()
            print("请访问下面的链接完成授权，然后粘贴授权码：")
            print(url)
            code = input("授权码: ").strip()
            client.exchange_code_for_token(code)
            print("授权成功，Token 已安全保存。")
            return 0
        except BaiduTransferError as exc:
            print(f"[ERROR] {exc}", file=sys.stderr)
            return 1

    raw_chunks = list(args.links)
    if args.file:
        if not args.file.exists():
            print(f"[ERROR] 找不到链接文件：{args.file}", file=sys.stderr)
            return 1
        raw_chunks.append(args.file.read_text(encoding="utf-8"))

    combined_text = "\n".join(raw_chunks).strip()
    if not combined_text:
        parser.print_help()
        return 1

    parsed_links = parse_share_text(combined_text, default_password=args.password)
    if not parsed_links:
        print("[ERROR] 未识别到有效的百度网盘分享链接。", file=sys.stderr)
        return 1

    def prompt_auth(auth_url: str) -> str:
        print("请访问下面的链接登录百度账号并授权，然后将授权码粘贴到此处：")
        print(auth_url)
        return input("授权码: ").strip()

    failures = 0
    for index, item in enumerate(parsed_links, start=1):
        print(f"\n[{index}/{len(parsed_links)}] 开始处理：{item.url}")
        result = client.transfer(
            share_link=item.url,
            password=item.password,
            folderpath=args.save_path,
            new_name_list=args.rename if len(parsed_links) == 1 else None,
            interactive_auth=prompt_auth,
            on_progress=lambda msg: print(f"  -> {msg}"),
        )
        if result.success:
            print(f"  [OK] 已转存：{', '.join(result.files)}")
            for old_path, new_name in result.renamed_files:
                print(f"  [RENAMED] {old_path} -> {new_name}")
        else:
            failures += 1
            print(f"  [FAILED] {result.error}", file=sys.stderr)

    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
