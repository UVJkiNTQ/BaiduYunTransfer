# BaiduYunTransfer

基于百度网盘开放平台 OAuth 2.0 接口的分享链接转存命令行工具，无需担心 Web Cookie 过期或频繁验证码。

> WebUI（含 Docker / Gunicorn 部署）在 [`webui-refactor`](../../tree/webui-refactor) 分支维护，`master` 分支仅包含命令行工具与核心模块。

## 主要特性

- **核心引擎（`baidu_transfer.py`）**：
  - 全链路 HTTPS 与请求超时控制，复用 `requests.Session`。
  - 严格的百度域名校验（仅允许 `pan.baidu.com` / `yun.baidu.com`），防止 SSRF。
  - 支持直接解析 `/s/1...` 短链（含 `_`、`-` 字符）、`/share/init?surl=...` 长链及公开无提取码分享。
  - 支持完整百度网盘分享文案智能识别与**多行批量转存**。
  - 分享根目录自动分页拉取（突破单页 100 项限制），批量重命名使用安全 JSON 序列化。
  - Token 原子持久化（`0600` 权限、线程锁并发保护、兼容读取旧版 `BaiduYunTransfer.conf`），支持 27 天主动续期与遇到 `errno=-6` 时被动自动续期重试。
- **命令行（`BaiduYunTransfer.py`）**：支持 `argparse` 传参、从文件批量导入链接、交互式授权与重命名。

---

## 准备工作：获取应用凭证

请前往 [百度网盘开放平台文档](https://pan.baidu.com/union/document/entrance) 创建应用，获取 `API Key`（`BAIDU_API_KEY`）与 `Secret Key`（`BAIDU_SECRET_KEY`）。

> 出于安全考虑，源码中不再内置硬编码密钥，请务必通过环境变量或命令行参数提供您自己的密钥。

---

## 环境变量说明

| 变量名 | 默认值 | 说明 |
| --- | --- | --- |
| `BAIDU_API_KEY` | 无（必填） | 百度网盘开放平台 API Key |
| `BAIDU_SECRET_KEY` | 无（必填） | 百度网盘开放平台 Secret Key |
| `DEFAULT_SAVE_PATH` | `/转存文件` | 默认转存目录（可用 `-d` 覆盖） |
| `DATA_DIR` | `./data` | 持久化数据目录（Token 保存在 `token.json`） |
| `CONFIG_FILE` | 空 | 直接指定 Token 文件路径（优先于 `DATA_DIR`） |

---

## 使用方法

```bash
pip install -r requirements.txt

export BAIDU_API_KEY="your_api_key"
export BAIDU_SECRET_KEY="your_secret_key"

# 1. 首次交互式授权
python3 BaiduYunTransfer.py --auth

# 2. 单条转存（支持链接自带 ?pwd= 或直接传完整分享文案）
python3 BaiduYunTransfer.py "链接: https://pan.baidu.com/s/1_opp4V8INy522XK-TKh7QQ 提取码: 1tvp" -d /转存测试

# 3. 单条转存并重命名根目录文件/文件夹
python3 BaiduYunTransfer.py "https://pan.baidu.com/s/1xxx" -p abcd -d /资料 -r "重命名后的文件夹"

# 4. 从文本文件批量转存
python3 BaiduYunTransfer.py -f links.txt -d /批量转存

# 5. 清除本地授权
python3 BaiduYunTransfer.py --clear-auth
```

---

## 运行测试

```bash
pip install pytest
pytest -v
```
