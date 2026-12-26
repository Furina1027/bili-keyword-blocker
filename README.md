# B站热门关键词拉黑

一个用 **GitHub Actions** 跑的定时任务：每小时扫一遍 B站热门榜，标题 / 推荐理由 / 标签命中关键词的 UP 主直接拉黑。

只有**本轮真的拉黑了人**才发 QQ 邮件；没拉黑、cookie 正常时完全静默。

---

## 它干什么

1. 每轮开始先同步线上黑名单（约 1200 人、20 秒左右），避免对已拉黑的人重复发请求
2. 从热门榜第 1 页开始逐页扫描（最多 50 页），按每个关键词各自的规则检查标题 / 推荐理由 / 标签
3. 命中关键词就拉黑对应 UP 主，并记录 `mid` / 昵称 / 命中关键词 / 命中字段
4. 本轮有拉黑记录才发邮件；否则静默结束
5. cookie 失效时发提醒邮件，同一个失效状态 24 小时内只提醒一次

每个关键词可以单独配置**在哪些字段里找**、**是子串包含还是精确匹配**，规则表在 [bili_block.py](bili_block.py) 的 `FILTER_RULES` 里（具体关键词不在此文档列出）：

| 配置项 | 可选值 | 说明 |
|---|---|---|
| `fields` | `title` / `reason` / `tag` 的任意组合 | `title`=标题，`reason`=推荐理由，`tag`=标签 |
| `exact` | `True` / `False` | `False`=子串包含；`True`=整条标签名须与关键词完全相同 |

> 精确匹配用于避免误伤：关键词是某词的子串、但标签本身是另一个词时不会命中。
> 白名单里的 UP 主永远不会被拉黑（`WHITELIST_MIDS`）。

---

## 调度与状态

```mermaid
flowchart TD
    A["cron-job.org<br/>每小时第 23 分"] -->|"POST dispatches 接口"| B["GitHub API"]
    B --> C["GitHub Actions<br/>启动 runner"]
    C --> D["从缓存恢复 blacklist.json"]
    D --> E["同步线上黑名单 → 扫描热门榜 → 命中就拉黑"]
    E --> F{"本轮有拉黑吗"}
    F -->|"有"| G["发 QQ 邮件"]
    F -->|"没有"| H["静默结束"]
    G --> I["把新状态写回缓存"]
    H --> I
```

- **主路径**：cron-job.org 每小时第 23 分 POST `workflow_dispatch`，走实时事件通道，秒级创建 run
- **兜底**：workflow 里保留 `schedule: 23 * * * *`
- 状态文件 `blacklist.json` 和 `cookie_alert.json` 存在 GitHub Actions Cache（`bili-state/`），跨轮保留
- 缓存丢了也能自愈：本地黑名单为空时会自动从线上拉取全部黑名单补齐

GitHub 自带的 `schedule` 实测不太可靠（高负载时会直接丢弃排队超时的任务），所以主路径是外部定时器；`schedule` 只当兜底，重复触发不会重复发邮件（脚本"没拉黑就静默"）。

---

## 目录结构

```
.
├── .github/workflows/
│   └── bili-block.yml       # B站：每小时第 23 分
├── bili_auth.py             # 检查 / 自动续期 APP 登录态（每次扫描前运行）
├── bili_block.py            # 扫描热门榜 + 拉黑 + 发邮件
├── requirements.txt         # requests / aiohttp
└── docs/                    # 本地运维文档（未上传仓库）
    └── cron-job.org-运维手册.md
```

---

## 配置

### Secrets

在 `Settings → Secrets and variables → Actions` 里配置：

| Secret | 用途 |
|---|---|
| `BILI_ACCESS_KEY` | APP 端 `access_key`（自动续期初始凭据） |
| `BILI_REFRESH_TOKEN` | APP 端 `refresh_token`（自动续期初始凭据） |
| `BILI_COOKIE` | B站完整 Cookie，必须含 `SESSDATA`、`bili_jct`、`DedeUserID`（初始 Cookie / 兜底） |
| `SMTP_AUTH_CODE` | QQ 邮箱 SMTP 授权码 |

**自动续期**：每轮扫描前 `bili_auth.py` 先检查 `bili-state/auth.json` 里的 Cookie；有效就直接用，失效或距到期不足 3 天时用 `BILI_ACCESS_KEY` + `BILI_REFRESH_TOKEN` 调 APP 刷新接口，拿到的新 token 和新 Cookie 立刻写回 `auth.json`，随 `bili-state` 缓存跨轮保存，并通过 `GITHUB_ENV` 传给 `bili_block.py`。

> 刷新会同时轮换 `access_key` 和 `refresh_token`，旧的立即失效，所以 Secrets 里的初始值只在首次运行 / 缓存丢失时用得上；之后以 Actions Cache 里的 `bili-state/auth.json` 为准。缓存丢失时需重新从 MuMu 客户端取一组 `access_key` / `refresh_token` / Cookie 并更新这三个 Secrets。

SMTP 发件人 / 收件人默认都是 `202046940@qq.com`，可用环境变量 `SMTP_SENDER` / `SMTP_RECEIVER` 覆盖。

### 外部定时器

cron-job.org 上只有一个活跃 job：jobId `8467349`，每小时第 23 分 POST 到：

```
https://api.github.com/repos/Furina1027/bili-keyword-blocker/actions/workflows/bili-block.yml/dispatches
```

请求头带 `Authorization: Bearer <GitHub token>`（fine-grained token，只需 `Actions: Read and write`、只勾本仓库），请求体是 `{"ref":"main"}`。

维护外部定时器请先读本机的 `docs/cron-job.org-运维手册.md`（未上传仓库）——里面写了 API Key 放哪、jobId、改触发时间 / 轮换 token 的完整代码和故障排查表。

---

## 本地运行

```bash
pip install -r requirements.txt

# 必须：B站完整 cookie（含 SESSDATA / bili_jct / DedeUserID）
export BILI_COOKIE="..."
# 可选：不设就不发邮件，只打印结果
export SMTP_AUTH_CODE="..."

python bili_block.py                    # 用脚本内置的规则表（FILTER_RULES）
python bili_block.py 关键词              # 临时换关键词（未内置的词按「三处子串包含」处理）
python bili_block.py 词A 词B              # 多个关键词，内置词沿用各自规则
python bili_block.py 词A,词B -s          # 逗号写法，顺便强制重新同步线上黑名单
python bili_block.py -s                 # 强制重新同步线上黑名单
```

可选环境变量：

| 变量 | 作用 |
|---|---|
| `BILI_STATE_DIR` | 状态目录，默认脚本所在目录 |
| `BILI_SYNC_EVERY_RUN` | 默认 `1`（每轮都同步线上黑名单）；设 `0` 则只在首轮或 `-s` 时同步 |
| `SMTP_SENDER` / `SMTP_RECEIVER` | 邮件发件人 / 收件人 |

### 更新 cookie

云端已由 `bili_auth.py` 自动续期，正常情况下不用再手动更新 `BILI_COOKIE`；只有首次部署、缓存丢失或 Cookie 刷新失败时，才需要重新从 MuMu 客户端取一组凭据并设置：

```bash
gh secret set BILI_ACCESS_KEY -R Furina1027/bili-keyword-blocker
gh secret set BILI_REFRESH_TOKEN -R Furina1027/bili-keyword-blocker
gh secret set BILI_COOKIE -R Furina1027/bili-keyword-blocker
```

本地工具集仍用 `E:\python\B站工具集\cookie.txt`（云端自动续期不会同步回本地文件）：

**Cookie 架构（2026-11）**：全工具集唯一来源是 `E:\python\B站工具集\cookie.txt`，
各项目脚本通过根目录的 `bili_cookie.py` 运行时读取（本脚本本地运行也兜底读它，
云端用 Secrets / Actions Cache）。更新只动两个地方：

```bash
python update_bili_cookie.py                # 剪贴板 → 在线验证 → 预览 → 确认 → 更新 cookie.txt + 推送 Secret
python update_bili_cookie.py --dry-run      # 只预览
python update_bili_cookie.py --check        # 体检：cookie.txt 有效性 + 全盘残留硬编码扫描
```

cookie 失效时脚本仍会发提醒邮件（24 小时冷却）。

> `b站评论/update_cookie.py` 已改为本工具的转发壳，旧命令依然可用。

---

## 已知注意事项

- **cookie 会过期**。失效时任务拉不了人，但会发提醒邮件，不会静默失败。
- **每轮都会同步一次线上黑名单**（约 1200 人、20 秒），保证不会对已拉黑的人重复发请求。
- **公开仓库 60 天没有任何提交，GitHub 会自动禁用 `schedule`**；外部 cron-job.org 的 `workflow_dispatch` 不受这条规则影响，主路径仍然可用。
