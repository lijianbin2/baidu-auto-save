# Baidu-Auto-Save（百度网盘自动转存）

个人自用版，逻辑移植自 [Cp0204/quark-auto-save](https://github.com/Cp0204/quark-auto-save)，
网盘层替换为百度网盘。**无需自备 AppKey**：复用 `bdpan` CLI 自带授权，Docker 内登录一次即可。

> ⚠️ 百度限制：只能操作「我的应用数据 / bdpan /」目录（即 `/apps/bdpan/`）。
> 配置里写 `/追剧/xxx`，实际就是 `我的应用数据/bdpan/追剧/xxx`。

## 功能

- 多任务自动转存百度分享链接（支持提取码、子目录递归）
- 正则过滤 + 重命名（含 `$TV_REGEX` 魔法匹配、`{TASKNAME}/{SXX}/{E}/{EXT}` 等魔法变量，直接复用夸克版规则）
- `enddate` 到期停跑、`runweek` 指定星期几跑
- 已转存跳过、`ignore_extension` 忽略后缀、`update_subdir` 指定子目录更新
- 定时执行（`CRON`）、WebUI 管理配置、一键执行、分享/目录预览
- 推送：PushPlus（页面填 Token，一键测试，微信收通知）

## 快速开始（docker compose）

```bash
cd baidu-auto-save
docker compose up -d --build
docker compose logs -f
```

打开 `http://你的IP:5006`。账号密码在 `.env` 里改（照 `.env.example` 复制一份）：

```bash
cp .env.example .env  # 然后编辑 .env 设强密码
```

## 登录（必须）

推荐直接在 WebUI 操作：点「登录百度网盘」→ 打开百度授权页并同意 → 回页面点
「我已完成授权」。bdpan 3.9 使用 OAuth 链接授权，不再需要粘贴授权码。

也可以在容器内执行：

```bash
# 获取授权链接
docker exec baidu-auto-save bdpan login --auth-confirmed --json
# 在浏览器完成授权后，再执行一次领取结果
docker exec baidu-auto-save bdpan login --auth-confirmed --json
docker exec baidu-auto-save bdpan whoami --json
```

登录信息保存在 `./config/.bdpan/`，随 compose 的 `./config:/app/config` 挂载持久化，
重建容器不掉登录。授权有效期 30 天，页面会显示剩余天数，剩 7 天起每天提醒；到期后需要人工重新授权一次。

## 配置

`config/baidu_config.json`（容器内路径 `/app/config/baidu_config.json`，WebUI 可直接改）：

```json
{
  "tasklist": [
    {
      "taskname": "示例-剧集追更",
      "shareurl": "https://pan.baidu.com/s/1abcXXXX?pwd=abcd",
      "pwd": "abcd",
      "savepath": "/追剧/示例剧",
      "pattern": "$TV_REGEX",
      "replace": "",
      "enddate": "2099-01-30",
      "update_subdir": "4k|1080p"
    }
  ]
}
```

字段说明（与夸克版基本一致）：

| 字段 | 说明 |
|---|---|
| `taskname` | 任务名（也会用于 `{TASKNAME}` 重命名） |
| `shareurl` | 百度分享链接，可带 `?pwd=`，也可把提取码单独填 `pwd`；新版 `share/init?surl=` 链接自动兼容 |
| `pwd` | 提取码（可选，与链接二选一即可） |
| `savepath` | 保存目录，写 `/追剧/xxx`，实际落到 bdpan 应用目录下 |
| `pattern/replace` | 正则过滤+重命名，`$TV_REGEX` 等魔法匹配通用 |
| `enddate` | 到期后跳过，`2099-01-30` 这种 |
| `runweek` | 如 `[2,4,6]` 只在周二四六跑 |
| `update_subdir` | 目录名命中该正则才递归更新子目录 |
| `ignore_extension` | `true` 则判断存在时忽略后缀 |

转存是异步提交（`status=submitted`）。脚本只把确认提交成功的项计入结果；需要重命名的文件会
轮询目标目录，等旧文件名真实出现后再改名，默认最多等 120 秒（`RENAME_WAIT_SECONDS` 可调），
超时则跳过该文件的重命名，避免误改同名旧文件。
百度限制：普通号单次 500 / VIP 3000 / SVIP 50000（按递归后实际文件数），
同时只能跑一个转存任务（`13071` 会自动等 5 分钟重试一次）。

## 性能/运行参数

| 环境变量 | 默认值 | 说明 |
|---|---|---|
| `PREFETCH_WORKERS` | `3` | 子目录分享/本地列表并发预取线程数，`0` 关闭 |
| `RENAME_WAIT_SECONDS` | `120` | 异步转存后等待文件落盘并改名的最长时间 |
| `TASK_TIMEOUT` | `1800` | 单次手动/定时运行超时，超时会杀掉整个子进程组 |

## 定时

compose 里 `CRON: "0 8,18,20 * * *"`（分 时 日 月 周）。资源不会每时每刻更新，
**不要设太高频率**，注意账号风控。WebUI 支持「自定义 Cron」，例如 `0 8,18,20 * * *`
或带星期/月份的表达式；无法自动反推的规则会原样保留，不会被改成每小时。

## 插件

`plugins/` 与夸克版同接口（`run / task_before / task_after`），但 `account` 对象是百度版
（`ls_dir / mkdir / transfer_select / rename_file`），照抄夸克插件里调
`get_fids / save_file / get_detail` 的部分需要改写。

## 结构

```
baidu_auto_save.py   主脚本（定时/手动执行）
app/run.py           WebUI（5006 端口）
config/              配置+登录持久化（自动备份到网盘 `_backup/`，保留最近 5 份）
plugins/             可选插件
```

## 测试

```bash
python3 tests/test_core.py
python3 tests/test_web.py
```

测试覆盖转存部分失败、异步落盘后改名、失效标记保留、缓存失效、重复链接任务、
运行超时/并发状态、配置校验、云端恢复凭据保护等回归场景，不访问真实网盘。

## 声明

个人学习使用，数据来自百度网盘官方接口；请勿用于非法用途，注意账号安全。
原项目 AGPL-3.0，本项目同样遵循 AGPL-3.0。
## WebUI（单页任务管理 + 网页一键登录）

管理页 `http://IP:5006` 只有一个页面：上方是百度账号与定时规则，下方是任务列表。
任务操作（新建/重命名自动填充/正则处理预览/分享与保存目录浏览/立即执行/粘贴板导入导出）
与原版 QAS 一致。百度账号支持网页一键登录：点「登录百度网盘」→ 去百度授权 →
完成授权后点「我已完成授权」，全程不用敲命令。运行期间页面会显示状态并禁用保存/运行按钮，
避免配置被子进程回写覆盖。

相对原版 QAS 精简掉的部分（百度版用不上）：魔法匹配管理、API Token 展示、
资源搜索（CloudSaver/PanSou）、插件管理页。
