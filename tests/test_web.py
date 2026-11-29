import importlib.util
import json
import os
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

spec = importlib.util.spec_from_file_location("runmod", ROOT / "app" / "run.py")
R = importlib.util.module_from_spec(spec)
spec.loader.exec_module(R)


def test_run_generation_and_config_fail_closed():
    with R._RUN_LOCK:
        R._RUN_STATE.update({"running": False, "kind": "", "task": "", "started": 0.0, "generation": 0})
    gen1 = R._run_start("manual", "A")
    assert gen1 == 1
    assert R._run_start("manual", "B") is None
    R._run_end(999)
    assert R._run_snapshot()["running"] is True
    R._run_end(gen1)
    assert R._run_snapshot()["running"] is False
    with patch.object(R, "_read_disk_config", return_value=None):
        assert R._fresh_config_base() is None
    old_config = R.config_data
    R.config_data = {"webui": {"username": "admin", "password": "pw"}}
    with patch.object(R, "_read_disk_config", return_value={"webui": {"username": "admin"}}):
        assert R._fresh_config_base()["webui"]["password"] == "pw"
    R.config_data = old_config


def test_web_merge_and_title_fast_path():
    tasks = [{"taskname": "A", "shareurl": "https://pan.baidu.com/s/same", "savepath": "/a"}]
    disk = [
        {"taskname": "A", "shareurl": "https://pan.baidu.com/s/same", "savepath": "/a", "shareurl_ban": "bad"},
        {"taskname": "B", "shareurl": "https://pan.baidu.com/s/same", "savepath": "/b"},
    ]
    assert R._merge_task_ban_flags(tasks, disk) == 1
    assert tasks[0]["shareurl_ban"] == "bad" and "shareurl_ban" not in disk[1]
    with patch.object(R, "_shorturl_title", side_effect=AssertionError("should not call")):
        title = R._extract_share_title(
            {}, "https://pan.baidu.com/s/x", "", [{"file_name": "Folder", "dir": True}]
        )
    assert title == "Folder"


def test_request_validation_update_and_restore():
    with tempfile.TemporaryDirectory() as td:
        cfg_path = os.path.join(td, "config.json")
        base = {
            "webui": {"username": "admin", "password": "pw"},
            "tasklist": [{"taskname": "A", "shareurl": "https://pan.baidu.com/s/x", "savepath": "/a"}],
            "crontab": "0 */4 * * *",
            "schedule": {"mode": "hours", "every": 4, "at": "08:00"},
            "magic_regex": {},
            "push_config": {},
            "plugins": {},
        }
        with open(cfg_path, "w", encoding="utf-8") as f:
            json.dump(base, f)
        R.CONFIG_PATH = cfg_path
        R.config_data = json.loads(json.dumps(base))
        token = R.get_login_token()
        client = R.app.test_client()

        assert client.post(f"/update?token={token}", json=["bad"]).status_code == 400
        assert client.post(f"/update?token={token}", json={"tasklist": "bad"}).status_code == 400
        before = open(cfg_path, encoding="utf-8").read()
        assert client.post(f"/update?token={token}", json={"crontab": "not a cron"}).status_code == 400
        assert open(cfg_path, encoding="utf-8").read() == before
        assert client.post(
            "/api/add_task?token=" + token,
            json={"taskname": 1, "shareurl": "x", "savepath": "/x"},
        ).status_code == 400
        assert client.post("/run_script_now?token=" + token, json={"tasklist": "bad"}).status_code == 400

        with patch.object(R, "reload_tasks", return_value=True), patch.object(R, "_fire_cloud_backup"):
            resp = client.post(f"/update?token={token}", json={
                "tasklist": base["tasklist"],
                "schedule": {"mode": "hours", "every": 4, "at": "08:00"},
            })
            assert resp.status_code == 200, resp.get_json()
            resp2 = client.post("/api/add_task?token=" + token, json={
                "taskname": "B", "shareurl": "https://pan.baidu.com/s/y", "savepath": "/b",
            })
            assert resp2.status_code == 200, resp2.get_json()
        saved = json.load(open(cfg_path, encoding="utf-8"))
        assert len(saved["tasklist"]) == 2

        backup = {
            "tasklist": [{"taskname": "R", "shareurl": "https://pan.baidu.com/s/z", "savepath": "/r"}],
            "crontab": "0 */4 * * *",
            "magic_regex": {},
        }
        with patch.object(R, "_cloud_list_backups", return_value=[{"remote": "x", "name": "b", "mtime": ""}]), \
             patch.object(R, "_cloud_download_json", return_value=(backup, "")), \
             patch.object(R, "reload_tasks", return_value=True):
            ok, msg = R.do_cloud_restore()
        assert ok, msg
        restored = json.load(open(cfg_path, encoding="utf-8"))
        assert restored["webui"] == base["webui"]
        assert restored["magic_regex"]
        assert isinstance(restored["schedule"], dict)


def test_manual_timeout_cleans_state():
    with tempfile.TemporaryDirectory() as td:
        script = os.path.join(td, "sleep.py")
        with open(script, "w", encoding="utf-8") as f:
            f.write("import time\nprint('started', flush=True)\ntime.sleep(10)\nprint('finished', flush=True)\n")
        cfg = os.path.join(td, "config.json")
        with open(cfg, "w", encoding="utf-8") as f:
            json.dump({"webui": {"username": "admin", "password": "pw"}, "tasklist": [], "crontab": "0 */4 * * *"}, f)
        R.CONFIG_PATH = cfg
        R.config_data = json.load(open(cfg, encoding="utf-8"))
        R.PYTHON_PATH = sys.executable
        R.SCRIPT_PATH = script
        R.TASK_TIMEOUT = 1
        token = R.get_login_token()
        started = time.time()
        resp = R.app.test_client().post(f"/run_script_now?token={token}", json={})
        body = resp.get_data(as_text=True)
        assert resp.status_code == 200
        assert "started" in body and "任务执行超时" in body and "finished" not in body
        assert time.time() - started < 5
        assert R._run_snapshot()["running"] is False


def test_manual_disconnect_kills_child():
    with tempfile.TemporaryDirectory() as td:
        script = os.path.join(td, "sleep.py")
        with open(script, "w", encoding="utf-8") as f:
            f.write("import time\nprint('started', flush=True)\ntime.sleep(10)\n")
        cfg = os.path.join(td, "config.json")
        with open(cfg, "w", encoding="utf-8") as f:
            json.dump({"webui": {"username": "admin", "password": "pw"}, "tasklist": [], "crontab": "0 */4 * * *"}, f)
        R.CONFIG_PATH = cfg
        R.config_data = json.load(open(cfg, encoding="utf-8"))
        R.PYTHON_PATH = sys.executable
        R.SCRIPT_PATH = script
        R.TASK_TIMEOUT = 30
        token = R.get_login_token()
        client = R.app.test_client()
        resp = client.post(f"/run_script_now?token={token}", json={}, buffered=False)
        iterator = iter(resp.response)
        first = next(iterator)
        assert b"started" in first, first
        started = time.time()
        resp.close()
        assert time.time() - started < 3
        assert R._run_snapshot()["running"] is False


def test_pushplus_timeout():
    import notify
    notify.push_config["PUSH_PLUS_TOKEN"] = "x"

    class Resp:
        def json(self):
            return {"code": 200, "data": "ok"}

    with patch.object(notify.requests, "post", return_value=Resp()) as post:
        notify.pushplus_bot("t", "c")
        assert post.call_args.kwargs.get("timeout") == 20


if __name__ == "__main__":
    for fn in (
        test_run_generation_and_config_fail_closed,
        test_web_merge_and_title_fast_path,
        test_request_validation_update_and_restore,
        test_manual_timeout_cleans_state,
        test_manual_disconnect_kills_child,
        test_pushplus_timeout,
    ):
        fn()
        print(fn.__name__, "OK")
    print("ALL WEB TESTS PASSED")
