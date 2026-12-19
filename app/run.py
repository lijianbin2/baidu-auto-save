#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# Baidu-Auto-Save WebUI（界面与操作对齐 Cp0204/quark-auto-save，网盘层为百度网盘）
from flask import (
    json,
    Flask,
    url_for,
    session,
    jsonify,
    request,
    redirect,
    Response,
    render_template,
    send_from_directory,
    stream_with_context,
)
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from datetime import timedelta
import subprocess
import signal
import requests
import hashlib
import logging
import traceback
import sys
import urllib.request
import urllib.parse
import os
import re
import shutil
import tempfile
import threading
import time

parent_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, parent_dir)
from baidu_auto_save import Baidu, Config, MagicRename, task_identity

print(
    r"""
   ____    ___  ____  ____  __  __
  | __ )  / _ \/ ___||  _ \|  \/  |
  |  _ \ | | | \___ \| | | | |\/| |
  | |_) || |_| |___) | |_| | |  | |
  |____/  \___/|____/|____/|_|  |_|
  -- Baidu-Auto-Save (UI like quark-auto-save) --
 """
)
sys.stdout.flush()


def get_app_ver():
    """页面显示的版本号：只显示版本，不显示 commit

    - 正式构建（tag vX.Y.Z）→ vX.Y.Z
    - main 构建 → v<当前正式版本>-dev
    """
    try:
        with open("build.json", "r") as f:
            build_info = json.loads(f.read())
            BUILD_SHA = build_info["BUILD_SHA"]
            BUILD_TAG = build_info["BUILD_TAG"]
    except Exception:
        BUILD_SHA = os.getenv("BUILD_SHA", "")
        BUILD_TAG = os.getenv("BUILD_TAG", "")
    if BUILD_TAG[:1] == "v":
        return BUILD_TAG
    base = ""
    here = os.path.dirname(os.path.abspath(__file__)) if "__file__" in globals() else os.getcwd()
    for path in ("VERSION", os.path.join(here, "..", "VERSION")):
        try:
            with open(path, "r", encoding="utf-8") as f:
                base = f.read().strip()
            if base:
                break
        except Exception:
            continue
    if not base:
        base = "0.0.0"
    return f"v{base}-dev"


# 文件路径
PYTHON_PATH = "python3" if os.path.exists("/usr/bin/python3") else "python"
SCRIPT_PATH = os.environ.get("SCRIPT_PATH", "./baidu_auto_save.py")
CONFIG_PATH = os.environ.get("CONFIG_PATH", "./config/baidu_config.json")
PLUGIN_FLAGS = os.environ.get("PLUGIN_FLAGS", "")
DEBUG = os.environ.get("DEBUG", "false").lower() == "true"
HOST = os.environ.get("HOST", "0.0.0.0")
PORT = int(os.environ.get("PORT", 5006))
TASK_TIMEOUT = int(os.environ.get("TASK_TIMEOUT", 1800))

config_data = {}
task_plugins_config_default = {}

# 配置是「读-改-写」更新的：请求线程和备份线程可能同时改，进程内串行化避免互相覆盖
_CONFIG_LOCK = threading.RLock()

# 当前是否有转存任务在跑（定时/手动共用），用来防并发和给页面显示状态
_RUN_LOCK = threading.Lock()
_RUN_STATE = {"running": False, "kind": "", "task": "", "started": 0.0, "generation": 0}
# 授权中后台领取：页面跳到百度后前端轮询已停止，改由服务端自动领取 token
_AUTH_CLAIM = {"active": False, "stop": threading.Event(), "thread": None}


def _run_start(kind="", task=""):
    """占用运行位；与配置提交共用 _CONFIG_LOCK，避免检查/写入之间插入新任务"""
    with _CONFIG_LOCK:
        with _RUN_LOCK:
            if _RUN_STATE["running"]:
                return None
            generation = _RUN_STATE["generation"] + 1
            _RUN_STATE.update({
                "running": True, "kind": kind, "task": task,
                "started": time.time(), "generation": generation,
            })
            return generation


def _run_end(generation):
    with _RUN_LOCK:
        if _RUN_STATE.get("generation") == generation:
            _RUN_STATE.update({"running": False, "kind": "", "task": "", "started": 0.0})


def _run_snapshot():
    with _RUN_LOCK:
        st = dict(_RUN_STATE)
    if st["running"]:
        st["elapsed"] = int(time.time() - st["started"])
    return st


def _read_disk_config():
    """读取磁盘上的最新配置。

    转存任务跑在独立子进程里，会把 shareurl_ban（链接失效提醒）等运行状态
    直接写回配置文件；Web 进程内存里的副本可能是几小时前的，写盘前必须重新读。
    """
    try:
        if os.path.exists(CONFIG_PATH):
            data = Config.read_json(CONFIG_PATH)
            if isinstance(data, dict):
                return data
    except Exception as e:
        logging.error(f">>> 读取配置文件失败：{e}")
    return None


def _fresh_config_base():
    """以磁盘最新配置为底，同时保证 webui 凭据存在；读取失败时返回 None"""
    base = _read_disk_config()
    if not isinstance(base, dict):
        return None
    old = config_data.get("webui") or {}
    webui = base.get("webui")
    if not isinstance(webui, dict) or not webui.get("username") or not webui.get("password"):
        if isinstance(old, dict) and old.get("username") and old.get("password"):
            base["webui"] = old
    return base


def _merge_task_ban_flags(tasks, disk_tasks):
    """保存配置时，把子进程写回磁盘的「链接失效」标记合并进来。

    页面可能是在任务运行之前打开的，提交的任务列表里没有 shareurl_ban；
    直接覆盖会让刚检测到的失效提醒丢失，页面上的黄色感叹号就不显示了。
    只在分享链接没变、且提交内容里没带这个字段时才补：
    用户改了链接、或页面把它显式置空（重新检查过），都算主动作废提醒。
    """
    if not isinstance(tasks, list) or not isinstance(disk_tasks, list):
        return 0
    bans = {}
    for t in disk_tasks:
        if isinstance(t, dict) and t.get("shareurl_ban"):
            key = task_identity(t)
            if key is not None:
                bans.setdefault(key, []).append(t)
    merged = 0
    for t in tasks:
        if not isinstance(t, dict) or t.get("shareurl_ban"):
            continue
        if "shareurl_ban" in t:
            # 前端把它置成 null/空了 = 重新检查过、旧提醒作废（比如补了提取码），
            # 尊重这个意图，别再用磁盘里的旧标记盖回来
            t.pop("shareurl_ban", None)
            t.pop("shareurl_ban_at", None)
            continue
        key = task_identity(t)
        matches = bans.get(key) if key is not None else None
        if not matches:
            continue
        old = matches.pop(0)
        t["shareurl_ban"] = old["shareurl_ban"]
        if old.get("shareurl_ban_at") is not None:
            t["shareurl_ban_at"] = old["shareurl_ban_at"]
        merged += 1
    return merged

app = Flask(__name__)


@app.after_request
def _no_store_html(resp):
    try:
        if (resp.content_type or "").startswith("text/html"):
            resp.headers["Cache-Control"] = "no-store, max-age=0"
            resp.headers["Pragma"] = "no-cache"
    except Exception:
        pass
    return resp

app.config["APP_VERSION"] = get_app_ver()
app.secret_key = "baidu-auto-save-secret-key"
app.config["SESSION_COOKIE_NAME"] = "BAIDU_AUTO_SAVE_SESSION"
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(days=31)
app.json.ensure_ascii = False
app.json.sort_keys = False
app.jinja_env.variable_start_string = "[["
app.jinja_env.variable_end_string = "]]"

scheduler = BackgroundScheduler()
logging.basicConfig(
    level=logging.DEBUG if DEBUG else logging.INFO,
    format="[%(asctime)s][%(levelname)s] %(message)s",
    datefmt="%m-%d %H:%M:%S",
)
if not DEBUG:
    logging.getLogger("werkzeug").setLevel(logging.ERROR)
    logging.getLogger("apscheduler").setLevel(logging.ERROR)
    sys.modules["flask.cli"].show_server_banner = lambda *x: None


def gen_md5(string):
    md5 = hashlib.md5()
    md5.update(string.encode("utf-8"))
    return md5.hexdigest()


def _json_object():
    """请求体必须是 JSON object；静默解析失败时返回 None"""
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else None


def get_login_token():
    username = config_data["webui"]["username"]
    password = config_data["webui"]["password"]
    return gen_md5(f"token{username}{password}+-*/")[8:24]


def is_login():
    login_token = get_login_token()
    if session.get("token") == login_token or request.args.get("token") == login_token:
        return True
    else:
        return False


@app.route("/favicon.ico")
def favicon():
    return send_from_directory(
        os.path.join(app.root_path, "static"),
        "favicon.ico",
        mimetype="image/vnd.microsoft.icon",
    )


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = config_data["webui"]["username"]
        password = config_data["webui"]["password"]
        if (username == request.form.get("username")) and (
            password == request.form.get("password")
        ):
            logging.info(f">>> 用户 {username} 登录成功")
            session.permanent = True
            session["token"] = get_login_token()
            return redirect(url_for("index"))
        else:
            logging.info(f">>> 用户 {username} 登录失败")
            return render_template("login.html", message="登录失败")

    if is_login():
        return redirect(url_for("index"))
    return render_template("login.html", error=None)


@app.route("/logout")
def logout():
    session.pop("token", None)
    return redirect(url_for("login"))


@app.route("/")
def index():
    if not is_login():
        return redirect(url_for("login"))
    return render_template(
        "index.html", version=app.config["APP_VERSION"], plugin_flags=PLUGIN_FLAGS
    )


@app.route("/data")
def get_data():
    if not is_login():
        return jsonify({"success": False, "message": "未登录"})
    data = Config.read_json(CONFIG_PATH)
    data.pop("webui", None)
    data["api_token"] = get_login_token()
    data["task_plugins_config_default"] = task_plugins_config_default
    return jsonify({"success": True, "data": data})


@app.route("/update", methods=["POST"])
def update():
    global config_data
    if not is_login():
        return jsonify({"success": False, "message": "未登录"}), 401
    payload = _json_object()
    if payload is None:
        return jsonify({"success": False, "message": "请求体必须是 JSON 对象"}), 400
    if "tasklist" in payload and (
        not isinstance(payload["tasklist"], list)
        or any(not isinstance(x, dict) for x in payload["tasklist"])
    ):
        return jsonify({"success": False, "message": "tasklist 必须是任务对象数组"}), 400
    if "schedule" in payload and not isinstance(payload["schedule"], dict):
        return jsonify({"success": False, "message": "schedule 必须是对象"}), 400
    with _CONFIG_LOCK:
        if _run_snapshot().get("running"):
            return jsonify({"success": False, "message": "任务正在运行，等它结束再保存"}), 409
        # 先同步磁盘最新配置，读取失败时拒绝写入，不能退回旧内存副本
        fresh = _fresh_config_base()
        if fresh is None:
            return jsonify({"success": False, "message": "读取配置失败，请稍后重试"}), 503
        candidate = fresh
        if isinstance(payload.get("tasklist"), list):
            _merge_task_ban_flags(payload["tasklist"], candidate.get("tasklist"))
        allowed_keys = ["crontab", "push_config", "tasklist",
                        "magic_regex", "plugins", "source", "cloud_backup", "schedule"]
        for key, value in payload.items():
            if key in allowed_keys:
                candidate[key] = value
        if isinstance(payload.get("schedule"), dict):
            cron, err = build_crontab(payload["schedule"])
            if err:
                return jsonify({"success": False, "message": err}), 400
            candidate["schedule"] = payload["schedule"]
            candidate["crontab"] = cron
        # 写盘前先验证 cron，避免失败时调度器已被暂停/清空
        if candidate.get("crontab"):
            try:
                CronTrigger.from_crontab(candidate["crontab"])
            except Exception:
                return jsonify({"success": False, "message": "定时规则格式不正确"}), 400
        Config.write_json(CONFIG_PATH, candidate)
        config_data = candidate
    if reload_tasks():
        logging.info(">>> 配置更新成功")
        _fire_cloud_backup("save")
        return jsonify({"success": True, "message": "配置更新成功"})
    logging.info(">>> 配置更新失败")
    return jsonify({"success": False, "message": "配置更新失败"})
@app.route("/run_script_now", methods=["POST"])
def run_script_now():
    if not is_login():
        return jsonify({"success": False, "message": "未登录"}), 401
    body = _json_object()
    if body is None:
        return jsonify({"success": False, "message": "请求体必须是 JSON 对象"}), 400
    tasklist = body.get("tasklist", [])
    if not isinstance(tasklist, list) or any(not isinstance(x, dict) for x in tasklist):
        return jsonify({"success": False, "message": "tasklist 必须是任务对象数组"}), 400
    task_name = tasklist[0].get("taskname", "") if tasklist else "全部任务"
    run_id = _run_start("manual", task_name)
    if run_id is None:
        logging.warning(">>> 已有任务在运行，本次手动运行被拒绝")
        return jsonify({"success": False, "message": "已有任务正在运行，请等它结束再试"}), 409
    command = [PYTHON_PATH, "-u", SCRIPT_PATH, CONFIG_PATH]
    logging.info(f">>> 手动运行任务 [{tasklist[0].get('taskname') if tasklist else 'ALL'}] 开始执行...")
    # 防御客户端在流式生成器启动前断开：兜底释放运行位
    watchdog = threading.Timer(TASK_TIMEOUT + 120, lambda: _run_end(run_id))
    watchdog.daemon = True
    watchdog.start()

    def generate_output():
        process = None
        killer = None
        timed_out = {"flag": False}
        completed = {"flag": False}
        try:
            process_env = os.environ.copy()
            process_env["PYTHONIOENCODING"] = "utf-8"
            if body.get("baidu_test"):
                process_env["BAIDU_TEST"] = "true"
                process_env["TASKLIST"] = json.dumps(body.get("tasklist", []), ensure_ascii=False)
                process_env["PUSH_CONFIG"] = json.dumps(body.get("push_config", {}), ensure_ascii=False)
            if tasklist:
                process_env["TASKLIST"] = json.dumps(tasklist, ensure_ascii=False)
            process = subprocess.Popen(
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                universal_newlines=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                env=process_env,
                start_new_session=True,
            )

            def _kill():
                timed_out["flag"] = True
                try:
                    os.killpg(os.getpgid(process.pid), signal.SIGKILL)
                except Exception:
                    try:
                        process.kill()
                    except Exception:
                        pass

            killer = threading.Timer(TASK_TIMEOUT, _kill)
            killer.daemon = True
            killer.start()
            for line in iter(process.stdout.readline, ""):
                logging.info(line.strip())
                yield f"data: {line}\n\n"
            if timed_out["flag"]:
                yield f"data: ⚠️ 任务执行超时(>{TASK_TIMEOUT}s)，已强制终止\n\n"
            yield "data: [DONE]\n\n"
            for line in iter(process.stdout.readline, ""):
                logging.info(line.strip())
                yield f"data: {line}\n\n"
            completed["flag"] = True
            if timed_out["flag"]:
                yield f"data: ⚠️ 任务执行超时(>{TASK_TIMEOUT}s)，已强制终止\n\n"
            yield "data: [DONE]\n\n"
        finally:
            try:
                if process is not None:
                    # 客户端提前断开/读取异常时，不能等子进程自然退出；先杀整组再 wait
                    if process.poll() is None and (not completed["flag"] or timed_out["flag"]):
                        try:
                            os.killpg(os.getpgid(process.pid), signal.SIGKILL)
                        except Exception:
                            try:
                                process.kill()
                            except Exception:
                                pass
                    try:
                        process.stdout.close()
                    except Exception:
                        pass
                    try:
                        process.wait(timeout=10)
                    except Exception:
                        try:
                            process.kill()
                            process.wait(timeout=5)
                        except Exception:
                            pass
            finally:
                watchdog.cancel()
                if killer is not None:
                    killer.cancel()
                _run_end(run_id)

    return Response(
        stream_with_context(generate_output()),
        content_type="text/event-stream;charset=utf-8",
    )


@app.route("/run_status")
def run_status():
    if not is_login():
        return jsonify({"success": False, "message": "未登录"})
    return jsonify({"success": True, "data": _run_snapshot()})


def _claim_auth_worker(stop):
    """后台轮询领取授权结果：用户跳到百度授权页后，本线程持续尝试领取。"""
    logging.info(">>> 后台授权领取线程启动")
    for i in range(60):  # 最多 5 分钟
        if stop.is_set():
            break
        time.sleep(5)
        try:
            account = Baidu()
            ret = account.finish_login()
            if ret.get("ok"):
                logging.info(f">>> 授权已自动领取：{ret.get('nickname', '')}")
                return
        except Exception as e:
            logging.debug(f"后台领取第 {i + 1} 次未成功：{e}")
    logging.info(">>> 后台授权领取超时结束")


def _start_auth_claim():
    """启动（或重启）后台领取线程，替换掉旧的"""
    old = _AUTH_CLAIM.get("thread")
    if old and old.is_alive():
        _AUTH_CLAIM["stop"].set()
    stop = threading.Event()
    _AUTH_CLAIM.update({"active": True, "stop": stop})
    t = threading.Thread(target=_claim_auth_worker, args=(stop,), daemon=True)
    _AUTH_CLAIM["thread"] = t
    t.start()


def _auth_url_for_panel(url):
    """把百度授权链接的回调地址改成面板地址，授权成功后自动跳回本面板。

    bdpan 靠 state 在服务端领取 token，不依赖浏览器跳到 localhost:8902，
    所以改回调地址不影响授权领取。
    """
    try:
        parts = urllib.parse.urlsplit(url)
        query = dict(urllib.parse.parse_qsl(parts.query, keep_blank_values=True))
        base = request.host_url.rstrip("/") + "/"
        query["redirect_uri"] = base
        return urllib.parse.urlunsplit(
            (parts.scheme, parts.netloc, parts.path, urllib.parse.urlencode(query), parts.fragment)
        )
    except Exception:
        return url


@app.route("/bdpan_auth_url")
def bdpan_auth_url():
    if not is_login():
        return jsonify({"success": False, "message": "未登录"})
    account = Baidu()
    ret = account.get_auth_url()
    if not ret.get("ok"):
        return jsonify({"success": False, "message": ret.get("err", "获取授权链接失败")})
    _start_auth_claim()
    return jsonify({"success": True, "auth_url": _auth_url_for_panel(ret["auth_url"]),
                    "expires_at": ret.get("expires_at", "")})


@app.route("/bdpan_reauth_url", methods=["POST"])
def bdpan_reauth_url():
    """一步重新授权：先退出当前登录态，再生成新的授权链接。

    解决「必须手动点退出登录才能拿到授权链接」的问题。
    """
    if not is_login():
        return jsonify({"success": False, "message": "未登录"})
    account = Baidu()
    # 有登录态时先退出（幂等：没登录也不影响，logout 本身会忽略）
    if account.verify():
        account.logout()
    ret = account.get_auth_url()
    if not ret.get("ok"):
        return jsonify({"success": False, "message": ret.get("err", "获取授权链接失败")})
    _start_auth_claim()
    logging.info(">>> 已生成重新授权链接")
    return jsonify({"success": True, "auth_url": _auth_url_for_panel(ret["auth_url"]),
                    "expires_at": ret.get("expires_at", "")})


@app.route("/bdpan_login", methods=["POST"])
def bdpan_login():
    if not is_login():
        return jsonify({"success": False, "message": "未登录"})
    # bdpan 3.9 起：浏览器授权后，由任意业务命令领取结果（whoami 即领取）
    account = Baidu()
    ret = account.finish_login()
    if not ret.get("ok"):
        return jsonify({"success": False, "message": ret.get("err", "登录失败")})
    return jsonify({"success": True, "message": "登录成功", "nickname": ret.get("nickname", "")})


@app.route("/test_push", methods=["POST"])
def test_push():
    if not is_login():
        return jsonify({"success": False, "message": "未登录"}), 401
    payload = _json_object()
    if payload is None:
        return jsonify({"success": False, "message": "请求体必须是 JSON 对象"}), 400
    override = payload.get("push_config") or {}
    if not isinstance(override, dict):
        return jsonify({"success": False, "message": "push_config 必须是对象"}), 400
    cfg = dict(config_data.get("push_config") or {})
    cfg.update({k: v for k, v in override.items() if v not in (None, "")})
    token = (cfg.get("PUSH_PLUS_TOKEN") or "").strip()
    if not token:
        return jsonify({"success": False, "message": "请先填写 PushPlus Token"})
    topic = (cfg.get("PUSH_PLUS_USER") or "").strip()
    try:
        r = requests.post(
            "https://www.pushplus.plus/send",
            json={
                "token": token,
                "title": "【百度自动转存】通知测试",
                "content": "推送通道正常，之后有转存动态会推送到微信",
                "topic": topic,
                "template": "html",
                "channel": "wechat",
            },
            timeout=20,
        ).json()
    except Exception as e:
        return jsonify({"success": False, "message": f"请求失败：{e}"})
    if r.get("code") == 200:
        return jsonify({"success": True, "message": "测试消息已发送，请查收微信"})
    return jsonify({"success": False, "message": f"推送失败：{r.get('msg', r)}"})
@app.route("/bdpan_logout", methods=["POST"])
def bdpan_logout():
    if not is_login():
        return jsonify({"success": False, "message": "未登录"})
    account = Baidu()
    account.logout()
    still = account.verify()
    if still:
        return jsonify({"success": False, "message": "退出失败，登录态仍在，请重试或在容器内执行 bdpan logout"})
    return jsonify({"success": True, "message": "已退出百度网盘"})


@app.route("/account_info")
def account_info():
    if not is_login():
        return jsonify({"success": False, "message": "未登录"})
    account = Baidu()
    info = account.verify()
    return jsonify({
        "success": True,
        "data": {
            "active": bool(info),
            "nickname": account.nickname if info else "",
            "vip_type": account.vip_type if info else None,
            "expires_at": getattr(account, "token_expires_at", "") if info else "",
            "days_left": getattr(account, "token_days_left", None) if info else None,
            "save_root": "我的应用数据/bdpan/",
            "login_hint": "docker exec -it baidu-auto-save bdpan login",
        },
    })


# ---------------- 云端备份：设置自动备份到百度网盘（保留最近 N 份） ----------------
def build_crontab(schedule):
    """把 hours/days/custom 计划换算成 cron。返回 (cron, err)"""
    try:
        mode = (schedule.get("mode") or "hours").strip()
        if mode == "custom":
            raw = str(schedule.get("raw") or "").strip()
            if not raw:
                return "", "请输入自定义 Cron 表达式"
            CronTrigger.from_crontab(raw)
            return raw, ""
        every = int(schedule.get("every") or 0)
        at = (schedule.get("at") or "08:00").strip()
        if mode == "days":
            if every < 1 or every > 30:
                return "", "每N天：天数填 1-30"
            m = re.match(r"^(\d{1,2}):(\d{1,2})$", at)
            if not m:
                return "", "时间格式应为 HH:MM"
            hh, mm = int(m.group(1)), int(m.group(2))
            if hh < 0 or hh > 23 or mm < 0 or mm > 59:
                return "", "时间超出范围"
            return f"{mm} {hh} */{every} * *", ""
        if mode != "hours":
            return "", "不支持的定时模式"
        if every < 1 or every > 24:
            return "", "每N小时：小时数填 1-24"
        return (f"0 */{every} * * *" if every > 1 else "0 * * * *"), ""
    except Exception as e:
        return "", f"定时设置无效：{e}"


def parse_crontab(cron):
    """把常见 cron 反推回界面值；不支持的表达式保留为 custom/raw"""
    raw = (cron or "").strip()
    try:
        parts = raw.split()
        if len(parts) == 5:
            mm, hh, dom, month, dow = parts
            m = re.match(r"^\*/(\d+)$", dom)
            if (m and 1 <= int(m.group(1)) <= 30 and mm.isdigit() and hh.isdigit()
                    and month == "*" and dow == "*"):
                return {"mode": "days", "every": int(m.group(1)), "at": f"{int(hh):02d}:{int(mm):02d}"}
            m = re.match(r"^\*/(\d+)$", hh)
            if (m and 1 <= int(m.group(1)) <= 24 and mm == "0"
                    and dom == "*" and month == "*" and dow == "*"):
                return {"mode": "hours", "every": int(m.group(1)), "at": "08:00"}
            if hh == "*" and mm == "0" and dom == "*" and month == "*" and dow == "*":
                return {"mode": "hours", "every": 1, "at": "08:00"}
    except Exception:
        pass
    if raw:
        return {"mode": "custom", "raw": raw}
    return {"mode": "hours", "every": 1, "at": "08:00"}


CLOUD_BACKUP_PREFIX = "baidu_config_"
CLOUD_BACKUP_SUFFIX = ".json"
CLOUD_BACKUP_LEGACY = "baidu_config.json"
CLOUD_BACKUP_KEEP = 5
CLOUD_BACKUP_DEFAULT_DIR = "_backup"


def _ensure_cloud_backup_default():
    cb = config_data.get("cloud_backup")
    if not isinstance(cb, dict):
        cb = {}
        config_data["cloud_backup"] = cb
    cb.setdefault("enable", True)
    cb.setdefault("dir", CLOUD_BACKUP_DEFAULT_DIR)
    cb.setdefault("last_backup", "")


def _cloud_backup_conf():
    cb = config_data.get("cloud_backup") or {}
    if not isinstance(cb, dict):
        cb = {}
    d = (cb.get("dir") or CLOUD_BACKUP_DEFAULT_DIR).strip().strip("/")
    return cb.get("enable", True), (d or CLOUD_BACKUP_DEFAULT_DIR), cb


def _cloud_list_backups(account, remote_dir):
    """列出云端备份文件（新版时间戳命名 + 兼容旧版单文件），按 mtime 从新到旧"""
    ret = account.run_raw(["ls", remote_dir, "--json"], timeout=60)
    items = []
    if isinstance(ret.get("_list"), list):
        items = ret["_list"]
    elif isinstance(ret.get("list"), list):
        items = ret["list"]
    elif isinstance(ret.get("data"), list):
        items = ret["data"]
    out = []
    for it in items:
        if not isinstance(it, dict):
            continue
        name = it.get("server_filename") or it.get("name") or ""
        if name == CLOUD_BACKUP_LEGACY or (name.startswith("baidu_config") and name.endswith(CLOUD_BACKUP_SUFFIX)):
            out.append({"remote": f"{remote_dir}/{name}", "name": name,
                        "mtime": it.get("server_mtime") or it.get("mtime") or "",
                        "size": it.get("size")})
    out.sort(key=lambda x: x["mtime"], reverse=True)
    return out


def _cloud_download_json(account, remote):
    """从云端下载备份并解析为 dict，返回 (data, err)。data 为 None 表示失败"""
    tmp = ""
    try:
        fd, tmp = tempfile.mkstemp(prefix="baidu_config_dl_", suffix=".json")
        os.close(fd)
        try:
            ret = account.run_raw(["download", remote, tmp, "--json"], timeout=180)
        except Exception as e:
            return None, f"下载失败：{e}"
        if not ret.get("_ok"):
            return None, f"下载失败：{ret.get('_err', '未知错误')}"
        if ret.get("errno") not in (None, 0):
            return None, "云端还没有备份文件（先点左上角保存，或点备份按钮）"
        try:
            with open(tmp, "r", encoding="utf-8") as f:
                data = json.loads(f.read())
        except Exception:
            return None, "云端备份文件损坏（不是有效的 JSON）"
        if not isinstance(data, dict) or not isinstance(data.get("tasklist"), list):
            return None, "云端备份文件格式不正确"
        return data, ""
    finally:
        try:
            if tmp and os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass


def do_cloud_backup(reason=""):
    """把磁盘上的配置文件上传到网盘（时间戳命名），只保留最近 KEEP 份。返回 (ok, msg)"""
    try:
        enable, _, _ = _cloud_backup_conf()
        if not enable:
            return False, "云端备份未开启"
        if not os.path.exists(CONFIG_PATH):
            return False, "本地配置文件不存在"
        account = Baidu()
        _, remote_dir, _ = _cloud_backup_conf()
        ts = time.strftime("%Y%m%d_%H%M%S")
        remote = f"{remote_dir}/{CLOUD_BACKUP_PREFIX}{ts}{CLOUD_BACKUP_SUFFIX}"
        ret = account.run_raw(["upload", CONFIG_PATH, remote, "--json"], timeout=120)
        if not ret.get("_ok"):
            return False, f"上传失败：{ret.get('_err', '未知错误')}"
        if ret.get("errno") not in (None, 0):
            return False, Baidu.err_text(ret, "上传失败")
        # 轮转：只保留最新的 KEEP 份
        count = 1
        try:
            backs = _cloud_list_backups(account, remote_dir)
            for old in backs[CLOUD_BACKUP_KEEP:]:
                try:
                    account.run_raw(["rm", old["remote"], "--json"], timeout=60)
                except Exception:
                    pass
            backs = _cloud_list_backups(account, remote_dir)
            # 已有多份新版备份后，清理旧版单文件，避免混淆
            newones = [b for b in backs if b["name"] != CLOUD_BACKUP_LEGACY]
            if len(newones) >= 2 and any(b["name"] == CLOUD_BACKUP_LEGACY for b in backs):
                try:
                    account.run_raw(["rm", f"{remote_dir}/{CLOUD_BACKUP_LEGACY}", "--json"], timeout=60)
                except Exception:
                    pass
                backs = newones
            count = len(backs) or 1
        except Exception as e:
            logging.error(f">>> 备份轮转清理失败：{e}")
        disp_ts = time.strftime("%Y-%m-%d %H:%M:%S")
        cb = config_data.setdefault("cloud_backup", {})
        if isinstance(cb, dict):
            cb["last_backup"] = disp_ts
            cb["last_result"] = "ok"
            try:
                # 只更新磁盘配置里的备份状态，不能整份写回内存副本：
                # 否则每次定时任务跑完自动备份，都会把刚写进去的 shareurl_ban 抹掉
                with _CONFIG_LOCK:
                    disk = _read_disk_config()
                    if isinstance(disk, dict):
                        dcb = disk.setdefault("cloud_backup", {})
                        if isinstance(dcb, dict):
                            dcb["last_backup"] = disp_ts
                            dcb["last_result"] = "ok"
                        Config.write_json(CONFIG_PATH, disk)
                    else:
                        logging.error(">>> 读取配置失败，跳过备份状态写回（避免覆盖运行状态）")
            except Exception:
                pass
        logging.info(f">>> 云端备份成功（{reason}）：{remote}")
        return True, f"已备份（{disp_ts}），云端保留最近 {count} 份"
    except Exception as e:
        logging.error(f">>> 云端备份异常：{e}")
        return False, f"备份异常：{e}"


def _fire_cloud_backup(reason=""):
    """保存配置后触发（后台线程，不阻塞请求）"""
    try:
        enable, _, _ = _cloud_backup_conf()
        if not enable:
            return
        threading.Thread(target=do_cloud_backup, args=(reason,), daemon=True).start()
    except Exception as e:
        logging.error(f">>> 触发云端备份失败：{e}")


def do_cloud_restore(name=None):
    """从网盘下载备份并恢复为当前配置。name 为空时取最新一份。返回 (ok, msg)"""
    global config_data
    try:
        account = Baidu()
        _, remote_dir, _ = _cloud_backup_conf()
        backs = _cloud_list_backups(account, remote_dir)
        if not backs:
            return False, "云端还没有备份文件（先点保存，或点备份按钮）"
        target = None
        if name:
            target = next((b for b in backs if b["name"] == name), None)
            if target is None:
                return False, "选中的备份不在了，请刷新列表重试"
        else:
            target = backs[0]
        data, err = _cloud_download_json(account, target["remote"])
        if data is None:
            return False, err
        if data.get("crontab"):
            try:
                CronTrigger.from_crontab(data["crontab"])
            except Exception:
                return False, "备份里的定时规则格式不正确，已取消恢复"
        with _CONFIG_LOCK:
            if _run_snapshot().get("running"):
                return False, "任务正在运行，等它结束再恢复配置"
            # WebUI 凭据以当前服务器为准，避免旧备份把登录态覆盖掉
            current_webui = config_data.get("webui")
            if isinstance(current_webui, dict):
                data["webui"] = current_webui
            if not data.get("magic_regex"):
                data["magic_regex"] = MagicRename().magic_regex
            if not isinstance(data.get("schedule"), dict):
                try:
                    data["schedule"] = parse_crontab(data.get("crontab", ""))
                except Exception:
                    data["schedule"] = {"mode": "hours", "every": 1, "at": "08:00"}
            if os.path.exists(CONFIG_PATH):
                try:
                    shutil.copy2(CONFIG_PATH, CONFIG_PATH + ".bak-" + time.strftime("%Y%m%d%H%M%S"))
                except Exception:
                    pass
            Config.write_json(CONFIG_PATH, data)
            config_data = data
        reload_tasks()
        n = len(data.get("tasklist") or [])
        logging.info(f">>> 已从云端恢复配置（{target['name']}）：{n} 个任务")
        return True, f"已恢复 {n} 个任务（{target['mtime'] or target['name']}），页面即将刷新"
    except Exception as e:
        logging.error(traceback.format_exc())
        return False, f"恢复异常：{e}"


def cloud_backup_status():
    """查询云端备份份数及最新一份的信息"""
    try:
        account = Baidu()
        _, remote_dir, _ = _cloud_backup_conf()
        backs = _cloud_list_backups(account, remote_dir)
        if not backs:
            return {"exists": False, "dir": remote_dir, "count": 0, "list": []}
        backups = [
            {"name": b.get("name", ""), "mtime": b.get("mtime", ""), "size": b.get("size"), "latest": i == 0}
            for i, b in enumerate(backs)
        ]
        return {"exists": True, "dir": remote_dir, "count": len(backs),
                "latest": backs[0].get("name", ""), "mtime": backs[0].get("mtime", ""),
                "size": backs[0].get("size"), "list": backups}
    except Exception as e:
        return {"exists": False, "error": str(e)[:200], "list": []}


@app.route("/cloud_backup", methods=["POST"])
def cloud_backup():
    if not is_login():
        return jsonify({"success": False, "message": "未登录"}), 401
    payload = _json_object()
    if payload is None:
        return jsonify({"success": False, "message": "请求体必须是 JSON 对象"}), 400
    action = str(payload.get("action") or "now").strip()
    if action == "restore":
        if _run_snapshot().get("running"):
            return jsonify({"success": False, "message": "任务正在运行，等它结束再恢复配置"})
        name = payload.get("name")
        if name is not None and not isinstance(name, str):
            return jsonify({"success": False, "message": "备份文件名格式不正确"}), 400
        ok, msg = do_cloud_restore(name or None)
        return jsonify({"success": ok, "message": msg})
    if action == "status":
        return jsonify({"success": True, "data": cloud_backup_status()})
    ok, msg = do_cloud_backup("manual")
    return jsonify({"success": ok, "message": msg})


def _try_cloud_restore_on_init():
    """启动时本地无配置文件，尝试从云端拉取最新备份。返回 True/False"""
    try:
        account = Baidu()
        backs = _cloud_list_backups(account, CLOUD_BACKUP_DEFAULT_DIR)
        if not backs:
            return False
        data, _ = _cloud_download_json(account, backs[0]["remote"])
        if data is None:
            return False
        Config.write_json(CONFIG_PATH, data)
        logging.info(">>> 启动时从云端恢复了配置备份")
        return True
    except Exception:
        return False


def _share_item_adapter(item, share_dir=""):
    """分享/目录条目统一为前端需要的形状"""
    sp = (item.get("path") or "").strip().lstrip("/")
    if not sp:
        base = (share_dir or "").strip().strip("/")
        name = item.get("file_name", "")
        sp = f"{base}/{name}".strip("/") if base else name
    entry = {
        "file_name": item.get("file_name", ""),
        "dir": bool(item.get("dir")),
        "fid": sp,
        "fsid": item.get("fsid", ""),
        "size": item.get("size", 0),
        "path": sp,
        "obj_category": item.get("obj_category", ""),
        "updated_at": item.get("updated_at", 0),
    }
    return entry


def _ancestor_paths(rel):
    rel = (rel or "").strip().strip("/")
    if not rel:
        return []
    parts = rel.split("/")
    paths = []
    cur = ""
    for p in parts:
        cur = f"{cur}/{p}".strip("/") if cur else p
        paths.append({"fid": cur, "name": p})
    return paths


def _extract_share_title(raw, url, pwd, items):
    """尽力推导百度分享标题：bdpan 原始字段 → 单一顶层目录名 → 分享页 title"""
    def _pick(d):
        if not isinstance(d, dict):
            return ""
        for k in ("title", "share_title", "shareTitle", "share_name", "shareName", "name"):
            v = d.get(k)
            if isinstance(v, str) and v.strip():
                return v.strip()
        return ""
    if isinstance(raw, dict):
        for cand in (raw, raw.get("data")):
            t = _pick(cand)
            if t:
                return t
        data = raw.get("data")
        if isinstance(data, dict):
            for sub in ("share", "info", "link"):
                t = _pick(data.get(sub))
                if t:
                    return t
    if isinstance(items, list) and len(items) == 1 and items[0].get("dir"):
        name = (items[0].get("file_name") or "").strip()
        if name:
            return name
    t = _shorturl_title(url)
    if t:
        return t
    return ""


def _conv_share_init(url):
    """新版 share/init?surl=xxx 链接转旧版 /s/1xxx（bdpan 只认旧版格式）"""
    try:
        m = re.search(r"pan\.baidu\.com/share/init\?surl=([A-Za-z0-9_\-]+)", url or "")
        if not m:
            return url
        rest = url or ""
        pwdm = re.search(r"[?&]pwd=([A-Za-z0-9]{4})", rest)
        frag = ""
        if "#" in rest:
            frag = "#" + rest.split("#", 1)[1]
        new = "https://pan.baidu.com/s/1" + m.group(1)
        if pwdm:
            new += "?pwd=" + pwdm.group(1)
        return new + frag
    except Exception:
        return url


_TITLE_CACHE = {}
_TITLE_CACHE_LOCK = threading.Lock()
_TITLE_CACHE_TTL = 86400


def _shorturl_title(url):
    """调百度 shorturlinfo 接口拿分享标题（无须登录）；缓存 1 天，避免重复请求"""
    try:
        m = re.search(r"/s/([A-Za-z0-9_\-]+)", _conv_share_init(url or ""))
        if not m:
            return ""
        shorturl = m.group(1)
        with _TITLE_CACHE_LOCK:
            hit = _TITLE_CACHE.get(shorturl)
            if hit and time.time() - hit[0] < _TITLE_CACHE_TTL:
                return hit[1]
        api = "https://pan.baidu.com/api/shorturlinfo?shorturl=" + shorturl + "&root=1"
        req = urllib.request.Request(api, headers={
            "User-Agent": "Mozilla/5.0",
            "Referer": "https://pan.baidu.com/",
        })
        with urllib.request.urlopen(req, timeout=8) as r:
            d = json.loads(r.read().decode("utf-8", "ignore"))
        title = ""
        if not isinstance(d, dict) or d.get("errno") not in (None, 0):
            return ""  # 瞬时接口错误不缓存，避免 24 小时都拿不到标题
        title = (d.get("title") or "").strip()
        title = title if len(title) >= 2 else ""
        with _TITLE_CACHE_LOCK:
            if len(_TITLE_CACHE) >= 512:
                now = time.time()
                for key in [k for k, v in _TITLE_CACHE.items() if now - v[0] >= _TITLE_CACHE_TTL]:
                    _TITLE_CACHE.pop(key, None)
                if len(_TITLE_CACHE) >= 512:
                    _TITLE_CACHE.pop(min(_TITLE_CACHE, key=lambda k: _TITLE_CACHE[k][0]), None)
            _TITLE_CACHE[shorturl] = (time.time(), title)
        return title
    except Exception:
        return ""


@app.route("/get_share_detail", methods=["POST"])
def get_share_detail():
    if not is_login():
        return jsonify({"success": False, "message": "未登录"}), 401
    req = _json_object()
    if req is None:
        return jsonify({"success": False, "message": "请求体必须是 JSON 对象"}), 400
    shareurl = req.get("shareurl", "")
    source_dir = req.get("source_dir", "") or ""
    task = req.get("task") or {}
    magic_regex = req.get("magic_regex", {})
    if not isinstance(shareurl, str) or not shareurl.strip():
        return jsonify({"success": False, "message": "分享链接不能为空"}), 400
    if not isinstance(source_dir, str) or not isinstance(task, dict) or not isinstance(magic_regex, dict):
        return jsonify({"success": False, "message": "请求参数格式不正确"}), 400
    if req.get("pwd") is not None and not isinstance(req.get("pwd"), str):
        return jsonify({"success": False, "message": "提取码格式不正确"}), 400
    if task.get("pwd") is not None and not isinstance(task.get("pwd"), str):
        return jsonify({"success": False, "message": "任务提取码格式不正确"}), 400
    account = Baidu()
    url, pwd, url_subdir = Baidu.extract_share(shareurl, task.get("pwd") or req.get("pwd", ""))
    if not source_dir:
        source_dir = url_subdir
    rs = account.list_share_all(url, pwd, source_dir)
    if not rs.get("ok") and source_dir:
        # 链接里带的目录不在分享里（13042）：退回根目录，别把任务标成失效
        if Baidu._looks_like_bad_source_dir(Baidu.err_text(rs.get("raw"))):
            logging.info(f">>> 分享路径 {source_dir} 不在分享里，改用根目录")
            source_dir = ""
            rs = account.list_share_all(url, pwd, "")
    if not rs.get("ok"):
        detail = Baidu.err_text(rs.get("raw"))
        if Baidu._looks_like_network_error(detail):
            err = "网络异常，暂时无法检查分享链接，请稍后重试"
        else:
            err = Baidu.share_err_hint(rs.get("raw"), detail)
        return jsonify({"success": False, "data": {"error": err}})

    entries = [_share_item_adapter(x, source_dir) for x in rs.get("list", [])]
    need_title = bool(req.get("need_title", True))
    data = {
        "list": entries,
        "paths": _ancestor_paths(source_dir),
        "has_more": False,
        "share": {"title": _extract_share_title(rs.get("raw"), url, pwd, entries) if need_title else ""},
    }

    if task and bool(req.get("preview_regex")):
        try:
            preview_regex(data, task, magic_regex)
        except Exception as e:
            logging.error(f">>> 正则预览失败: {e}")

    return jsonify({"success": True, "data": data})


def preview_regex(data, task, magic_regex):
    mr = MagicRename(magic_regex)
    mr.set_taskname(task.get("taskname", ""))
    account = Baidu()
    rd = account.ls_dir(task.get("savepath", "") or "")
    dir_file_list = [
        {"file_name": x["file_name"], "dir": x["dir"]}
        for x in (rd.get("list", []) if rd.get("ok") else [])
    ]
    dir_filename_list = [d["file_name"] for d in dir_file_list]
    pattern, replace = mr.magic_regex_conv(
        task.get("pattern", ""), task.get("replace", "")
    )
    for share_file in data["list"]:
        search_pattern = (
            task["update_subdir"]
            if share_file["dir"] and task.get("update_subdir")
            else pattern
        )
        try:
            matched = bool(re.search(search_pattern, share_file["file_name"])) if search_pattern else True
        except re.error:
            matched = False
        if not matched:
            continue
        if share_file["dir"]:
            share_file["file_name_re"] = share_file["file_name"]
        else:
            file_name_re = mr.sub(pattern, replace, share_file["file_name"])
            if mr.is_exists(
                file_name_re,
                dir_filename_list,
                task.get("ignore_extension"),
            ):
                share_file["file_name_saved"] = file_name_re
            else:
                share_file["file_name_re"] = file_name_re
    if re.search(r"\{I+\}", replace or ""):
        try:
            mr.set_dir_file_list(dir_file_list, replace)
            mr.sort_file_list(data["list"])
        except Exception as e:
            logging.error(f">>> 序号整理失败: {e}")


@app.route("/get_savepath_detail")
def get_savepath_detail():
    if not is_login():
        return jsonify({"success": False, "message": "未登录"})
    try:
        if fid := request.args.get("fid", None):
            file_list = _get_file_list(fid=fid)
        elif path := request.args.get("path", "/"):
            file_list = _get_file_list(path=path)
        return jsonify({"success": True, "data": file_list})
    except Exception as e:
        return jsonify({"success": False, "data": {"error": str(e)}})


def _get_file_list(fid=None, path=None):
    account = Baidu()
    if fid is not None and fid != "":
        rel = "" if str(fid) == "0" else str(fid)
    elif path:
        rel = str(path)
    else:
        rel = ""
    rel = re.sub(r"/{2,}", "/", rel).strip().strip("/")
    rd = account.ls_dir(rel)
    if not rd.get("ok"):
        raise FileNotFoundError(f"目录不存在或读取失败: /{rel}")
    entries = []
    for x in rd.get("list", []):
        name = x.get("file_name", "")
        full = f"{rel}/{name}".strip("/") if rel else name
        entries.append({
            "file_name": name,
            "dir": bool(x.get("dir")),
            "fid": full,
            "fsid": x.get("fsid", ""),
            "size": x.get("size", 0),
            "path": full,
            "obj_category": x.get("obj_category", ""),
            "updated_at": x.get("updated_at", 0),
        })
    return {"fid": rel or "0", "list": entries, "paths": _ancestor_paths(rel)}


def _path_to_fid(path):
    if not path:
        raise ValueError("路径不能为空")
    rel = re.sub(r"/{2,}", "/", str(path)).strip().strip("/")
    return rel


@app.route("/delete_file", methods=["POST"])
def delete_file():
    if not is_login():
        return jsonify({"success": False, "message": "未登录"}), 401
    if _run_snapshot().get("running"):
        return jsonify({"success": False, "message": "任务正在运行，等它结束再删除文件"}), 409
    try:
        req = _json_object()
        if req is None:
            return jsonify({"success": False, "message": "请求体必须是 JSON 对象"}), 400
        rel = req.get("fid") or _path_to_fid(req.get("path"))
        if rel in ("", "0"):
            raise ValueError("不能删除根目录")
        with _CONFIG_LOCK:
            if _run_snapshot().get("running"):
                return jsonify({"success": False, "message": "任务正在运行，等它结束再删除文件"}), 409
            account = Baidu()
            response = account.delete_paths([rel])
        response["success"] = response.get("code") == 0
        return jsonify(response)
    except Exception as e:
        return jsonify({"success": False, "message": str(e)})


@app.route("/rename_file", methods=["POST"])
def rename_file():
    if not is_login():
        return jsonify({"success": False, "message": "未登录"}), 401
    if _run_snapshot().get("running"):
        return jsonify({"success": False, "message": "任务正在运行，等它结束再重命名"}), 409
    try:
        req = _json_object()
        if req is None:
            return jsonify({"success": False, "message": "请求体必须是 JSON 对象"}), 400
        rel = req.get("fid") or _path_to_fid(req.get("path"))
        file_name = req.get("file_name")
        if rel and file_name:
            save_dir = rel.rsplit("/", 1)[0] if "/" in rel else ""
            old_name = rel.rsplit("/", 1)[-1]
            with _CONFIG_LOCK:
                if _run_snapshot().get("running"):
                    return jsonify({"success": False, "message": "任务正在运行，等它结束再重命名"}), 409
                account = Baidu()
                ok, raw = account.rename_file(save_dir, old_name, file_name)
            response = {"code": 0 if ok else 1, "message": "ok" if ok else json.dumps(raw, ensure_ascii=False)[:300]}
            response["success"] = ok
            return jsonify(response)
        else:
            raise ValueError("缺失必要字段: fid/path, file_name")
    except Exception as e:
        return jsonify({"success": False, "message": str(e)})


@app.route("/api/add_task", methods=["POST"])
def add_task():
    global config_data
    if not is_login():
        return jsonify({"success": False, "code": 1, "message": "未登录"}), 401
    request_data = _json_object()
    if request_data is None:
        return jsonify({"success": False, "code": 2, "message": "请求体必须是 JSON 对象"}), 400
    for field in ("taskname", "shareurl", "savepath"):
        if not isinstance(request_data.get(field), str) or not request_data[field].strip():
            return jsonify({"success": False, "code": 2, "message": f"缺少或无效的必要字段: {field}"}), 400
    if not request_data.get("addition"):
        request_data["addition"] = task_plugins_config_default
    with _CONFIG_LOCK:
        if _run_snapshot().get("running"):
            return jsonify({"success": False, "code": 3, "message": "任务正在运行，等它结束再添加"}), 409
        disk = _fresh_config_base()
        if disk is None:
            return jsonify({"success": False, "code": 4, "message": "读取配置失败，请稍后重试"}), 503
        disk.setdefault("tasklist", []).append(request_data)
        config_data = disk
        Config.write_json(CONFIG_PATH, config_data)
    _fire_cloud_backup("add_task")
    logging.info(f">>> 通过API添加任务: {request_data['taskname']}")
    return jsonify({"success": True, "code": 0, "message": "任务添加成功", "data": request_data})


def run_python(script_path=SCRIPT_PATH, config_path=CONFIG_PATH):
    logging.info(">>> 定时运行任务")
    run_id = _run_start("schedule", "定时任务")
    if run_id is None:
        logging.warning(">>> 已有任务正在运行，跳过这次定时执行")
        return
    try:
        _do_run_python(script_path, config_path)
    finally:
        _run_end(run_id)


def _do_run_python(script_path, config_path):
    timed_out = {"flag": False}
    try:
        proc = subprocess.Popen(
            [PYTHON_PATH, "-u", script_path, config_path],
            shell=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            start_new_session=True,
        )
    except Exception as e:
        logging.error(f">>> 定时任务启动失败: {e}")
        try:
            do_cloud_backup("schedule")
        except Exception:
            pass
        return

    def kill_process():
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    def _kill():
        timed_out["flag"] = True
        kill_process()

    killer = threading.Timer(TASK_TIMEOUT, _kill)
    killer.daemon = True
    killer.start()
    completed = False
    try:
        for line in proc.stdout:
            line = line.rstrip()
            if line:
                logging.info(line)
        proc.wait()
        completed = True
    except Exception as e:
        logging.error(f">>> 定时任务读取输出失败: {e}")
    finally:
        if not completed and proc.poll() is None:
            kill_process()
        killer.cancel()
        try:
            proc.stdout.close()
        except Exception:
            pass
        if proc.poll() is None:
            try:
                proc.wait(timeout=10)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=5)
                except Exception:
                    pass
    if timed_out["flag"]:
        logging.error(f">>> 任务执行超时(>{TASK_TIMEOUT}s)，强制终止")
    elif proc.returncode == 0:
        logging.info(">>> 任务执行成功")
    else:
        logging.error(f">>> 任务执行失败，返回码: {proc.returncode}")
    try:
        do_cloud_backup("schedule")
    except Exception as e:
        logging.error(f">>> 定时任务后自动备份失败：{e}")
    logging.debug(">>> run_python 函数执行完成")


def reload_tasks():
    if crontab := config_data.get("crontab"):
        if scheduler.state == 1:
            scheduler.pause()
        trigger = CronTrigger.from_crontab(crontab)
        scheduler.remove_all_jobs()
        scheduler.add_job(
            run_python,
            trigger=trigger,
            args=[SCRIPT_PATH, CONFIG_PATH],
            id=SCRIPT_PATH,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=300,
            replace_existing=True,
        )
        if scheduler.state == 0:
            scheduler.start()
        elif scheduler.state == 2:
            scheduler.resume()
        scheduler_state_map = {0: "停止", 1: "运行", 2: "暂停"}
        logging.info(">>> 重载调度器")
        logging.info(f"调度状态: {scheduler_state_map[scheduler.state]}")
        logging.info(f"定时规则: {crontab}")
        logging.info(f"现有任务: {scheduler.get_jobs()}")
        return True
    else:
        logging.info(">>> no crontab")
        return False


def init():
    global config_data, task_plugins_config_default
    logging.info(">>> 初始化配置")
    if not os.path.exists(CONFIG_PATH):
        if not os.path.exists(os.path.dirname(CONFIG_PATH)):
            os.makedirs(os.path.dirname(CONFIG_PATH))
        if not _try_cloud_restore_on_init():
            with open("baidu_config.json", "rb") as src, open(CONFIG_PATH, "wb") as dest:
                dest.write(src.read())

    config_data = Config.read_json(CONFIG_PATH)
    _ensure_cloud_backup_default()
    if not config_data.get("magic_regex"):
        config_data["magic_regex"] = MagicRename().magic_regex

    config_data["webui"] = {
        "username": os.environ.get("WEBUI_USERNAME")
        or config_data.get("webui", {}).get("username", "admin"),
        "password": os.environ.get("WEBUI_PASSWORD")
        or config_data.get("webui", {}).get("password", "admin123"),
    }

    if not config_data.get("crontab"):
        config_data["crontab"] = os.environ.get("CRON", "0 8,18,20 * * *")
    if not isinstance(config_data.get("schedule"), dict):
        try:
            config_data["schedule"] = parse_crontab(config_data.get("crontab", ""))
        except Exception:
            config_data["schedule"] = {"mode": "hours", "every": 1, "at": "08:00"}

    _, plugins_config_default, task_plugins_config_default = Config.load_plugins()
    for name, config in plugins_config_default.items():
        for key, value in config.items():
            config[key] = (
                config_data.setdefault("plugins", {})
                .setdefault(name, {})
                .get(key, value)
            )
    config_data["plugins"] = plugins_config_default

    Config.write_json(CONFIG_PATH, config_data)


if __name__ == "__main__":
    init()
    reload_tasks()
    logging.info(">>> 启动Web服务")
    logging.info(f"运行在: http://{HOST}:{PORT}")
    app.run(
        debug=DEBUG,
        host=HOST,
        port=PORT,
    )

