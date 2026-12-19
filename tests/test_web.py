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


def test_custom_cron_roundtrip():
    for raw in ("0 8,18,20 * * *", "0 8 */2 * 5"):
        schedule = R.parse_crontab(raw)
        assert schedule == {"mode": "custom", "raw": raw}, schedule
        assert R.build_crontab(schedule) == (raw, "")
    cron, err = R.build_crontab({"mode": "custom", "raw": "not a cron"})
    assert not cron and err


def test_share_browse_skips_regex_preview_unless_requested():
    R.config_data = {"webui": {"username": "admin", "password": "pw"}}
    token = R.get_login_token()
    client = R.app.test_client()

    class FakeBaidu:
        @staticmethod
        def extract_share(url, pwd=""):
            return url, pwd, ""

        def list_share_all(self, url, pwd, source_dir):
            return {"ok": True, "list": [{"file_name": "a.mkv", "dir": False, "fsid": "1", "path": "a.mkv"}], "raw": {}}

    payload = {"shareurl": "https://pan.baidu.com/s/x", "task": {"savepath": "/a"}, "need_title": False}
    with patch.object(R, "Baidu", FakeBaidu), patch.object(R, "preview_regex") as preview:
        assert client.post(f"/get_share_detail?token={token}", json=payload).status_code == 200
        preview.assert_not_called()
        payload["preview_regex"] = True
        assert client.post(f"/get_share_detail?token={token}", json=payload).status_code == 200
        preview.assert_called_once()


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
        assert R.config_data["crontab"] == "0 */4 * * *"
        with patch.object(R.Config, "write_json", side_effect=OSError("write failed")):
            assert client.post(f"/update?token={token}", json={"push_config": {"NEW": "rejected"}}).status_code == 500
        assert "NEW" not in R.config_data.get("push_config", {})
        assert open(cfg_path, encoding="utf-8").read() == before
        assert client.post(
            "/api/add_task?token=" + token,
            json={"taskname": 1, "shareurl": "x", "savepath": "/x"},
        ).status_code == 400
        assert client.post("/run_script_now?token=" + token, json={"tasklist": "bad"}).status_code == 400
        assert client.post("/test_push?token=" + token, json=[]).status_code == 400
        assert client.post("/delete_file?token=" + token, json=[]).status_code == 400
        assert client.post("/rename_file?token=" + token, json=[]).status_code == 400
        run_id = R._run_start("manual", "guard-test")
        try:
            assert client.post("/delete_file?token=" + token, json={"path": "/a"}).status_code == 409
            assert client.post("/rename_file?token=" + token, json={"path": "/a", "file_name": "b"}).status_code == 409
        finally:
            R._run_end(run_id)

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


def test_cloud_backup_list_and_restore_by_name():
    with tempfile.TemporaryDirectory() as td:
        cfg_path = os.path.join(td, "config.json")
        base = {
            "webui": {"username": "admin", "password": "pw"},
            "tasklist": [{"taskname": "Now", "shareurl": "https://pan.baidu.com/s/now", "savepath": "/now"}],
            "crontab": "0 */4 * * *",
            "schedule": {"mode": "hours", "every": 4, "at": "08:00"},
            "magic_regex": {},
        }
        with open(cfg_path, "w", encoding="utf-8") as f:
            json.dump(base, f)
        R.CONFIG_PATH = cfg_path
        R.config_data = json.loads(json.dumps(base))
        client = R.app.test_client()
        token = R.get_login_token()

        backups = [
            {"remote": "_backup/new.json", "name": "new.json", "mtime": "2026-12-03T20:02:31+08:00", "size": 6922},
            {"remote": "_backup/old.json", "name": "old.json", "mtime": "2026-12-03T00:19:41+08:00", "size": 6912},
        ]
        with patch.object(R, "_cloud_list_backups", return_value=backups):
            resp = client.post(f"/cloud_backup?token={token}", json={"action": "status"})
            assert resp.status_code == 200
            data = resp.get_json()["data"]
            assert data["count"] == 2
            assert [b["name"] for b in data["list"]] == ["new.json", "old.json"]
            assert data["list"][0]["latest"] is True and data["list"][1]["latest"] is False
            assert data["latest"] == "new.json" and data["mtime"].startswith("2026-12-03T20:02")

        old = {
            "tasklist": [{"taskname": "Old", "shareurl": "https://pan.baidu.com/s/old", "savepath": "/old"}],
            "crontab": "0 */4 * * *",
            "magic_regex": {},
        }
        picked = {}

        def fake_download(account, remote):
            picked["remote"] = remote
            return old, ""

        with patch.object(R, "_cloud_list_backups", return_value=backups), \
             patch.object(R, "_cloud_download_json", side_effect=fake_download), \
             patch.object(R, "reload_tasks", return_value=True):
            resp = client.post(f"/cloud_backup?token={token}",
                               json={"action": "restore", "name": "old.json"})
            assert resp.get_json()["success"], resp.get_json()
        assert picked["remote"] == "_backup/old.json"
        restored = json.load(open(cfg_path, encoding="utf-8"))
        assert restored["tasklist"][0]["taskname"] == "Old"

        # 不存在的名字必须拒绝，且不能改动当前配置
        before = open(cfg_path, encoding="utf-8").read()
        with patch.object(R, "_cloud_list_backups", return_value=backups), \
             patch.object(R, "_cloud_download_json") as download:
            resp = client.post(f"/cloud_backup?token={token}",
                               json={"action": "restore", "name": "../../etc/passwd"})
            assert not resp.get_json()["success"]
            download.assert_not_called()
        assert open(cfg_path, encoding="utf-8").read() == before


def test_auth_url_rewrites_redirect_to_panel():
    R.config_data = {"webui": {"username": "admin", "password": "pw"}}
    client = R.app.test_client()
    token = R.get_login_token()

    class FakeAccount:
        def get_auth_url(self):
            return {"ok": True,
                    "auth_url": "https://pan.baidu.com/union/oauth/authorize?"
                                "client_id=x&key=y&redirect_uri=http%3A%2F%2Flocalhost%3A8902%2Fbaidu%2Foauth"
                                "&response_type=cli&state=xpancli%3Aabc",
                    "expires_at": "2027-01-17"}

        def verify(self):
            return True

        def logout(self):
            pass

    with patch.object(R, "Baidu", FakeAccount), patch.object(R, "_start_auth_claim"):
        resp = client.get(f"/bdpan_auth_url?token={token}")
        assert resp.status_code == 200
        url = resp.get_json()["auth_url"]
        assert "redirect_uri=http%3A%2F%2Flocalhost%3A8902" not in url, url
        assert "redirect_uri=" in url and "state=xpancli%3Aabc" in url
        # 回调应指向当前面板 host（测试客户端为 localhost），不再是 bdpan 的 8902
        assert "redirect_uri=http%3A%2F%2Flocalhost%2F" in url, url

        resp2 = client.post(f"/bdpan_reauth_url?token={token}", json={})
        assert resp2.get_json()["success"]
        assert "localhost%3A8902" not in resp2.get_json()["auth_url"]


def test_reauth_url_logs_out_first():
    R.config_data = {"webui": {"username": "admin", "password": "pw"}}
    client = R.app.test_client()
    token = R.get_login_token()
    calls = []

    class FakeAccount:
        def verify(self):
            calls.append("verify")
            return True

        def logout(self):
            calls.append("logout")

        def get_auth_url(self):
            calls.append("auth_url")
            return {"ok": True, "auth_url": "https://pan.baidu.com/union/oauth/authorize?x=1",
                    "expires_at": "2027-01-17"}

    with patch.object(R, "Baidu", FakeAccount):
        resp = client.post(f"/bdpan_reauth_url?token={token}", json={})
        assert resp.status_code == 200, resp.get_json()
        data = resp.get_json()
        assert data["success"] and data["auth_url"].startswith("https://pan.baidu.com/")
        assert data["expires_at"] == "2027-01-17"
    assert calls == ["verify", "logout", "auth_url"], calls

    # 未登录的面板用户不能直接调用
    bad = R.app.test_client()
    assert bad.post("/bdpan_reauth_url", json={}).status_code == 401 or \
        not bad.post("/bdpan_reauth_url", json={}).get_json().get("success")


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


def test_scheduled_paths_with_spaces_and_timeout():
    with tempfile.TemporaryDirectory(prefix="dsh path ") as td:
        script = os.path.join(td, "scheduled task.py")
        cfg = os.path.join(td, "config file.json")
        marker = os.path.join(td, "marker.txt")
        with open(script, "w", encoding="utf-8") as f:
            f.write(f"import time\nopen({marker!r}, 'w').write('ok')\nprint('scheduled', flush=True)\ntime.sleep(10)\n")
        with open(cfg, "w", encoding="utf-8") as f:
            json.dump({"webui": {"username": "admin", "password": "pw"}, "tasklist": [], "crontab": "0 */4 * * *"}, f)
        R.PYTHON_PATH = sys.executable
        R.TASK_TIMEOUT = 1
        with patch.object(R, "do_cloud_backup", return_value=(True, "stub")):
            started = time.time()
            R.run_python(script, cfg)
            assert time.time() - started < 5
        assert os.path.exists(marker)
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
        test_custom_cron_roundtrip,
        test_share_browse_skips_regex_preview_unless_requested,
        test_request_validation_update_and_restore,
        test_cloud_backup_list_and_restore_by_name,
        test_auth_url_rewrites_redirect_to_panel,
        test_reauth_url_logs_out_first,
        test_manual_timeout_cleans_state,
        test_scheduled_paths_with_spaces_and_timeout,
        test_manual_disconnect_kills_child,
        test_pushplus_timeout,
    ):
        fn()
        print(fn.__name__, "OK")
    print("ALL WEB TESTS PASSED")
