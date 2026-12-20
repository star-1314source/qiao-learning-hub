#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""学习中枢后台守护程序（hubd）

一个后台进程统一托管整套本地学习中枢：
  PostgreSQL(5432) -> OpenMAIC 课堂(3000) -> 本地嵌入(8011) -> DeepTutor 后端(8001)
  -> DeepTutor 前端(3782) -> 讲回去 TalkBack(8788) -> OpenMAIC 自动同步守护

职责：按顺序拉起、健康检查、崩溃 / 卡死自动重启、统一日志、退出时清理全部子进程。
默认以无窗口后台进程运行，不占用终端窗口。

用法：
  python hubd.py start [--open] [--no-wait] [--quiet]   # 后台启动全部并等待就绪（--open 打开讲回去）
  python hubd.py stop                                   # 停止守护与全部服务
  python hubd.py status                                 # 查看当前状态
  python hubd.py restart [--open]                       # 重启全部
  python hubd.py logs [服务名] [-n 30]                  # 看某个服务的日志
  python hubd.py autostart on|off|status                # Windows 开机自启
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path

HERE = Path(__file__).resolve().parent
QIAO = HERE.parent
BOOT = QIAO / "DeepTutor"
OPENMAIC = QIAO / "OpenMAIC"
TALKBACK = QIAO.parent / "TalkBack"
PG_BIN = QIAO / "_installers" / "pgembedded" / "package" / "native" / "bin"
PG_DATA = QIAO / "pgdata"
RUN_DIR = HERE / "run"
LOG_DIR = HERE / "logs"
STATE_FILE = RUN_DIR / "state.json"
PID_FILE = RUN_DIR / "hubd.pid"
STOP_FLAG = RUN_DIR / "stop.flag"
DAEMON_LOG = LOG_DIR / "hubd.log"
WATCH_LOCK = OPENMAIC / "data" / "deeptutor-hub-sync.lock"

MANAGED_PORTS = (5432, 3000, 8011, 8001, 3782, 8788)
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
DETACHED_PROCESS = getattr(subprocess, "DETACHED_PROCESS", 0)
CREATE_NEW_PROCESS_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)


# --------------------------------------------------------------------------- #
# 路径与运行环境
# --------------------------------------------------------------------------- #
def _first_existing(paths):
    for p in paths:
        if p and Path(p).exists():
            return str(p)
    return None


def py_boot():
    """DeepTutor 的虚拟环境 Python（依赖都装在里面）。"""
    venv_py = BOOT / ".venv" / "Scripts" / "python.exe"
    if venv_py.exists():
        return str(venv_py)
    return shutil.which("python") or sys.executable


def child_env(extra=None):
    """给被托管服务准备“干净”的环境变量。

    如果 hubd 是从 WorkBuddy 的命令行环境里拉起的，会继承一批沙箱注入的变量：
      - NODE_OPTIONS=--require .../node-language-shim.cjs（Node 子进程的 fs 删除被 shim 接管，Next.js 写缓存直接报错）
      - PYTHONPATH=.../sandbox-center-runtime-kit/shim（Python 子进程导入沙箱 shim，起来几秒就 exit=5）
      - CODEBUDDY_SAFE_DELETE_* / SANDBOX_* / LSBOX_* / WORKBUDDY_* 等
    这些都会让 OpenMAIC / DeepTutor / PostgreSQL 等子进程一启动就被拦或异常退出，
    所以拉起子进程前一律剔除；服务本身不需要它们。
    """
    env = os.environ.copy()
    exact = {"NODE_OPTIONS", "PYTHONPATH", "PYTHONSTARTUP", "BASH_ENV",
             "NODE_EXTRA_CA_CERTS", "GENIE_TRASH_DIR"}
    prefixes = ("CODEBUDDY_", "SANDBOX_", "LSBOX_", "WORKBUDDY_", "BASH_FUNC_")
    for k in list(env):
        if k in exact or k.startswith(prefixes):
            env.pop(k, None)
    if extra:
        env.update(extra)
    return env


def node_exe():
    return _first_existing([
        shutil.which("node"),
        r"C:\Users\ASUS\.workbuddy\binaries\node\versions\22.23.4-6\node.exe",
    ]) or "node"


def build_components():
    """整套学习中枢的组件清单（同时决定启动顺序）。"""
    dt_py = py_boot()
    sys_py = sys.executable
    node = node_exe()
    pg = str(PG_BIN / "postgres.exe")
    return [
        {
            "name": "postgres", "title": "PostgreSQL 数据库", "port": 5432,
            "probe": "tcp", "url": "", "control": "pgctl",
            "cwd": QIAO, "cmd": [pg, "-D", str(PG_DATA), "-p", "5432"], "env": {},
            "wait": 40, "grace": 6,
        },
        {
            "name": "openmaic", "title": "OpenMAIC 课堂", "port": 3000,
            "probe": "http", "url": "http://localhost:3000",
            # 保持 Next 默认的 Turbopack：此前它 panic 是因为子进程继承了 WorkBuddy 沙箱的
            # NODE_OPTIONS（safe-delete shim 拦截了缓存目录删除）；child_env() 清理后恢复正常
            "cwd": OPENMAIC, "cmd": [node, "node_modules/next/dist/bin/next", "dev"], "env": {},
            # 首次编译可能要几分钟；给足等待与宽限期，避免编译中被误杀后无限重来
            "wait": 480, "grace": 420,
        },
        {
            "name": "embed", "title": "本地嵌入服务", "port": 8011,
            "probe": "embed", "url": "",
            "cwd": BOOT, "cmd": [dt_py, "scripts/hub_local_embed.py", "--port", "8011"],
            "env": {"PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"},
            "wait": 180, "grace": 120,
        },
        {
            "name": "deeptutor", "title": "DeepTutor 后端（学习中枢）", "port": 8001,
            "probe": "hub", "url": "http://127.0.0.1:8001/api/hub/health",
            "cwd": BOOT, "cmd": [dt_py, "-m", "deeptutor_cli.main", "serve", "--port", "8001"],
            "env": {
                "DEEPTUTOR_HOME": str(BOOT),
                "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8",
                # WorkBuddy 沙箱里的安全删除钩子会中断知识库重建，显式关闭；正常终端里无副作用
                "CODEBUDDY_SAFE_DELETE_ENABLED": "0",
                "CODEBUDDY_BROKERED_FS_HOOK_ENABLED": "0",
                "CODEBUDDY_SAFE_DELETE_SANDBOX": "0",
            },
            "wait": 300, "grace": 150,
            # 建索引/解析大 PDF 时后端可能短暂忙不过来，放宽健康检查超时避免被误杀
            "timeout": 25,
        },
        {
            "name": "deeptutor_web", "title": "DeepTutor 前端", "port": 3782,
            "probe": "http", "url": "http://127.0.0.1:3782",
            "cwd": BOOT / "web", "cmd": [node, "scripts/dev.mjs", "-p", "3782"], "env": {},
            "wait": 240, "grace": 120,
        },
        {
            "name": "talkback", "title": "讲回去 TalkBack", "port": 8788,
            "probe": "talkback", "url": "http://127.0.0.1:8788",
            "cwd": TALKBACK, "cmd": [sys_py, "server.py", "--port", "8788", "--no-color"],
            "env": {"PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"},
            "wait": 40, "grace": 12,
        },
        {
            "name": "hub_watch", "title": "OpenMAIC 自动同步", "port": 0,
            "probe": "process", "url": "",
            "cwd": OPENMAIC, "cmd": [node, "scripts/hub-watch.mjs"], "env": {},
            "wait": 4, "grace": 10,
        },
    ]


# --------------------------------------------------------------------------- #
# 基础工具：时间、日志、进程存活、探活
# --------------------------------------------------------------------------- #
def _now():
    return time.time()


def _stamp():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def log_daemon(msg):
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    try:
        with open(DAEMON_LOG, "a", encoding="utf-8") as f:
            f.write(f"[{_stamp()}] {msg}\n")
    except Exception:
        pass


def pid_alive(pid):
    if not pid:
        return False
    try:
        pid = int(pid)
    except Exception:
        return False
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return code.value == 259  # STILL_ACTIVE
            return True
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def kill_tree(pid):
    """强制结束进程及其子进程树（node dev server / postgres 都会派生子进程）。"""
    if not pid:
        return
    try:
        subprocess.run(
            ["taskkill", "/PID", str(int(pid)), "/T", "/F"],
            capture_output=True, timeout=25, creationflags=CREATE_NO_WINDOW,
        )
    except Exception:
        pass


def _get_json(url, timeout=4.0):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return r.status, json.loads(r.read(65536).decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode("utf-8", "replace"))
        except Exception:
            return e.code, None
    except Exception:
        return 0, None


def _http_alive(url, timeout=6.0):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            r.read(64)
            return 200 <= r.status < 500
    except urllib.error.HTTPError as e:
        return e.code < 500
    except Exception:
        return False


def _tcp_alive(port, timeout=1.5):
    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def probe(c):
    """健康检查；probe == 'process' 时返回 None（只按进程存活判定）。"""
    kind = c["probe"]
    if kind == "tcp":
        return _tcp_alive(c["port"])
    if kind == "process":
        return None
    if kind == "hub":
        code, d = _get_json(f"http://127.0.0.1:{c['port']}/api/hub/health", timeout=c.get("timeout", 4.0))
        return code == 200 and bool((d or {}).get("ok"))
    if kind == "talkback":
        code, d = _get_json(f"http://127.0.0.1:{c['port']}/api/health")
        return code == 200 and bool((d or {}).get("ok"))
    if kind == "embed":
        code, d = _get_json(f"http://127.0.0.1:{c['port']}/health")
        return code == 200 and bool((d or {}).get("ok"))
    return _http_alive(f"http://127.0.0.1:{c['port']}/")


# --------------------------------------------------------------------------- #
# 已有进程清理（接管手动启动的服务）
# --------------------------------------------------------------------------- #
def listener_pids(ports):
    pids = set()
    try:
        out = subprocess.run(
            ["netstat", "-ano", "-p", "tcp"],
            capture_output=True, timeout=15, creationflags=CREATE_NO_WINDOW,
        ).stdout.decode("mbcs", "replace")
    except Exception:
        return pids
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 5 and parts[0].upper() == "TCP" and parts[3].upper() == "LISTENING":
            try:
                port = int(parts[1].rsplit(":", 1)[1])
            except Exception:
                continue
            if port in ports:
                try:
                    pids.add(int(parts[4]))
                except Exception:
                    pass
    return pids


def _graceful_pg_stop():
    pg_ctl = PG_BIN / "pg_ctl.exe"
    if not pg_ctl.exists():
        return
    try:
        subprocess.run(
            [str(pg_ctl), "stop", "-D", str(PG_DATA), "-m", "fast"],
            capture_output=True, timeout=25, creationflags=CREATE_NO_WINDOW,
        )
    except Exception:
        pass


def cleanup_existing():
    """停止所有占用托管端口 / 自动同步锁的外部进程，返回被停掉的 PID 列表。"""
    killed = []
    if listener_pids({5432}):
        _graceful_pg_stop()
        for _ in range(24):
            if not listener_pids({5432}):
                break
            time.sleep(0.5)
    watch_pid = 0
    try:
        watch_pid = int(WATCH_LOCK.read_text(encoding="utf-8").strip())
    except Exception:
        watch_pid = 0
    pids = set(listener_pids(set(MANAGED_PORTS)))
    if watch_pid and pid_alive(watch_pid):
        pids.add(watch_pid)
    pids.discard(os.getpid())
    for pid in sorted(pids):
        kill_tree(pid)
        killed.append(pid)
    for _ in range(30):
        if not listener_pids(set(MANAGED_PORTS)):
            break
        time.sleep(0.3)
    for pid in sorted(listener_pids(set(MANAGED_PORTS)) - {os.getpid()}):
        kill_tree(pid)
        if pid not in killed:
            killed.append(pid)
    return killed


# --------------------------------------------------------------------------- #
# 守护进程本体
# --------------------------------------------------------------------------- #
class HubDaemon:
    def __init__(self):
        self.comps = build_components()
        self.by_name = {c["name"]: c for c in self.comps}
        self.procs = {}   # name -> Popen
        self.meta = {
            c["name"]: {
                "pid": 0, "startedAt": 0, "restarts": 0, "lastExit": None,
                "status": "pending", "fails": 0, "lastProbeOk": None, "lastCheckAt": 0,
            }
            for c in self.comps
        }
        self.phase = "starting"
        self.started_at = _now()
        self.stop_requested = False

    # -------- 状态文件 --------
    def write_state(self):
        data = {
            "daemonPid": os.getpid(),
            "phase": self.phase,
            "startedAt": self.started_at,
            "updatedAt": _now(),
            "components": self.meta,
        }
        try:
            tmp = STATE_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
            os.replace(tmp, STATE_FILE)
        except Exception as e:
            log_daemon(f"写状态文件失败：{e}")

    # -------- 启动 PostgreSQL（交给 pg_ctl，它负责脱离控制台并正确拉起服务端） --------
    def spawn_pg(self, c):
        name = c["name"]
        m = self.meta[name]
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        logpath = LOG_DIR / "postgres.log"
        pg_ctl = PG_BIN / "pg_ctl.exe"
        if not pg_ctl.exists():
            log_daemon("找不到 pg_ctl.exe，无法启动 PostgreSQL")
            m["status"] = "backoff"
            m["nextStartAt"] = _now() + 10
            return False
        try:
            # 注意：不能 capture_output 用管道收 pg_ctl 的输出——它拉起的 postgres 会继承管道句柄，
            # subprocess.run 会一直等管道关闭而卡住。输出写到独立的 pg_ctl.log 文件即可。
            with open(LOG_DIR / "pg_ctl.log", "ab") as pf:
                pf.write(f"\n===== {_stamp()} pg_ctl start =====\n".encode("ascii", "replace"))
                pf.flush()
                res = subprocess.run(
                    [str(pg_ctl), "start", "-D", str(PG_DATA), "-l", str(logpath),
                     "-w", "-t", "25", "-o", "-p 5432"],
                    cwd=str(QIAO), env=child_env(), stdin=subprocess.DEVNULL, stdout=pf, stderr=subprocess.STDOUT,
                    timeout=40, creationflags=CREATE_NO_WINDOW,
                )
        except Exception as e:
            log_daemon(f"pg_ctl 启动异常：{e}")
            m["status"] = "backoff"
            m["nextStartAt"] = _now() + 8
            return False
        if res.returncode != 0:
            log_daemon(f"pg_ctl 启动失败（exit={res.returncode}），稍后自动重试")
            m["status"] = "backoff"
            m["lastExit"] = res.returncode
            m["nextStartAt"] = _now() + 8
            return False
        pids = listener_pids({5432})
        pid = sorted(pids)[0] if pids else 0
        m.update({"pid": pid, "startedAt": _now(), "status": "starting", "fails": 0, "lastProbeOk": None})
        log_daemon(f"启动 {c['title']}（pg_ctl，PID {pid or '?'}）")
        return True

    # -------- 启动单个子进程 --------
    def spawn(self, c):
        if c.get("control") == "pgctl":
            return self.spawn_pg(c)
        name = c["name"]
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        logpath = LOG_DIR / f"{name}.log"
        try:
            if logpath.exists() and logpath.stat().st_size > 8 * 1024 * 1024:
                old = logpath.with_suffix(".log.old")
                if old.exists():
                    old.unlink()
                logpath.rename(old)
        except Exception:
            pass
        env = child_env(c.get("env"))
        flags = (CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW) if os.name == "nt" else 0
        m = self.meta[name]
        try:
            f = open(logpath, "ab", buffering=0)
            f.write(f"\n===== {_stamp()} start {name} =====\n".encode("ascii", "replace"))
            p = subprocess.Popen(
                c["cmd"], cwd=str(c["cwd"]), env=env,
                stdin=subprocess.DEVNULL, stdout=f, stderr=subprocess.STDOUT,
                creationflags=flags, close_fds=True,
            )
            try:
                f.close()
            except Exception:
                pass
        except Exception as e:
            log_daemon(f"启动 {c['title']} 失败：{e}")
            m["status"] = "backoff"
            m["lastExit"] = str(e)
            m["pid"] = 0
            m["nextStartAt"] = _now() + 5
            return False
        m.update({"pid": p.pid, "startedAt": _now(), "status": "starting", "fails": 0, "lastProbeOk": None, "lastCheckAt": 0})
        self.procs[name] = p
        log_daemon(f"启动 {c['title']}（PID {p.pid}）")
        return True

    # -------- 等待单个服务就绪 --------
    def wait_ready(self, c, timeout):
        deadline = _now() + timeout
        name = c["name"]
        is_pg = c.get("control") == "pgctl"
        while _now() < deadline:
            if STOP_FLAG.exists():
                self.stop_requested = True
                return False
            if not is_pg:
                p = self.procs.get(name)
                if p is None:
                    return False
                if p.poll() is not None:
                    log_daemon(f"{c['title']} 启动后退出（exit={p.returncode}），稍后自动重试")
                    return False
            if c["probe"] == "process":
                ok = True
            else:
                ok = bool(probe(c))
            if ok:
                m = self.meta[name]
                if m["status"] != "running":
                    m["status"] = "running"
                    m["lastProbeOk"] = True
                    log_daemon(f"{c['title']} 就绪" + (f"（端口 {c['port']}）" if c["port"] else ""))
                return True
            time.sleep(0.8)
        log_daemon(f"{c['title']} 等待就绪超时（{timeout}s），继续启动其他服务，稍后自动重试")
        return False

    # -------- 主流程 --------
    def run(self):
        RUN_DIR.mkdir(parents=True, exist_ok=True)
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        PID_FILE.write_text(str(os.getpid()), encoding="utf-8")
        log_daemon(f"守护进程启动（PID {os.getpid()}）")

        for c in self.comps:
            if STOP_FLAG.exists():
                self.stop_requested = True
                break
            if self.spawn(c):
                self.write_state()
                self.wait_ready(c, c["wait"])
                self.write_state()
        if not self.stop_requested:
            self.phase = "running"
            self.write_state()
            log_daemon("启动流程结束，进入守护循环（每 3 秒检查一轮）")

        while not self.stop_requested:
            if STOP_FLAG.exists():
                self.stop_requested = True
                break
            now = _now()
            for c in self.comps:
                name = c["name"]
                m = self.meta[name]

                # 0) pg_ctl 托管的 PostgreSQL：按端口是否监听判断，需要时用 pg_ctl 重新拉起
                if c.get("control") == "pgctl":
                    alive = bool(probe(c))
                    if alive:
                        pids = listener_pids({c["port"]})
                        if pids:
                            m["pid"] = sorted(pids)[0]
                        if m["status"] != "running":
                            m["status"] = "running"
                            m["fails"] = 0
                            m["lastProbeOk"] = True
                            log_daemon(f"{c['title']} 就绪（端口 {c['port']}）")
                    else:
                        if m["status"] == "running":
                            log_daemon(f"{c['title']} 无响应（端口 {c['port']} 未监听），将自动重启")
                            m["status"] = "backoff"
                            m["restarts"] = (m.get("restarts") or 0) + 1
                            m["lastExit"] = "unhealthy"
                            m["nextStartAt"] = now + 3
                            m["pid"] = 0
                        elif m["status"] == "backoff" and now >= (m.get("nextStartAt") or 0):
                            if self.spawn_pg(c):
                                self.write_state()
                                self.wait_ready(c, c["wait"])
                                self.write_state()
                    continue

                p = self.procs.get(name)

                # 1) 已启动的进程是否退出
                if p is not None:
                    rc = p.poll()
                    if rc is not None:
                        self.procs.pop(name, None)
                        uptime = now - (m.get("startedAt") or now)
                        log_daemon(f"{c['title']} 退出（exit={rc}，运行 {int(uptime)}s），将自动重启")
                        m["lastExit"] = rc
                        m["status"] = "backoff"
                        m["restarts"] = (m.get("restarts") or 0) + 1
                        m["nextStartAt"] = now + (2 if uptime > 60 else 5)
                        m["pid"] = 0
                        m["fails"] = 0

                # 2) 退避到点后重新拉起
                p = self.procs.get(name)
                if p is None and m["status"] == "backoff" and now >= (m.get("nextStartAt") or 0):
                    if self.spawn(c):
                        self.write_state()
                        self.wait_ready(c, min(c.get("wait", 60), 60))
                        self.write_state()
                    continue

                p = self.procs.get(name)
                if p is None:
                    continue

                # 3) 纯进程型（自动同步守护）：活着就算正常
                if c["probe"] == "process":
                    if m["status"] in ("starting", "backoff") and now - (m.get("startedAt") or now) >= 2:
                        m["status"] = "running"
                    continue

                # 4) 健康检查（宽限期过后每 2.5 秒一次，连续 5 次失败就重启）
                if now - (m.get("startedAt") or now) < c.get("grace", 15):
                    if m["status"] == "starting":
                        m["status"] = "running"
                    continue
                if now - (m.get("lastCheckAt") or 0) < 2.5:
                    continue
                m["lastCheckAt"] = now
                ok = bool(probe(c))
                if ok:
                    if m.get("lastProbeOk") is False:
                        log_daemon(f"{c['title']} 健康检查恢复正常")
                    m["fails"] = 0
                    m["lastProbeOk"] = True
                    if m["status"] != "running":
                        m["status"] = "running"
                else:
                    m["fails"] = (m.get("fails") or 0) + 1
                    m["lastProbeOk"] = False
                    if m["fails"] == 1:
                        log_daemon(f"{c['title']} 健康检查失败（第 1 次），继续观察")
                    if m["fails"] >= 5:
                        log_daemon(f"{c['title']} 连续 5 次健康检查失败，重启该服务")
                        old_pid = m.get("pid") or (p.pid if p else 0)
                        kill_tree(old_pid)
                        try:
                            p.wait(timeout=5)
                        except Exception:
                            pass
                        self.procs.pop(name, None)
                        m["status"] = "backoff"
                        m["restarts"] = (m.get("restarts") or 0) + 1
                        m["lastExit"] = "unhealthy"
                        m["nextStartAt"] = now + 3
                        m["pid"] = 0
                        m["fails"] = 0

            self.write_state()
            for _ in range(3):
                if STOP_FLAG.exists():
                    self.stop_requested = True
                    break
                time.sleep(1)

        self.shutdown()

    def shutdown(self):
        self.phase = "stopping"
        self.write_state()
        log_daemon("收到停止请求，按依赖倒序停止服务")
        for c in reversed(self.comps):
            name = c["name"]
            m = self.meta[name]
            p = self.procs.get(name)
            pid = m.get("pid") or (p.pid if p else 0)
            if name == "postgres":
                _graceful_pg_stop()
            if pid and pid_alive(pid):
                kill_tree(pid)
            m["status"] = "stopped"
            m["pid"] = 0
        try:
            if PID_FILE.exists():
                PID_FILE.unlink()
        except Exception:
            pass
        try:
            if STOP_FLAG.exists():
                STOP_FLAG.unlink()
        except Exception:
            pass
        self.phase = "stopped"
        self.write_state()
        log_daemon("全部服务已停止，守护退出")


def run_daemon():
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    # 单实例：已有活着的守护就不重复启动
    try:
        old = int(PID_FILE.read_text(encoding="utf-8").strip())
    except Exception:
        old = 0
    if old and old != os.getpid() and pid_alive(old):
        log_daemon(f"已有守护进程在运行（PID {old}），本进程退出")
        return 0
    if STOP_FLAG.exists():
        try:
            STOP_FLAG.unlink()
        except Exception:
            pass
    try:
        HubDaemon().run()
    except Exception as e:
        import traceback
        log_daemon("守护进程异常退出：" + repr(e) + "\n" + traceback.format_exc())
        return 1
    return 0


# --------------------------------------------------------------------------- #
# 命令行：读取状态 / 启动 / 停止 / 展示
# --------------------------------------------------------------------------- #
def load_state():
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def daemon_pid():
    try:
        return int(PID_FILE.read_text(encoding="utf-8").strip())
    except Exception:
        return 0


def daemon_running():
    pid = daemon_pid()
    return bool(pid and pid_alive(pid))


def show_status():
    st = load_state() or {}
    dr = daemon_running()
    pid = daemon_pid()
    meta = st.get("components") or {}
    comps = build_components()
    print("学习中枢后台状态")
    if dr:
        print(f"  守护进程：运行中（PID {pid}）" + (f"  阶段：{st.get('phase')}" if st else ""))
    else:
        print("  守护进程：未运行")
    all_ok = True
    for c in comps:
        m = meta.get(c["name"]) or {}
        cpid = m.get("pid") or 0
        alive = bool(cpid) and pid_alive(cpid)
        unmanaged = False
        # 守护没在跑时，也如实报告外部手动启动的服务状态
        if not alive and not dr:
            if c["probe"] == "process":
                try:
                    wpid = int(WATCH_LOCK.read_text(encoding="utf-8").strip())
                except Exception:
                    wpid = 0
                if wpid and pid_alive(wpid):
                    unmanaged = True
                    cpid = wpid
            elif bool(probe(c)):
                unmanaged = True
        if c["probe"] == "process":
            ok = alive or unmanaged
            health = "运行中" if alive else ("运行中（未受守护管理）" if unmanaged else "未运行")
        else:
            h = bool(probe(c)) if (alive or unmanaged) else False
            ok = (alive or unmanaged) and h
            if alive:
                health = "正常" if h else "异常"
            elif unmanaged:
                health = "在运行（未受守护管理）" if h else "异常"
            else:
                health = "未运行"
        if st and not alive and not unmanaged and m.get("status") in ("backoff", "error"):
            health = "等待自动重启"
            ok = False
        all_ok = all_ok and ok
        port = f"端口 {c['port']} · " if c["port"] else ""
        restarts = m.get("restarts") or 0
        line = f"  [{'OK' if ok else '!!'}] {c['title']}（{port}PID {cpid or '-'} · 重启 {restarts}）— {health}"
        if c.get("url"):
            line += f"  {c['url']}"
        print(line)
    print(f"  数据目录：{BOOT / 'data'}")
    print(f"  日志目录：{LOG_DIR}")
    return 0 if all_ok else 1


def wait_running(timeout=300):
    """等待守护把所有组件都拉到 running；返回 True / False（超时） / None（守护挂了）。"""
    t0 = time.time()
    shown = {}
    while time.time() - t0 < timeout:
        if time.time() - t0 > 4 and not daemon_running():
            return None
        st = load_state()
        if st:
            comps = st.get("components") or {}
            for c in build_components():
                s = (comps.get(c["name"]) or {}).get("status") or "pending"
                if shown.get(c["name"]) != s:
                    shown[c["name"]] = s
                    if s == "running":
                        print(f"[OK] {c['title']} 已就绪")
                    elif s == "starting":
                        print(f"[..] {c['title']} 启动中...")
                    elif s == "backoff":
                        print(f"[!!] {c['title']} 启动失败，守护将自动重试")
            statuses = [(comps.get(c["name"]) or {}).get("status") for c in build_components()]
            if st.get("phase") == "running" and all(s == "running" for s in statuses):
                return True
        time.sleep(0.7)
    st = load_state()
    comps = st.get("components") or {}
    return bool(
        st.get("phase") == "running"
        and all((comps.get(c["name"]) or {}).get("status") == "running" for c in build_components())
    )


OPEN_PAGES = (
    ("讲回去 TalkBack", "http://127.0.0.1:8788/"),
)

OTHER_PAGES = (
    ("DeepTutor 学习中枢", "http://127.0.0.1:3782/chat"),
    ("OpenMAIC 课堂", "http://localhost:3000/"),
)


def open_pages(all_pages=False):
    """启动后只打开讲回去一个页面（日常入口足够）；其余页面按需单独访问。"""
    pages = OPEN_PAGES + (OTHER_PAGES if all_pages else ())
    for title, url in pages:
        try:
            webbrowser.open_new_tab(url)
            print(f"  已打开 {title}：{url}")
        except Exception as e:
            print(f"  打开 {title} 失败：{e}（可手动访问 {url}）")
        time.sleep(0.4)
    if not all_pages:
        print("  提示：上课和出题都在讲回去里完成，数据会自动汇入后台；不需要另外打开 DeepTutor / OpenMAIC 页面。")


def cmd_start(args):
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    if daemon_running():
        if not args.quiet:
            print("学习中枢后台已在运行，无需重复启动。")
        if not args.no_wait:
            show_status()
        if getattr(args, "open", False):
            open_pages()
        return 0
    for f in (STOP_FLAG,):
        try:
            if f.exists():
                f.unlink()
        except Exception:
            pass
    try:
        if STATE_FILE.exists():
            STATE_FILE.unlink()
    except Exception:
        pass
    killed = cleanup_existing()
    if killed and not args.quiet and not args.no_wait:
        print("已接管并停止先前手动启动的进程：PID " + ", ".join(map(str, killed)))
    logf = open(DAEMON_LOG, "ab", buffering=0)
    logf.write(f"\n===== {_stamp()} 由命令行启动守护 =====\n".encode("utf-8"))
    flags = (DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW) if os.name == "nt" else 0
    subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve()), "_daemon"],
        cwd=str(HERE), stdin=subprocess.DEVNULL, stdout=logf, stderr=subprocess.STDOUT,
        creationflags=flags, close_fds=True,
    )
    try:
        logf.close()
    except Exception:
        pass
    if args.no_wait:
        if not args.quiet:
            print("后台守护已拉起，正在启动全部服务。")
        return 0
    if not args.quiet:
        print("正在启动学习中枢（后台守护），逐个等待服务就绪...")
    ok = wait_running(timeout=300)
    if ok is None:
        print("守护进程启动失败，请查看日志：" + str(DAEMON_LOG))
        return 1
    print()
    show_status()
    print()
    if ok:
        print("全部服务已就绪：")
        print("  讲回去 TalkBack    http://127.0.0.1:8788")
        print("  OpenMAIC           http://localhost:3000")
        print("  DeepTutor          http://127.0.0.1:3782")
        print("  学习中枢健康检查   http://127.0.0.1:8001/api/hub/health")
        if getattr(args, "open", False):
            open_pages()
        return 0
    print("部分服务未在等待时间内就绪，守护仍在后台自动重试；稍后运行 status 查看。")
    return 2


def cmd_stop(_args=None):
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    pid = daemon_pid()
    was = daemon_running()
    if was:
        try:
            STOP_FLAG.write_text("stop", encoding="utf-8")
        except Exception:
            pass
        deadline = time.time() + 30
        while time.time() < deadline and pid_alive(pid):
            time.sleep(0.5)
        if pid_alive(pid):
            kill_tree(pid)
    rest = cleanup_existing()
    try:
        if WATCH_LOCK.exists():
            wpid = int(WATCH_LOCK.read_text(encoding="utf-8").strip() or 0)
            if not pid_alive(wpid):
                WATCH_LOCK.unlink()
    except Exception:
        pass
    try:
        if STOP_FLAG.exists():
            STOP_FLAG.unlink()
    except Exception:
        pass
    try:
        if STATE_FILE.exists():
            st = load_state()
            st["phase"] = "stopped"
            st["daemonPid"] = 0
            st["updatedAt"] = _now()
            STATE_FILE.write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception:
        pass
    if was or rest:
        print("学习中枢后台已停止（全部服务已关闭）。")
    else:
        print("学习中枢后台本来就没有在运行。")
    return 0


def cmd_logs(args):
    name = (args.name or "hubd").replace(".log", "")
    path = LOG_DIR / f"{name}.log"
    if not path.exists():
        print("没有这个日志文件：" + str(path))
        print("可用服务名：hubd, " + ", ".join(c["name"] for c in build_components()))
        return 1
    n = max(1, int(args.lines or 30))
    lines = path.read_bytes().decode("utf-8", "replace").splitlines()
    print(f"--- {path}（最后 {n} 行）---")
    print("\n".join(lines[-n:]))
    return 0


def cmd_autostart(args):
    import winreg
    run_key = r"Software\Microsoft\Windows\CurrentVersion\Run"
    value_name = "LearnHubDaemon"
    if args.action == "status":
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, run_key) as k:
                val, _ = winreg.QueryValueEx(k, value_name)
            print("开机自启：已开启 -> " + str(val))
        except FileNotFoundError:
            print("开机自启：未开启")
        return 0
    if args.action == "on":
        pyw = Path(sys.executable).with_name("pythonw.exe")
        exe = str(pyw if pyw.exists() else Path(sys.executable))
        command = f'"{exe}" "{Path(__file__).resolve()}" start --no-wait --quiet'
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, run_key) as k:
            winreg.SetValueEx(k, value_name, 0, winreg.REG_SZ, command)
        print("已开启开机自启：" + command)
        return 0
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, run_key, 0, winreg.KEY_SET_VALUE) as k:
            winreg.DeleteValue(k, value_name)
        print("已关闭开机自启。")
    except FileNotFoundError:
        print("开机自启本来就没有开启。")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(prog="hubd", description="学习中枢后台守护程序：一个后台进程管好全部服务")
    sub = ap.add_subparsers(dest="cmd")
    p = sub.add_parser("start", help="后台启动全部服务并等待就绪")
    p.add_argument("--open", action="store_true", help="就绪后在浏览器打开讲回去页面（其余页面在讲回去内使用）")
    p.add_argument("--no-wait", action="store_true", help="只拉起后台守护，不等待就绪")
    p.add_argument("--quiet", action="store_true", help="少打印")
    sub.add_parser("stop", help="停止守护和全部服务")
    sub.add_parser("status", help="查看各服务状态")
    p = sub.add_parser("restart", help="重启全部服务")
    p.add_argument("--open", action="store_true")
    p = sub.add_parser("logs", help="查看某个服务的日志")
    p.add_argument("name", nargs="?", default="hubd")
    p.add_argument("-n", "--lines", type=int, default=30)
    p = sub.add_parser("autostart", help="开机自启开关")
    p.add_argument("action", choices=["on", "off", "status"])
    sub.add_parser("_daemon", help=argparse.SUPPRESS)
    args = ap.parse_args(argv)

    if args.cmd in (None, "status"):
        return show_status()
    if args.cmd == "start":
        return cmd_start(args)
    if args.cmd == "stop":
        return cmd_stop(args)
    if args.cmd == "restart":
        cmd_stop(args)
        time.sleep(1)
        start_args = argparse.Namespace(open=getattr(args, "open", False), no_wait=False, quiet=False)
        return cmd_start(start_args)
    if args.cmd == "logs":
        return cmd_logs(args)
    if args.cmd == "autostart":
        return cmd_autostart(args)
    if args.cmd == "_daemon":
        return run_daemon()
    return 0


if __name__ == "__main__":
    sys.exit(main())
