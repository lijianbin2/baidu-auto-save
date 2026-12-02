# Baidu-Auto-Save · 百度网盘自动转存

把「追更」这件事彻底自动化：**定时检查百度分享链接 → 只转存新文件 → 自动改名 → 微信通知**。

自托管、单容器、无第三方服务器，配置和登录态都在你自己的机器上。

[![License: AGPL-3.0](https://img.shields.io/badge/license-AGPL--3.0-blue.svg)](LICENSE)
[![Docker](https://img.shields.io/badge/docker-compose%20%C2%B7%20ghcr.io-2496ED?logo=docker&logoColor=white)](https://github.com/lijianbin2/baidu-auto-save/pkgs/container/baidu-auto-save)
[![Python](https://img.shields.io/badge/python-3.13-3776AB?logo=python&logoColor=white)](requirements.txt)
[![GitHub stars](https://img.shields.io/github/stars/lijianbin2/baidu-auto-save?style=social)](https://github.com/lijianbin2/baidu-auto-save/stargazers)

> 界面和操作逻辑移植自 [Cp0204/quark-auto-save](https://github.com/Cp0204/quark-auto-save)（夸克网盘版），
> 本项目把网盘层换成百度网盘，并针对 `bdpan` CLI 重写了授权、转存、改名和错误处理。
> **无需自备 AppKey**：复用 `bdpan` 自带 OAuth 授权，授权一次可用 30 天。

---

## 它解决什么问题

百度网盘分享链接会失效、更新不通知、手动转存又慢又容易漏。这个项目适合这类场景：

- 订阅某个软件/资源分享目录，作者更新后自动同步到自己网盘
- 追剧/追番：按 `SxxExx` 规则自动过滤、改名、只存新集
- 多个分享链接统一归档到固定目录结构，重装系统也不丢

跑起来之后你基本不用管它：到点自动检查，有新内容才通知，链接失效会在页面上标黄提醒。

## 功能

| 能力 | 说明 |
|---|---|
| 多任务订阅 | 每个任务一个分享链接 + 保存目录，互不影响 |
| 只转存新增 | 对比本地目录文件名，已存在自动跳过；`ignore_extension` 可忽略后缀差异 |
| 自动改名 | 正则替换 + 魔法变量：`$TV_REGEX`、`{TASKNAME}`、`{SXX}`、`{E}`、`{EXT}`、`{CHINESE}`、`{DATE}` 等，规则与夸克版通用 |
| 子目录递归 | `update_subdir` 命中目录才递归；`update_subdir_resave_mode` 支持清空重存 |
| 链接失效提醒 | 页面运行按钮变黄色感叹号显示原因；12 小时后自动重试，链接恢复自动消失 |
| 定时/手动 | 支持「每 N 小时 / 每 N 天 / 自定义 Cron」；运行中防重复触发 |
| 线上 WebUI | 单页管理：账号、定时、推送、任务增删改、分享目录浏览、粘贴板导入导出 |
| 推送通知 | PushPlus → 微信，成功/失败/授权到期都会通知 |
| 云端备份 | 配置自动备份到网盘 `_backup/`，保留最近 5 份，换机可一键恢复 |
| 登录态持久 | 授权信息在 `config/.bdpan/`，重建容器不掉登录 |

## 快速开始

只需要一台装了 Docker 的机器（NAS、小主机、VPS 都行），**不需要 clone 仓库**。

### 方式一：一条命令（推荐）

```bash
curl -fsSL https://raw.githubusercontent.com/lijianbin2/baidu-auto-save/main/install.sh | sh
```

脚本会：检查 Docker → 生成随机面板密码 → 拉取镜像 → 启动容器 → 打印访问地址。
装完访问 `http://你的IP:5006` 即可。

自定义目录和端口：

```bash
PORT=8080 sh install.sh /opt/baidu-auto-save
```

### 方式二：docker compose

```bash
mkdir baidu-auto-save && cd baidu-auto-save
curl -fsSL https://raw.githubusercontent.com/lijianbin2/baidu-auto-save/main/docker-compose.yml -o docker-compose.yml
curl -fsSL https://raw.githubusercontent.com/lijianbin2/baidu-auto-save/main/.env.example -o .env
# 编辑 .env 改掉 admin123
docker compose up -d
```

### 方式三：docker run

```bash
docker run -d --name baidu-auto-save --restart unless-stopped \
  -p 5006:5006 \
  -e WEBUI_USERNAME=admin -e WEBUI_PASSWORD=换成你的强密码 \
  -v "$PWD/config:/app/config" \
  ghcr.io/lijianbin2/baidu-auto-save:latest
```

### 方式四：从源码构建（改代码用）

```bash
git clone https://github.com/lijianbin2/baidu-auto-save.git
cd baidu-auto-save
cp .env.example .env      # 改掉默认账号密码
docker compose -f docker-compose.yml -f docker-compose.build.yml up -d --build
```

镜像支持 `linux/amd64`（群晖、威联通、VPS、小主机均可）。因为百度官方只提供 x86_64 的 `bdpan`，
ARM 设备（树莓派、甲骨文 ARM 等）暂时无法运行。
群晖可以在「Container Manager → 项目」里直接粘贴 `docker-compose.yml` 内容；
Portainer 选「Stacks」贴同一份内容即可。

> 升级：`docker compose pull && docker compose up -d`，配置在 `./config` 里不会丢。
> 首次启动后仍需在页面里完成一次百度网盘授权，见下一节。

打开 `http://你的IP:5006`，用 `.env` 里的账号登录。

只有一条硬限制：

> ⚠️ 百度网盘第三方应用只能操作「我的应用数据 / bdpan /」目录（即 `/apps/bdpan/`）。
> 配置里写 `/追剧/xxx`，实际保存到 `我的应用数据/bdpan/追剧/xxx`。

## 登录百度网盘

推荐在 WebUI 里点「登录百度网盘」→ 打开百度授权页并同意 → 回页面点「我已完成授权」，
全程不用敲命令。授权有效期 30 天，页面会显示剩余天数，剩 7 天起每天提醒。

也可以命令行操作：

```bash
docker exec baidu-auto-save bdpan login --auth-confirmed --json   # 拿授权链接
# 浏览器完成授权后再执行一次，领取结果
docker exec baidu-auto-save bdpan login --auth-confirmed --json
docker exec baidu-auto-save bdpan whoami --json
```

## 添加任务

WebUI 里点「增加任务」，填：

| 字段 | 说明 |
|---|---|
| 任务名称 | 显示名，也用于 `{TASKNAME}` 重命名 |
| 分享链接 | 可带 `?pwd=`，也支持新版 `share/init?surl=` 链接 |
| 提取码 | 可选，与链接里的 `pwd=` 二选一 |
| 保存路径 | 写 `/追剧/xxx`，实际落到 `我的应用数据/bdpan/追剧/xxx` |
| 保存规则 | 正则过滤 + 替换式，`$TV_REGEX` 等内置规则可直接选 |
| 更新目录 | 可选，目录名命中该正则才递归更新 |
| 截止日期 / 运行星期 | 到期自动停、只在指定星期跑 |

转存是异步的：脚本只记录确认提交成功的项，重命名前会轮询目标目录等文件真正落盘，
超时则跳过改名，避免误改同名旧文件。

## 定时与推送

- **定时**：WebUI 直接选「每 N 小时 / 每 N 天 / 自定义 Cron」，复杂表达式会原样保留。
  资源不会时时更新，建议 4–12 小时一次，别设太频以免触发风控。
- **推送**：去 [pushplus.plus](https://www.pushplus.plus) 拿 Token 填进页面，点 ⚡ 测试，
  之后有转存、失败、授权到期都会推微信。

## 常见问题

**Q：为什么只能存到「我的应用数据/bdpan」？**
A：百度对第三方应用的限制，不是本项目的问题。所有基于官方开放能力的工具都一样。

**Q：授权只有 30 天，能自动续期吗？**
A：不能。百度 OAuth 必须本人在浏览器点一次同意，CLI 无法自动完成。
页面会显示剩余天数，剩 7 天起每天提醒；重新授权只要 30 秒，建议提前续，不要等过期。

**Q：提示 `13071` / 转存等待中？**
A：百度同一账号同时只能跑一个转存任务，脚本会自动等 5 分钟重试一次。

**Q：链接明明能打开，为什么显示失效？**
A：常见是链接里带了 `#list/path=...` 子目录、或提取码填错。项目会优先退回根目录继续，
并在页面上用中文说明原因（13001/13003/13042 等都有对应提示）。

**Q：会封号吗？**
A：用的是官方 OAuth 授权和官方转存接口，不碰账号密码。但仍建议低频、只转存自己需要的内容。

## 环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `WEBUI_USERNAME` / `WEBUI_PASSWORD` | `admin` / `admin123` | 面板账号，务必改 |
| `CRON` | `0 8,18,20 * * *` | 默认定时（页面里也能改） |
| `PREFETCH_WORKERS` | `3` | 子目录列表并发数，`0` 关闭 |
| `RENAME_WAIT_SECONDS` | `120` | 转存后等待落盘再改名的最长时间 |
| `TASK_TIMEOUT` | `1800` | 单次运行超时，超时杀掉整个子进程组 |

## 开发与测试

```bash
python3 tests/test_core.py   # 转存/改名/缓存/失效标记/分页
python3 tests/test_web.py    # 配置更新/运行状态/超时/断连/推送
```

测试全部用 mock，不访问真实网盘，可以离线跑。

```
baidu_auto_save.py   主脚本（定时/手动执行）
app/run.py           WebUI（Flask，5006 端口）
app/templates/       单页前端（Vue 2 + Bootstrap）
config/              配置 + 登录态 + 云端备份
plugins/             可选插件（与夸克版接口一致）
tests/               回归测试
```

## 版本与发布

版本号**不随每次提交变化**。规则：

- 日常修复、小优化只进 `main` 和 [CHANGELOG](CHANGELOG.md) 的「未发布」，不单独发版本
- 只有成批的功能级改动、破坏性变更或重要修复，才升版本号并发 Release
- 升版本前必须：核心/Web 测试全过 → 部署 → 线上观察 24 小时无异常
- 版本语义：破坏性变更升 `major`，新功能升 `minor`，只有修复升 `patch`（且合并发布，不逐条打 tag）
- 版本号统一写在仓库根目录的 `VERSION` 文件里，发版时改这一处；页面侧栏显示
  正式版为 `vX.Y.Z`，main 构建为 `vX.Y.Z-dev`，不显示 commit 哈希

镜像标签说明：

| 标签 | 含义 |
|---|---|
| `latest` | 最新可运行版本，一键脚本默认用它 |
| `main` | 同一次构建的 `main` 分支标记 |
| `1.x.x` | 正式版本标签，只在发版时产生，发布后不再移动，适合想锁定版本的人 |

想锁定版本就把 compose 里的 `:latest` 换成具体版本号（下次发版后可用）。

## English

Self-hosted auto-transfer for Baidu Netdisk share links. Watches your share links on a schedule,
transfers only new files, renames them with regex rules, and pushes a WeChat notification.
Single Docker container, config and OAuth token stay on your machine.
Note: Baidu only allows third-party apps to write under `我的应用数据/bdpan/`.

## 声明

个人学习使用，数据来自百度网盘官方接口；请勿用于非法用途，注意账号安全。
原项目 AGPL-3.0，本项目同样遵循 [AGPL-3.0](LICENSE)。
