# Stream Proxy Web

个人使用的代理测速网页控制台。通过浏览器填写直播源 URL、代理列表和请求头，实时查看测试进度与排名。

## 功能

- 管理员用户名 + 密码登录，不开放注册
- URLs / Proxies 多行文本输入，支持 `#` 注释行
- SOCKS5、SOCKS5H、HTTP、HTTPS 代理
- User-Agent、Referer、Origin、Cookie、自定义 Headers
- MPD / M3U8 自动识别
- 多代理并发，每个代理依次测试全部直播源
- 可调请求超时、并发代理数、单源最大读取量、重定向
- 同一页面双栏目：直播源代理检测、代理有效性检测
- 代理有效性检测支持 SOCKS5 / SOCKS5H / HTTP / HTTPS、有无认证，显示出口 IP、国家/地区、城市、ISP/组织/ASN 和延迟，可下载有效代理
- 代理出口检测优先通过 myip.ipip.net 获取出口 IP 和中文归属地，解析失败时回退到 ipify；HTTP 请求使用 Session、连接/读取超时和有限重试；ip-api.com 的 ISP、ASN、IP 类型信息在后台限速补充，不阻塞代理连通性检测
- 默认参数：超时 2 秒、并发 20、单源读取上限 2 MB、允许重定向
- 实时进度、排名，以及下载 `success.txt` / `results.txt`

## 端口与访问方式

- 公网访问端口：**TCP 6666**
- 访问地址：`http://你的VPS公网IP:6666`
- Gunicorn 内部监听：`127.0.0.1:5000`，不会直接暴露到公网
- Apache 监听公网端口 6666，并反向代理到 Gunicorn

## 安全说明（请先阅读）

当前按“公网 IP + HTTP”方式部署时，HTTP **不会加密**登录密码、会话 Cookie 或页面内容。管理员登录可以阻止普通访客直接使用功能，但不能替代 HTTPS。

建议：
1. 使用专门且足够强的管理员密码，不要与其他网站共用。
2. 不要把 `.env`、代理列表、Cookie、测速结果提交到 GitHub。
3. 如果 VPS 防火墙支持来源 IP 限制，优先只允许自己的公网 IP 访问 TCP 6666。
4. 长期公网使用应配置 HTTPS；配置 HTTPS 后将 `COOKIE_SECURE=1`。
5. 不要把 Gunicorn 的 5000 端口开放到公网。

## Ubuntu VPS 部署（Apache + Gunicorn）

以下示例使用 Ubuntu、系统用户 `ubuntu` 和目录 `/var/www/stream-proxy-web`。如你的 VPS 使用其他用户名或目录，请相应调整。

### 1. 安装软件并拉取项目

```bash
sudo apt update
sudo apt install -y python3-venv python3-pip apache2 git
sudo mkdir -p /var/www/stream-proxy-web
sudo chown -R ubuntu:www-data /var/www/stream-proxy-web
git clone https://github.com/samkolau/stream-proxy-web.git /var/www/stream-proxy-web
cd /var/www/stream-proxy-web
python3 -m venv venv
./venv/bin/pip install -r requirements.txt
```

如果目录中已经有项目，不要重复 clone；进入目录后执行 `git pull` 更新即可。

### 2. 设置管理员账号和密码

管理员用户名默认设为 `admin`。密码必须由你自己设置，仓库不会保存实际密码。

生成随机 Flask 密钥：

```bash
./venv/bin/python -c "import secrets; print(secrets.token_urlsafe(48))"
```

生成密码哈希（运行后会提示输入密码，输入内容不会直接显示）：

```bash
./venv/bin/python -c "from getpass import getpass; from werkzeug.security import generate_password_hash; print(generate_password_hash(getpass('Admin password: ')))"
```

创建环境配置：

```bash
cp .env.example .env
nano .env
```

将文件内容设置为以下格式，并把两个占位值替换成刚才生成的真实值：

```ini
SECRET_KEY=刚才生成的随机密钥
APP_USERNAME=admin
APP_PASSWORD_HASH=刚才生成的密码哈希
COOKIE_SECURE=0
```

当前使用公网 HTTP，因此 `COOKIE_SECURE=0` 才能正常使用登录会话。**这不提供传输加密**。配置 HTTPS 后改为 `COOKIE_SECURE=1`。

保护环境文件：

```bash
chmod 600 .env
```

### 3. 配置 systemd 服务

项目服务文件默认使用 `/var/www/stream-proxy-web` 和用户 `ubuntu`：

```bash
sudo cp deploy/stream-proxy-web.service /etc/systemd/system/stream-proxy-web.service
sudo systemctl daemon-reload
sudo systemctl enable --now stream-proxy-web
sudo systemctl status stream-proxy-web
```

确认 Gunicorn 只监听本机 5000：

```bash
sudo ss -lntp | grep -E ':5000|:6666'
```

此时应看到 Gunicorn 的 `127.0.0.1:5000`。Apache 配置完成后再出现公网监听的 6666。

查看服务日志：

```bash
sudo journalctl -u stream-proxy-web -f
```

### 4. 配置 Apache 公网 6666 端口

启用所需模块：

```bash
sudo a2enmod proxy proxy_http headers
```

安装本项目 Apache 配置并启用：

```bash
sudo cp deploy/apache-stream-proxy-web.conf /etc/apache2/conf-available/stream-proxy-web.conf
sudo a2enconf stream-proxy-web
sudo apachectl configtest
sudo systemctl reload apache2
```

配置文件会添加 `Listen 6666`，并将公网请求转发到 `127.0.0.1:5000`。不会占用现有网站的 80/443 端口。

### 5. 放行防火墙和云平台安全组

如果使用 UFW：

```bash
sudo ufw allow 6666/tcp
sudo ufw status
```

还需要在 VPS 云服务商控制台的安全组/防火墙入站规则中放行 **TCP 6666**。只开放 6666，不要开放 5000。

### 6. 访问和验证

浏览器打开：

```text
http://你的VPS公网IP:6666
```

使用你在 `.env` 中设置的管理员用户名和密码登录。未登录用户访问首页或测速 API 会被要求登录。

服务器本机检查：

```bash
curl -i http://127.0.0.1:6666/health
```

预期返回 HTTP 200 和 JSON：`{"ok":true}`。

检查 Apache 错误日志：

```bash
sudo tail -n 80 /var/log/apache2/stream-proxy-web-error.log
```

检查应用日志：

```bash
sudo journalctl -u stream-proxy-web -n 100 --no-pager
```

## 更新项目

```bash
cd /var/www/stream-proxy-web
git pull
./venv/bin/pip install -r requirements.txt
sudo systemctl restart stream-proxy-web
sudo systemctl reload apache2
```

更新时保留服务器上的 `.env`，不要用仓库示例覆盖它。

## 数据与 GitHub

- 程序启动时会自动创建 `data/runs/`，不依赖 GitHub 是否显示空目录。
- 每次测速数据保存在 `data/runs/<run_id>/`。
- `data/runs/` 中可能含代理用户名、密码和直播源信息，已由 `.gitignore` 排除。
- `.env` 同样被排除，不要提交。

## 其他说明

- 建议保持 Gunicorn `workers=1`，因为任务状态保存在进程内存中。
- 停止任务是协作式停止：正在进行的网络请求会在超时或返回后退出。
- 代理有效性检测先通过 HTTPS IP 查询服务获取实际出口 IP，再使用 ip-api.com 查询归属地和服务商信息。归属地查询失败不影响代理有效性；ip-api 免费接口有请求频率限制，程序会缓存重复 IP 并控制查询间隔。
- 当前版本是单管理员、单实例设计，没有任务队列或多用户隔离。
- 仅测试你有权访问的直播源、代理和服务，并合理控制并发。
