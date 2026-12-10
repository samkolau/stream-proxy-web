# Stream Proxy Web

基于原始 Python 代理测速脚本改造的私有网页控制台。支持在网页输入直播源 URL、代理列表、请求头，并实时查看测试排名。

## 功能

- 用户名 + 密码登录，不提供注册入口
- URLs / Proxies 多行文本输入，支持 `#` 注释行
- SOCKS5、SOCKS5H、HTTP、HTTPS 代理
- User-Agent、Referer、Origin、Cookie、自定义 Headers
- User-Agent 留空时由浏览器传递当前 `navigator.userAgent`
- MPD / M3U8 自动识别
- 多代理并发、每个代理依次测试所有直播源
- 可调超时、并发数、单源最大读取量、重定向；默认值沿用原脚本：超时 2 秒、并发 20、单源读取上限 2 MB、允许重定向
- 实时进度和排名
- 下载 `success.txt` / `results.txt`

## 重要说明

1. 此应用按单个管理员实例设计，不开放用户注册。
2. 生产环境请使用 HTTPS + Apache 反向代理；不要把 Flask / Gunicorn 的 5000 端口直接暴露到公网。
3. 建议 `workers=1`。任务状态保存在进程内存中，多 Gunicorn worker 会造成状态不一致。
4. `success.txt` 和 `results.txt` 包含原始代理地址，可能带有代理用户名/密码。`data/runs/` 已加入 `.gitignore`，不要提交到 GitHub。
5. 停止任务是协作式停止：正在进行的网络请求会在超时或返回后退出。
6. 当前版本没有任务队列或多用户隔离，适合个人自用的单实例部署。
7. 仅对你有权访问和测试的直播源、代理及服务进行检测。请控制并发，遵守服务商条款。

## 本地运行（测试）

```bash
python3 -m venv venv
. venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

编辑 `.env`，生成密码哈希：

```bash
python -c "from werkzeug.security import generate_password_hash; print(generate_password_hash('换成你的强密码'))"
```

将输出填入 `APP_PASSWORD_HASH`，并将 `SECRET_KEY` 改为随机值：

```bash
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

仅本地 HTTP 测试时，把 `COOKIE_SECURE=0`，然后：

```bash
set -a
. ./.env
set +a
python app.py
```

访问 `http://127.0.0.1:5000`。

## Ubuntu VPS 部署（Apache + Gunicorn）

以下以 `/var/www/stream-proxy-web`、系统用户 `ubuntu` 为例。按实际情况修改路径和用户名。

### 1. 安装依赖

```bash
sudo apt update
sudo apt install -y python3-venv python3-pip apache2 git
sudo mkdir -p /var/www/stream-proxy-web
sudo chown -R ubuntu:www-data /var/www/stream-proxy-web
```

将 GitHub 仓库克隆到该目录：

```bash
git clone https://github.com/你的用户名/stream-proxy-web.git /var/www/stream-proxy-web
cd /var/www/stream-proxy-web
python3 -m venv venv
./venv/bin/pip install -r requirements.txt
```

### 2. 配置环境变量

```bash
cp .env.example .env
nano .env
```

生成并填写 `SECRET_KEY`、`APP_PASSWORD_HASH`。生产环境保持 `COOKIE_SECURE=1`。

```bash
chmod 600 .env
```

### 3. 配置 systemd

将 `deploy/stream-proxy-web.service` 复制到 `/etc/systemd/system/stream-proxy-web.service`。

确认其中 `User`、`Group`、`WorkingDirectory`、`EnvironmentFile`、`ExecStart` 路径与你的部署一致。

```bash
sudo cp deploy/stream-proxy-web.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now stream-proxy-web
sudo systemctl status stream-proxy-web
```

查看日志：

```bash
sudo journalctl -u stream-proxy-web -f
```

### 4. Apache 反向代理

启用模块：

```bash
sudo a2enmod proxy proxy_http headers
```

在你现有域名的 HTTPS VirtualHost 中添加：

```apache
ProxyPreserveHost On
RequestHeader set X-Forwarded-Proto "https"
ProxyPass        / http://127.0.0.1:5000/
ProxyPassReverse / http://127.0.0.1:5000/
```

检查并重载：

```bash
sudo apachectl configtest
sudo systemctl reload apache2
```

如果使用独立子域名，请为该子域名配置 HTTPS 证书及 VirtualHost。不要把反向代理规则直接添加到已有网站而未确认路径冲突。

### 5. 更新项目

```bash
cd /var/www/stream-proxy-web
git pull
./venv/bin/pip install -r requirements.txt
sudo systemctl restart stream-proxy-web
```

## GitHub 上传

在项目目录：

```bash
git init
git add .
git commit -m "Initial stream proxy web panel"
git branch -M main
git remote add origin https://github.com/你的用户名/stream-proxy-web.git
git push -u origin main
```

确认 `.env`、`data/runs/`、代理列表、Cookie 和测试结果没有被提交。
