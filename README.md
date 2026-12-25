# BaiduYunTransfer

基于百度网盘开放平台 OAuth 2.0 接口的分享链接转存工具，支持命令行（CLI）与现代化 WebUI（含 Docker / Gunicorn 部署），无需担心 Web Cookie 过期或频繁验证码。

## 主要特性

- **统一核心引擎（`baidu_transfer.py`）**：
  - 全链路 HTTPS 与请求超时控制，复用 `requests.Session`。
  - 严格的百度域名校验（仅允许 `pan.baidu.com` / `yun.baidu.com`），防止 SSRF。
  - 支持直接解析 `/s/1...` 短链（含 `_`、`-` 字符）、`/share/init?surl=...` 长链及公开无提取码分享。
  - 支持完整百度网盘分享文案智能识别与**多行批量转存**。
  - 分享根目录自动分页拉取（突破单页 100 项限制），批量重命名使用安全 JSON 序列化。
  - Token 原子持久化（`0600` 权限、线程锁并发保护、兼容读取旧版 `BaiduYunTransfer.conf`），支持 27 天主动续期与遇到 `errno=-6` 时被动自动续期重试。
- **WebUI（`bdwebui.py`）**：
  - 静态 Jinja2 模板，支持浅色/深色系统主题自适应与移动端响应式表格。
  - 实时任务状态轮询、成功文件列表、失败错误详情与可展开执行日志。
  - 管理员会话认证、全站 CSRF 防护、CSP Nonce 与安全响应头；可通过 `PUBLIC_TRANSFER_ACCESS=true` 开放访客转存（授权管理仍受管理员保护，方便配合 AList 等场景）。
- **命令行（`BaiduYunTransfer.py`）**：支持 `argparse` 传参、从文件批量导入链接、交互式授权与重命名。

---

## 准备工作：获取应用凭证

请前往 [百度网盘开放平台文档](https://pan.baidu.com/union/document/entrance) 创建应用，获取 `API Key`（`BAIDU_API_KEY`）与 `Secret Key`（`BAIDU_SECRET_KEY`）。

> 出于安全考虑，源码中不再内置硬编码密钥，请务必通过环境变量或命令行参数提供您自己的密钥。

---

## 环境变量说明

可参考 [.env.example](.env.example)：

| 变量名 | 默认值 | 说明 |
| --- | --- | --- |
| `BAIDU_API_KEY` | 无（必填） | 百度网盘开放平台 API Key |
| `BAIDU_SECRET_KEY` | 无（必填） | 百度网盘开放平台 Secret Key |
| `ADMIN_PASSWORD` | 随机生成 | WebUI 管理员密码（未设置时在启动日志中打印） |
| `FLASK_SECRET_KEY` | 随机生成 | Flask Session 签名密钥（生产环境请显式设置） |
| `DEFAULT_SAVE_PATH` | `/转存文件` | WebUI 固定转存根目录（不可在前端修改；每条分享链接会自动在该目录下创建 8 位 CRC32 子目录） |
| `DATA_DIR` | `./data` | 持久化数据目录（Token 保存在 `token.json`） |
| `PUBLIC_TRANSFER_ACCESS` | `false` | 设为 `true` 时允许未登录用户直接提交转存，`/auth` 与 `/clear-auth` 仍需管理员登录 |
| `SESSION_COOKIE_SECURE` | `false` | 仅在 HTTPS 环境下设为 `true`（启用 `Secure` 与 `__Host-session`） |
| `SUCCESS_REDIRECT_URL` | 空（不跳转） | 转存成功后自动跳转的目标 URL（如 AList 共享目录），支持 `{path}` 与 `{subdir}` 占位符 |
| `SUCCESS_REDIRECT_DELAY` | `3` | 转存成功后自动跳转倒计时秒数（设为 `0` 表示立即跳转；失败时会停留在页面展示错误） |

---

## 方式一：Docker Compose 部署 WebUI（推荐）

```bash
cp .env.example .env
# 编辑 .env 填入 BAIDU_API_KEY、BAIDU_SECRET_KEY、ADMIN_PASSWORD 与 FLASK_SECRET_KEY
mkdir -p data && sudo chown 1000:1000 data   # 容器以非 root 用户（UID 1000）运行，数据目录必须可写
docker compose up -d --build
```

或直接使用 `docker run`（务必挂载 `/app/data` 以持久化授权 Token）：

```bash
docker build -t baidu-yun-transfer .
docker run -d \
  --name baidu-yun-transfer \
  -p 5000:5000 \
  -v $(pwd)/data:/app/data \
  -e BAIDU_API_KEY=your_api_key \
  -e BAIDU_SECRET_KEY=your_secret_key \
  -e ADMIN_PASSWORD=your_admin_password \
  -e FLASK_SECRET_KEY=your_flask_secret_key \
  baidu-yun-transfer
```

启动后访问 `http://localhost:5000`：
1. 使用管理员密码登录；
2. 点击「前往授权」完成一次百度网盘 OAuth 2.0 授权；
3. 在工作台粘贴分享链接或完整分享文案（支持多行批量转存）即可实时查看转存结果。

---

## 方式二：本地 Python 运行

```bash
pip install -r requirements.txt
```

### 运行 WebUI

```bash
export BAIDU_API_KEY="your_api_key"
export BAIDU_SECRET_KEY="your_secret_key"
export ADMIN_PASSWORD="your_password"
export FLASK_SECRET_KEY="your_secret_key"

gunicorn --workers 1 --threads 4 --bind 0.0.0.0:5000 bdwebui:app
```

### 使用命令行 CLI

```bash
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
