import os
import sys
import time
import types
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import baidu_auto_save as B
from baidu_auto_save import Baidu, MagicRename
from treelib import Tree

# 去掉测试里的固定等待，保留真实时钟供轮询逻辑使用
B.time = types.SimpleNamespace(sleep=lambda *args, **kwargs: None, time=time.time, strftime=time.strftime)
B.NOTIFYS.clear()
B.AUTH_REQUIRED = False


def item(name, fsid, directory=False):
    return {"file_name": name, "fsid": fsid, "dir": directory, "path": name, "size": 0, "updated_at": 0}


def account_without_threads():
    account = Baidu()
    account._prefetch_workers = 0
    account.ensure_dir = lambda rel: True
    return account


def test_magic_rename():
    mr = MagicRename()
    assert mr.is_exists("a.mp4", ["a.mp4", "b.mkv"]) == "a.mp4"
    assert mr.is_exists("a.mkv", ["a.mp4"], True) == "a"
    assert mr.is_exists("Show.{I}.mkv", ["Show.1.mkv"], True) == "Show.1"
    assert mr.is_exists("Show.{I}.mkv", ["Show.1.mkv"], True) == "Show.1"
    assert mr.is_exists("Show.{I}.mkv", ["Show.1.mkv.bak"], True) is None
    assert mr.is_exists("Show.{II}.mkv", ["Show.01.mkv"]) == "Show.01.mkv"
    mr.magic_variable["{I}"] = 99
    assert MagicRename().magic_variable["{I}"] == 1
    assert mr.sub("", "{SXX}", "no-season.mkv") == "S01"


def test_transfer_only_records_successes():
    account = account_without_threads()
    share_items = [item(f"old{i:02d}.mkv", f"f{i:02d}") for i in range(1, 52)]
    account.list_share_all = lambda *args, **kwargs: {
        "ok": True, "list": [dict(x) for x in share_items], "has_more": False, "raw": {}
    }
    account.ls_dir = lambda *args, **kwargs: {"ok": True, "list": []}

    def transfer(url, fsids, pwd, target):
        if "f51" in fsids:
            return {"ok": False, "err": "batch failed"}
        return {"ok": True}

    account.transfer_select = transfer
    tree = account.dir_check_and_save(
        {"taskname": "T", "savepath": "/test", "pattern": "", "replace": ""},
        "https://pan.baidu.com/s/x", "", "", "",
    )
    assert tree.size(1) == 50
    assert all(node.data.get("fsid") != "f51" for node in tree.all_nodes())

    account2 = account_without_threads()
    account2.list_share_all = lambda *args, **kwargs: {
        "ok": True, "list": [item("good.mkv", "1"), item("bad.mkv", "")], "has_more": False, "raw": {}
    }
    account2.ls_dir = lambda *args, **kwargs: {"ok": True, "list": []}
    account2.transfer_select = lambda *args, **kwargs: {"ok": True}
    tree2 = account2.dir_check_and_save(
        {"taskname": "T", "savepath": "/test", "pattern": "", "replace": ""},
        "https://pan.baidu.com/s/x", "", "", "",
    )
    assert tree2.size(1) == 1


def test_async_rename_wait_and_timeout():
    account = account_without_threads()
    tree = Tree()
    tree.create_node("root", "root", data={"is_dir": True})
    tree.create_node(
        "old.mkv", "f1", parent="root",
        data={"file_name": "old.mkv", "file_name_re": "new.mkv", "path": "/test/new.mkv", "is_dir": False},
    )
    checks = {"n": 0}

    def ls_until_visible(rel):
        checks["n"] += 1
        files = [item("old.mkv", "1")] if checks["n"] >= 2 else []
        return {"ok": True, "list": files}

    account.ls_dir = ls_until_visible
    renamed = []
    account.rename_file = lambda d, o, n: (renamed.append((d, o, n)), (True, {}))[1]
    ready = account.wait_for_items(tree, timeout=10)
    assert ready == {("/test", "old.mkv")}
    account.do_rename(tree, ready=ready)
    assert renamed == [("/test", "old.mkv", "new.mkv")]

    account2 = account_without_threads()
    account2.ls_dir = lambda *args, **kwargs: {"ok": True, "list": []}
    renamed2 = []
    account2.rename_file = lambda d, o, n: (renamed2.append((d, o, n)), (True, {}))[1]
    ready2 = account2.wait_for_items(tree, timeout=0)
    account2.do_rename(tree, ready=ready2)
    assert ready2 == set() and renamed2 == []


def test_wait_for_items_parallel_dirs():
    account = Baidu()
    account._prefetch_workers = 2
    tree = Tree()
    tree.create_node("root", "root", data={"is_dir": True})
    for directory in ("a", "b"):
        tree.create_node(
            directory, directory, parent="root",
            data={"file_name": f"{directory}.mkv", "file_name_re": f"{directory}.mkv",
                  "path": f"/test/{directory}/{directory}.mkv", "is_dir": False},
        )
    account.ls_dir = lambda rel: {"ok": True, "list": [item(rel.rsplit("/", 1)[-1] + ".mkv", rel)]}
    try:
        ready = account.wait_for_items(tree, timeout=5)
        assert ready == {("/test/a", "a.mkv"), ("/test/b", "b.mkv")}, ready
    finally:
        if account._executor is not None:
            account._executor.shutdown(wait=True)


def test_wait_for_items_respects_deadline():
    account = Baidu()
    account._prefetch_workers = 1
    tree = Tree()
    tree.create_node("root", "root", data={"is_dir": True})
    for directory in ("a", "b", "c", "d"):
        tree.create_node(
            directory, directory, parent="root",
            data={"file_name": f"{directory}.mkv", "file_name_re": f"{directory}.mkv",
                  "path": f"/test/{directory}/{directory}.mkv", "is_dir": False},
        )

    def slow_ls(rel):
        time.sleep(0.8)
        return {"ok": True, "list": [item(rel.rsplit("/", 1)[-1] + ".mkv", rel)]}

    account.ls_dir = slow_ls
    old_sleep = B.time.sleep
    B.time.sleep = time.sleep
    try:
        started = time.monotonic()
        account.wait_for_items(tree, timeout=1)
        assert time.monotonic() - started < 2.0
    finally:
        B.time.sleep = old_sleep
        if account._executor is not None:
            account._executor.shutdown(wait=True)


def test_wait_for_items_single_dir_respects_deadline():
    account = account_without_threads()
    tree = Tree()
    tree.create_node("root", "root", data={"is_dir": True})
    tree.create_node(
        "a", "a", parent="root",
        data={"file_name": "a.mkv", "file_name_re": "a.mkv", "path": "/test/a/a.mkv", "is_dir": False},
    )
    account.ls_dir = lambda rel: (time.sleep(0.8), {"ok": True, "list": [item("a.mkv", "1")]})[1]
    old_sleep = B.time.sleep
    B.time.sleep = time.sleep
    try:
        started = time.monotonic()
        account.wait_for_items(tree, timeout=0.2)
        assert time.monotonic() - started < 0.6
    finally:
        B.time.sleep = old_sleep


def test_ban_retention_and_cache_invalidation():
    account = account_without_threads()
    task = {
        "taskname": "T", "shareurl": "https://pan.baidu.com/s/x", "savepath": "/test",
        "shareurl_ban": "old ban", "shareurl_ban_at": time.time() - 13 * 3600,
    }
    account.list_share_all = lambda *args, **kwargs: {"ok": False, "list": [], "raw": {"error": "timeout"}}
    assert account.do_save_task(task) is None
    assert task.get("shareurl_ban") == "old ban"
    account.list_share_all = lambda *args, **kwargs: {
        "ok": True, "list": [item("same.mkv", "1")], "has_more": False, "raw": {}
    }
    account.ls_dir = lambda *args, **kwargs: {"ok": True, "list": [item("same.mkv", "1")]}
    assert account.do_save_task(task) is None
    assert "shareurl_ban" not in task

    account._ls_cache = {"test": [item("old.mkv", "1")], "test/sub": [item("x", "2")]}
    account._run = lambda *args, **kwargs: {"_ok": True, "errno": 0}
    assert account.rename_file("test", "old.mkv", "new.mkv")[0]
    assert "test" not in account._ls_cache and "test/sub" in account._ls_cache
    account._ls_cache["test"] = [item("sub", "3")]
    assert account.delete_paths(["test/sub"])["code"] == 0
    assert "test" not in account._ls_cache and "test/sub" not in account._ls_cache


def test_sequential_tasks_do_not_duplicate_transfer():
    share_url = "https://pan.baidu.com/s/same"
    task = {"taskname": "T", "shareurl": share_url, "savepath": "/test", "pattern": "", "replace": ""}

    # 正常落盘：等待逻辑刷新本地缓存，第二个任务直接跳过
    account = account_without_threads()
    state = {"visible": False}
    calls = []
    account.list_share_all = lambda *args, **kwargs: {
        "ok": True, "list": [item("same.mkv", "1")], "has_more": False, "raw": {}
    }
    account.ls_dir = lambda *args, **kwargs: {
        "ok": True, "list": [item("same.mkv", "1")] if state["visible"] else []
    }
    def transfer(url, fsids, pwd, target):
        calls.append(list(fsids))
        state["visible"] = True
        return {"ok": True}
    account.transfer_select = transfer
    assert account.do_save_task(dict(task)) is not None
    assert account.do_save_task(dict(task)) is None
    assert calls == [["1"]], calls
    assert account._ls_cache["test"][0]["file_name"] == "same.mkv"

    # 超时未落盘：本轮已提交记录仍阻止第二个任务重复提交
    account2 = account_without_threads()
    calls2 = []
    account2.list_share_all = account.list_share_all
    account2.ls_dir = lambda *args, **kwargs: {"ok": True, "list": []}
    def transfer2(url, fsids, pwd, target):
        calls2.append(list(fsids))
        return {"ok": True}
    account2.transfer_select = transfer2
    with patch.dict(os.environ, {"RENAME_WAIT_SECONDS": "0"}):
        assert account2.do_save_task(dict(task)) is not None
        assert account2.do_save_task(dict(task)) is None
    assert calls2 == [["1"]], calls2


def test_duplicate_url_merge_and_bdpan_flags():
    disk = [
        {"taskname": "A", "shareurl": "https://pan.baidu.com/s/same", "savepath": "/a"},
        {"taskname": "B", "shareurl": "https://pan.baidu.com/s/same", "savepath": "/b"},
    ]
    run = [{"taskname": "A", "shareurl": "https://pan.baidu.com/s/same", "savepath": "/a", "shareurl_ban": "bad"}]
    merged = B.merge_task_ban_flags(disk, run)
    assert merged[0].get("shareurl_ban") == "bad"
    assert "shareurl_ban" not in merged[1]

    account = Baidu()
    fake = types.SimpleNamespace(stdout='{"authenticated": true}', stderr="", returncode=0)
    with patch.object(B.subprocess, "run", return_value=fake) as run_mock:
        account._run(["whoami", "--json"])
        assert run_mock.call_args.args[0][1] == "--no-check-update"

    failed = types.SimpleNamespace(stdout='{"error":"disk full"}', stderr="", returncode=1)
    with patch.object(B.subprocess, "run", return_value=failed):
        assert account._run(["ls", ".", "--json"])["_ok"] is False
        assert account.ls_dir(".")["ok"] is False
        assert account.transfer_select("https://pan.baidu.com/s/x", ["1"])["ok"] is False
    print("bdpan exit status OK")


def test_large_share_pagination_and_empty_page_guard():
    account = account_without_threads()

    def list_page(share_url, pwd="", source_dir="", page=1, page_size=100):
        return {"ok": True, "list": [item(f"p{page}", str(page))], "has_more": page < 52, "raw": {}}

    account.list_share = list_page
    result = account.list_share_all("https://pan.baidu.com/s/large", "")
    assert result["ok"] and len(result["list"]) == 52

    def empty_page(share_url, pwd="", source_dir="", page=1, page_size=100):
        if page == 1:
            return {"ok": True, "list": [item("p1", "1")], "has_more": True, "raw": {}}
        return {"ok": True, "list": [], "has_more": True, "raw": {}}

    account.list_share = empty_page
    broken = account.list_share_all("https://pan.baidu.com/s/broken", "")
    assert broken["ok"] is False and broken["has_more"] is True

    account2 = account_without_threads()
    account2.list_share_all = lambda *args, **kwargs: {
        "ok": False, "list": [], "has_more": True, "raw": {}, "err": "分页异常"
    }
    task = {"taskname": "T", "shareurl": "https://pan.baidu.com/s/broken", "savepath": "/test"}
    assert account2.do_save_task(task) is None
    assert "shareurl_ban" not in task


def test_resave_requires_successful_clear():
    account = account_without_threads()
    account.list_share_all = lambda *args, **kwargs: {
        "ok": True, "list": [item("sub", "d1", True), item("older.mkv", "f2")], "has_more": False, "raw": {}
    }
    account.ls_dir = lambda rel: {
        "ok": True,
        "list": [item("sub", "d1", True)] if rel == "test" else [item("old.mkv", "f1")],
    }
    account.delete_paths = lambda paths: {"code": 1, "message": "delete failed"}
    transfers = []
    account.transfer_select = lambda *args, **kwargs: (transfers.append(args), {"ok": True})[1]
    tree = account.dir_check_and_save(
        {"taskname": "T", "savepath": "/test", "pattern": "", "replace": "",
         "update_subdir": "sub", "update_subdir_resave_mode": True, "startfid": "d1"},
        "https://pan.baidu.com/s/x", "", "", "",
    )
    assert tree.size(1) == 0
    assert transfers == []


def test_telegram_proxy_does_not_mutate_config():
    import notify
    notify.push_config.update({
        "TG_BOT_TOKEN": "token", "TG_USER_ID": "user",
        "TG_PROXY_HOST": "127.0.0.1", "TG_PROXY_PORT": "8080", "TG_PROXY_AUTH": "",
    })

    class Resp:
        def json(self):
            return {"ok": True}

    with patch.object(notify.requests, "post", return_value=Resp()) as post:
        notify.telegram_bot("t", "c")
        assert post.call_args.kwargs["proxies"]["http"] == "http://127.0.0.1:8080"
        assert notify.push_config["TG_PROXY_HOST"] == "127.0.0.1"
        notify.push_config["TG_PROXY_AUTH"] = "u:p"
        notify.telegram_bot("t", "c")
        assert post.call_args.kwargs["proxies"]["http"] == "http://u:p@127.0.0.1:8080"
        assert notify.push_config["TG_PROXY_HOST"] == "127.0.0.1"


if __name__ == "__main__":
    for fn in (
        test_magic_rename,
        test_transfer_only_records_successes,
        test_async_rename_wait_and_timeout,
        test_wait_for_items_parallel_dirs,
        test_wait_for_items_respects_deadline,
        test_wait_for_items_single_dir_respects_deadline,
        test_ban_retention_and_cache_invalidation,
        test_sequential_tasks_do_not_duplicate_transfer,
        test_duplicate_url_merge_and_bdpan_flags,
        test_large_share_pagination_and_empty_page_guard,
        test_resave_requires_successful_clear,
        test_telegram_proxy_does_not_mutate_config,
    ):
        fn()
        print(fn.__name__, "OK")
    print("ALL CORE TESTS PASSED")
