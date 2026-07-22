# linux.do 热门主题更新监控

定时请求 `https://linux.do/hot.json`。当一个主题首次出现在返回列表中时，推送以下内容：

```text
主题标题

首帖正文详细内容

https://linux.do/t/topic/主题ID
```

只有通过标题白/黑名单规则的主题才会继续请求详情接口。程序提取首帖正文，将 Discourse HTML 转换为纯文本并保留基本段落，再与标题、链接一起推送。首次启动默认只把当前列表写入基线，不推送历史主题。后续主题 ID 会持久化在 Docker volume 中，容器重启不会重复推送。只有详情获取及推送均成功后才会记录主题；请求或推送失败会按 `RETRY_INTERVAL` 重试。

## 标题过滤

在 `.env` 中填写关键词，多个词可用英文/中文逗号或分号分隔：

```dotenv
# 只推送标题包含 AI、开源或 Python 中任意一个词的主题
WHITELIST_KEYWORDS=AI,开源,Python

# 标题包含广告或推广时直接舍弃
BLACKLIST_KEYWORDS=广告,推广

# 默认忽略大小写，因此 AI 也会匹配 ai
FILTER_CASE_SENSITIVE=false
```

过滤规则为：黑名单优先；白名单非空时必须命中任意一个白名单词；两者均为空时推送所有新主题。被过滤的主题会记入去重状态，之后修改关键词不会补推已经舍弃的主题。如需重新判断当前列表，可执行 `docker compose down -v` 清除基线，但这也会清除全部历史去重状态。

正文相关配置：

```dotenv
# 是否附带首帖正文
INCLUDE_CONTENT=true

# 最大正文字符数，超出后自动截断，避免超过推送平台限制
CONTENT_MAX_LENGTH=1200

# 详情接口模板，一般无需修改
DETAIL_URL_TEMPLATE=https://linux.do/t/{id}.json?track_visit=true&forceLoad=true
```

## 部署

```bash
cp .env.example .env
# 编辑 .env，至少填写一种推送渠道
docker compose up -d --build
docker compose logs -f linuxdo-monitor
```

支持同时启用以下渠道：

- `PUSH_WEBHOOK_URL`：通用 Webhook，收到 JSON：`title`、`content`、`link`、`text`。
- `TELEGRAM_BOT_TOKEN` + `TELEGRAM_CHAT_ID`。
- `BARK_URL`：如 `https://api.day.app/设备Key`。
- `SERVERCHAN_SENDKEY`。
- `NTFY_URL`：如 `https://ntfy.sh/自定义主题名`。
- WxPusher：配置 `WXPUSHER_APP_TOKEN`，并至少填写 `WXPUSHER_UIDS` 或 `WXPUSHER_TOPIC_IDS`。
- `PUSH_STDOUT=true`：只输出至容器日志，用于测试。

WxPusher 使用官方推荐的标准 POST 接口，可给一个或多个 UID、主题发送消息：

```dotenv
WXPUSHER_APP_TOKEN=AT_xxxxxxxxx
WXPUSHER_UIDS=UID_xxxxxxxxx,UID_yyyyyyyyy

# 可选，也可以只使用 topicId
WXPUSHER_TOPIC_IDS=123,456
```

程序会把帖子标题作为摘要，把“标题 + 首帖正文 + 链接”作为文字内容，并设置帖子链接为原文地址。APP_TOKEN 属于敏感信息，只应保存在 `.env` 中。

????????? linux.do ??????????????? Cookie ?? `LINUXDO_COOKIE`?Cookie ??????????? `.env`?

?? 403 ?????

1. ?????? `https://linux.do/` ?????/???
2. ??????? ? Network??????? `linux.do` ???
3. ????????? `Cookie`??? `.env` ? `LINUXDO_COOKIE`?
4. ?? `docker compose up -d --build` ??????
5. ?? 403??? `HTTPS_PROXY` ???? linux.do ?????????????????

如果容器需要通过代理联网，在 `.env` 中设置 `HTTPS_PROXY`。代理运行在 Docker 宿主机时不要填写 `127.0.0.1`，应填写容器可访问的宿主机地址，例如 `http://host.docker.internal:7890`（Docker Desktop）或宿主机局域网 IP。

`TLS_VERIFY` 默认且应保持为 `true`。只有代理使用自签名证书且你明确接受中间人风险时，才可临时设为 `false`。

常用操作：

```bash
# 查看健康状态
docker inspect --format '{{.State.Health.Status}}' linuxdo-monitor

# 立即停止并移除容器（保留去重状态）
docker compose down

# 连同去重状态一起清除；下次启动会重新建立基线
docker compose down -v
```


## Cookie 自动替换

Cookie 会过期。程序支持两种替换方式：

1. **手动热更新**：把新 Cookie 写入 `COOKIE_FILE`（默认 `/data/cookie.txt`），下一轮检查自动生效，无需重启。
2. **自动刷新**：配置 `FLARESOLVERR_URL` 并开启 `COOKIE_AUTO_REFRESH=true`。遇到 403 时会调用 FlareSolverr 过 Cloudflare 验证，把新 Cookie 写回文件并重试请求。

```dotenv
COOKIE_FILE=/data/cookie.txt
COOKIE_AUTO_REFRESH=true
FLARESOLVERR_URL=http://flaresolverr:8191
```

```bash
docker compose --profile cookie-refresh up -d --build
```

说明：FlareSolverr 不是 100% 稳定；失败时仍可手动更新 Cookie 文件。Cookie 保存在 `/data/cookie.txt`，请勿提交到 Git。

## 本地验证

抓取端使用 `curl_cffi` 模拟 Chrome 的 TLS/HTTP2 指纹，以避免普通 Python 请求被 Cloudflare 直接返回 403；其他逻辑只使用 Python 标准库。自动测试使用脱敏的合成主题列表和正文数据，不包含真实网站响应：

```bash
python -m unittest -v
```

需要进行一次真实请求测试时，先把状态路径指向临时目录，避免影响容器状态：

```bash
STATE_FILE=./data/state.json PUSH_STDOUT=true python monitor.py --once
```

## 判定规则

可分别监听热门、最新、新主题，也可以同时监听：

```dotenv
# 只监听热门
MONITOR_SOURCES=hot

# 只监听最新
MONITOR_SOURCES=latest

# 只监听新主题
MONITOR_SOURCES=new

# 同时监听三个列表
MONITOR_SOURCES=hot,latest,new
```

内置名称对应接口：

- `hot` → `https://linux.do/hot.json`
- `latest` → `https://linux.do/latest.json`
- `new` → `https://linux.do/new.json`

程序会合并所有启用列表，并按主题 ID 全局去重。同一帖子同时出现在 hot、latest、new 时只推送一次；旧主题因为新回复改变排序也不会重复推送。单个列表临时失败时，其他成功列表仍会继续处理。

旧版 `SOURCE_URL` 配置仍然兼容。只有 `MONITOR_SOURCES` 为空时，`SOURCE_URL` 才会作为自定义单接口使用。
