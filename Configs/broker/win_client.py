#!/usr/bin/env python3
"""
Broker Remote Client (v3.1)
运行在 Windows 上，常驻连接 openapi.femboy.us.ci:2095，接收并执行服务端下发的 shell 命令与文件读写任务。

架构：
  openapi.femboy.us.ci:2095 (服务端 Broker) ←长轮询→ 本客户端 → cmd / powershell

相对 v2 的改动：
  1. 移除 Roblox Studio MCP 全部支持（进程管理、工具上报、mcp 任务、重启/刷新线程）
  2. 远程地址硬编码为 openapi.femboy.us.ci:2095，不再从命令行/环境变量读取
  3. 强制解析：绕过系统 DNS，把 openapi.femboy.us.ci 固定解析到 Cloudflare 边缘 IP
  4. 协议自动判断：按配置区填写的端口号判断 http / https（依据 Cloudflare 公开的 HTTP/HTTPS 标准端口表），
     以后换端口只改 BROKER_PORT 即可
  5. 仅保留 shell（cmd / powershell）、file_save、file_read 三类任务

用法:
  python win_client.py <TOKEN>
  python win_client.py --token <TOKEN> [--workers 4]
  set BROKER_TOKEN=your_token
  python win_client.py

环境变量（均可选）：
  BROKER_TOKEN                 令牌（命令行参数优先）
  BROKER_MAX_WORKERS           并发任务线程数，默认 6
  BROKER_LOG_FILE              日志路径，默认脚本同目录 win_client.log
  BROKER_SAVE_ROOT             file_save / file_read 允许访问的根目录，不设则不限制
"""
import sys
import os
import time
import json
import queue
import socket
import platform
import argparse
import subprocess
import threading

try:
    import requests
except ImportError:
    print("安装 requests...")
    subprocess.run([sys.executable, "-m", "pip", "install", "requests", "-q"])
    import requests


# ============ 日志 ============
LOG_PATH = (os.environ.get("BROKER_LOG_FILE")
            or os.path.join(os.path.dirname(os.path.abspath(__file__)), "win_client.log"))
LOG_MAX_BYTES = 5 * 1024 * 1024
_log_lock = threading.Lock()


def log(msg):
    """同时打印到控制台和日志文件。控制台编码不支持时降级，不让 print 抛异常。"""
    line = "%s %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
    try:
        print(line, flush=True)
    except UnicodeEncodeError:
        enc = sys.stdout.encoding or "utf-8"
        try:
            print(line.encode(enc, "replace").decode(enc, "replace"), flush=True)
        except Exception:
            pass
    except Exception:
        pass
    try:
        with _log_lock:
            if os.path.exists(LOG_PATH) and os.path.getsize(LOG_PATH) > LOG_MAX_BYTES:
                try:
                    os.replace(LOG_PATH, LOG_PATH + ".1")
                except Exception:
                    pass
            with open(LOG_PATH, "a", encoding="utf-8", errors="replace") as f:
                f.write(line + "\n")
    except Exception:
        pass


def task_logger(task):
    if task.get("from_admin") or task.get("silent"):
        return lambda *_a, **_k: None
    return log


# ============ 远程地址（硬编码） ============
BROKER_HOST = "openapi.femboy.us.ci"
BROKER_PORT = 2095              # 指定端口；以后换端口只改这里，协议按端口自动判断

# 强制解析：不查系统 DNS，直接连这些 Cloudflare 边缘 IP（按顺序尝试，第一个不通会自动换下一个）。
# 换域名/换边缘 IP 时只改这里即可。
FORCE_RESOLVE_IPS = ("104.21.24.199", "172.67.220.77")

# Cloudflare 代理公开的 HTTP / HTTPS 端口表：
#   HTTP : 80, 8080, 8880, 2052, 2082, 2086, 2095
#   HTTPS: 443, 2053, 2083, 2087, 2096, 8443
CF_HTTPS_PORTS = (443, 2053, 2083, 2087, 2096, 8443)
CF_HTTP_PORTS = (80, 8080, 8880, 2052, 2082, 2086, 2095)

BROKER_SCHEME = "https" if BROKER_PORT in CF_HTTPS_PORTS else "http"
BROKER_URL = f"{BROKER_SCHEME}://{BROKER_HOST}:{BROKER_PORT}"


def install_forced_resolution(host, ips):
    """把 host 的解析强制指向固定 IP，绕过本机 DNS（防止污染/劫持）。
    仅替换 socket.getaddrinfo，URL 中的 host 不变，所以 TLS SNI 与 Host 头仍是原域名。"""
    orig_getaddrinfo = socket.getaddrinfo

    def forced(hostname, port, family=0, type=0, proto=0, flags=0):
        if hostname == host:
            results = []
            for ip in ips:
                fam = socket.AF_INET6 if ":" in ip else socket.AF_INET
                if family in (0, socket.AF_UNSPEC, fam):
                    results.append((fam, type or socket.SOCK_STREAM,
                                    proto or socket.IPPROTO_TCP, "", (ip, port)))
            if results:
                return results
        return orig_getaddrinfo(hostname, port, family, type, proto, flags)

    socket.getaddrinfo = forced


install_forced_resolution(BROKER_HOST, FORCE_RESOLVE_IPS)


# ============ 令牌 ============
def parse_args():
    parser = argparse.ArgumentParser(description="Broker 远程客户端")
    parser.add_argument("--token", default=None, help="认证令牌")
    parser.add_argument("--workers", type=int, default=None, help="并发任务线程数，默认 6")
    args, rest = parser.parse_known_args()

    token = (args.token or "").strip()
    if not token:
        for item in rest:
            if item.startswith("-") or "://" in item:
                # 忽略未知选项，以及旧版写法里的 <BROKER_URL>（地址已硬编码）
                continue
            token = item.strip()
            break
    if not token:
        token = os.environ.get("BROKER_TOKEN", "").strip()
    return args, token


ARGS, TOKEN = parse_args()

HEADERS = {
    "Authorization": f"Bearer {TOKEN}",
    "X-Broker-Token": TOKEN,          # 应用网关会覆盖 Authorization，故用自定义头兜底
    "Content-Type": "application/json",
}


def api(path):
    """拼 API 地址。"""
    return BROKER_URL + path


# ============ 配置 ============
LONG_POLL_TIMEOUT = 60          # 单次 /api/task 请求超时（服务端最长挂 25s）
MAX_READ_CHUNK = int(os.environ.get("BROKER_READ_CHUNK", str(20 * 1024 * 1024)))  # file_read 单次最大读取
MAX_RESULT_BYTES = 60 * 1024 * 1024  # 回传结果体上限：超限直接回错误，避免落盘后无限重试

try:
    MAX_WORKERS = max(1, int(os.environ.get("BROKER_MAX_WORKERS", "6")))
except ValueError:
    MAX_WORKERS = 6

TASK_QUEUE_MAX = 200
SAVE_ROOT = os.environ.get("BROKER_SAVE_ROOT", "").strip()


# ============ Broker Connection ============
class BrokerConnection:
    """与 Broker 的长轮询连接。
    长轮询 /api/task 本身就是心跳，无需独立心跳线程。"""

    def __init__(self):
        self._running = True
        self.session = requests.Session()
        # 多个工作线程共用同一个 Session，把连接池放大，避免排队等连接
        try:
            from requests.adapters import HTTPAdapter
            adapter = HTTPAdapter(pool_connections=8, pool_maxsize=MAX_WORKERS + 6)
            self.session.mount("http://", adapter)
            self.session.mount("https://", adapter)
        except Exception:
            pass

        self._task_q = queue.Queue(maxsize=TASK_QUEUE_MAX)

    # ---------- 上报 / 回传 ----------
    def submit_result(self, task_id, result, silent=False):
        lg = (lambda *_a, **_k: None) if silent else log
        payload = {"task_id": task_id, **result}
        # 超大结果直接转错误回执：否则 base64 体超过网关上限会被反复重试。
        try:
            body_len = len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
        except Exception:
            body_len = 0
        if body_len > MAX_RESULT_BYTES:
            lg(f"[Broker] 结果过大 ({body_len / 1024 / 1024:.1f}MB)，转为错误回执")
            payload = {
                "task_id": task_id, "type": result.get("type", "shell"),
                "stdout": "", "stderr": (
                    f"result too large ({body_len / 1024 / 1024:.1f}MB > "
                    f"{MAX_RESULT_BYTES / 1024 / 1024:.0f}MB); "
                    "use file_read with offset/length instead"
                ),
                "return_code": -1, "elapsed": result.get("elapsed", 0),
            }
        reason = "unknown"
        for attempt, delay in enumerate((0, 1, 3), 1):
            if delay:
                time.sleep(delay)
            try:
                resp = self.session.post(api("/api/result"), json=payload,
                                         headers=HEADERS, timeout=15)
                if resp.status_code == 200:
                    return True
                reason = f"HTTP {resp.status_code}"
                lg(f"[Broker] 回传 HTTP {resp.status_code}（第 {attempt}/3 次）")
            except Exception as e:
                reason = str(e) or e.__class__.__name__
                lg(f"[Broker] 回传失败: {e}（第 {attempt}/3 次）")
        # 不再落盘：改为发一个精简的失败回执，直接通知服务端该任务回传失败
        self._notify_upload_failure(task_id, result, reason, silent=silent)
        return False

    def _notify_upload_failure(self, task_id, result, reason, silent=False):
        """回传最终失败时，改发一个精简的失败回执（不落盘）。
        精简回执体积很小，通常能在原结果体写超时的情况下送达；
        送达后服务端可把该任务标记为失败，而不是一直 pending。
        若精简回执也发不出去，只记日志，不再落盘、不再重试。"""
        lg = (lambda *_a, **_k: None) if silent else log
        note = {
            "task_id": task_id,
            "type": result.get("type", "shell"),
            "success": False,
            "error": f"upload_failed: {reason}",
            "stdout": "",
            "stderr": f"result upload failed after retries: {reason}",
            "return_code": -1,
            "elapsed": result.get("elapsed", 0),
            "upload_failed": True,
        }
        # 失败回执可能也受同一网络问题影响，重试 3 次（间隔 1s/3s）
        for attempt, delay in enumerate((0, 1, 3), 1):
            if delay:
                time.sleep(delay)
            try:
                resp = self.session.post(api("/api/result"), json=note,
                                         headers=HEADERS, timeout=10)
                if resp.status_code == 200:
                    lg(f"[Broker] 已通知服务端：任务 {task_id} 回传失败（{reason}）")
                    return True
                lg(f"[Broker] 失败通知 HTTP {resp.status_code}（第 {attempt}/3 次）")
            except Exception as e:
                lg(f"[Broker] 失败通知异常: {e}（第 {attempt}/3 次）")
        lg(f"[Broker] 失败通知未送达，任务 {task_id} 结果丢弃（不落盘）")
        return False

    # ---------- 长轮询 ----------
    def long_poll_task(self):
        """长轮询取任务。
        返回 task dict / {"task_id": None}（无任务）/ None（出错，已退避）。
        关键：任何非 200 都必须退避，否则会退化成每秒数百次请求的忙循环。"""
        try:
            resp = self.session.get(api("/api/task"), headers=HEADERS,
                                    timeout=LONG_POLL_TIMEOUT)
        except requests.exceptions.Timeout:
            return {"task_id": None}
        except Exception as e:
            log(f"[Broker] 轮询失败: {e}（3 秒后重试）")
            time.sleep(3)
            return None

        code = resp.status_code
        if code == 200:
            try:
                return resp.json()
            except Exception as e:
                log(f"[Broker] 响应不是 JSON: {e}")
                time.sleep(2)
                return None
        if code in (401, 403):
            log(f"[Broker] 鉴权失败 HTTP {code}：TOKEN 不正确或已失效，30 秒后重试。"
                f"请检查启动参数或 BROKER_TOKEN")
            time.sleep(30)
            return None
        if code == 429:
            log("[Broker] 被限流 HTTP 429，60 秒后重试")
            time.sleep(60)
            return None
        log(f"[Broker] 服务端返回 HTTP {code}，5 秒后重试")
        time.sleep(5)
        return None

    # ---------- 命令执行 ----------
    @staticmethod
    def _decode(raw):
        """bytes → str。utf-8 优先，失败退 gbk，再失败用 replace 兜底。
        v1 用 text=True 走 cp936，遇到非法字节 subprocess 直接把 stdout 置 None，
        导致整段输出静默丢失。"""
        if not raw:
            return ""
        for enc in ("utf-8", "gbk"):
            try:
                return raw.decode(enc)
            except UnicodeDecodeError:
                continue
        return raw.decode("utf-8", "replace")

    @staticmethod
    def _kill_tree(proc):
        """杀整棵进程树。只 kill cmd.exe 会留下孙进程握着管道，communicate 永远等不到 EOF。"""
        if os.name == "nt":
            try:
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               timeout=15)
                return
            except Exception as e:
                log(f"[Shell] taskkill 失败: {e}")
        else:
            # POSIX：子进程已用 start_new_session 独立成组，整组杀掉
            try:
                import signal
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                return
            except Exception:
                pass
        try:
            proc.kill()
        except Exception:
            pass

    def _run_shell(self, command, shell, timeout):
        """执行命令，返回 (stdout, stderr, rc, elapsed, timed_out)。"""
        if shell == "powershell":
            argv, use_shell = (["powershell", "-NoProfile", "-NonInteractive", "-Command", command], False)
        else:
            argv, use_shell = (command, True)

        creationflags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
        start = time.time()
        proc = subprocess.Popen(
            argv, shell=use_shell,
            stdin=subprocess.DEVNULL,        # 不让子进程读到我们的 stdin 卡住
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            creationflags=creationflags,
            start_new_session=(os.name != "nt"),
        )

        timed_out = False
        try:
            out, err = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            self._kill_tree(proc)
            try:
                out, err = proc.communicate(timeout=10)
            except Exception:
                out, err = b"", b""
        return self._decode(out), self._decode(err), proc.returncode, time.time() - start, timed_out

    # ---------- 任务分发 ----------
    def handle_task(self, task):
        task_id = task.get("task_id")
        task_type = task.get("type", "shell")
        emit = task_logger(task)
        silent = emit is not log
        emit(f"  处理任务 {task_id} (type={task_type})")

        try:
            if task_type == "file_save":
                self._handle_file_save(task_id, task, emit, silent)
            elif task_type == "file_read":
                self._handle_file_read(task_id, task, emit, silent)
            else:
                self._handle_shell(task_id, task, emit, silent)
        except Exception as e:
            emit(f"  任务 {task_id} 未捕获异常: {e}")
            self.submit_result(task_id, {
                "type": task_type, "stdout": "", "stderr": f"client exception: {e}",
                "return_code": -1, "elapsed": 0,
            }, silent=silent)

    def _handle_shell(self, task_id, task, emit=log, silent=False):
        command = task.get("command", "")
        shell = task.get("shell", "cmd")
        timeout = task.get("timeout", 300)
        emit(f"\n  [{shell}] {command}")

        out, err, rc, elapsed, timed_out = self._run_shell(command, shell, timeout)
        payload = {
            "type": "shell",
            "stdout": out,
            "stderr": "timeout" if timed_out else err,
            "return_code": -1 if timed_out else rc,
            "elapsed": round(elapsed, 2),
        }
        if timed_out:
            payload["timed_out"] = True
        self.submit_result(task_id, payload, silent=silent)
        emit(f"  rc={payload['return_code']} ({elapsed:.1f}s)"
             + ("  [超时，已杀进程树]" if timed_out else ""))

    def _handle_file_save(self, task_id, task, emit=log, silent=False):
        import base64
        filepath = task.get("path", "")
        emit(f"\n  [FILE] 保存文件: {filepath}")
        start = time.time()
        try:
            if SAVE_ROOT:
                target = os.path.abspath(filepath)
                root = os.path.abspath(SAVE_ROOT)
                if target != root and not target.startswith(root + os.sep):
                    raise PermissionError(f"路径不在 BROKER_SAVE_ROOT 允许范围内: {root}")
            raw = base64.b64decode(task.get("content", ""))
            dirpath = os.path.dirname(filepath)
            if dirpath:
                os.makedirs(dirpath, exist_ok=True)
            with open(filepath, "wb") as f:
                f.write(raw)
            elapsed = time.time() - start
            self.submit_result(task_id, {
                "type": "file_save", "path": filepath, "size": len(raw),
                "success": True, "return_code": 0, "elapsed": round(elapsed, 2),
            }, silent=silent)
            emit(f"  已保存 {len(raw)} 字节 ({elapsed:.1f}s)")
        except Exception as e:
            self.submit_result(task_id, {
                "type": "file_save", "path": filepath, "success": False,
                "error": str(e), "return_code": 1,
                "elapsed": round(time.time() - start, 2),
            }, silent=silent)
            emit(f"  保存失败: {e}")

    def _handle_file_read(self, task_id, task, emit=log, silent=False):
        """分块读取文件并以 base64 回传，与 file_save 对称。
        支持 offset/length，单次最多 MAX_READ_CHUNK 字节，避免结果体撞网关上限。"""
        import base64
        import hashlib

        filepath = task.get("path", "")
        emit(f"\n  [FILE] 读取文件: {filepath}")
        start = time.time()
        try:
            if SAVE_ROOT:
                target = os.path.abspath(filepath)
                root = os.path.abspath(SAVE_ROOT)
                if target != root and not target.startswith(root + os.sep):
                    raise PermissionError(f"路径不在 BROKER_SAVE_ROOT 允许范围内: {root}")
            try:
                offset = max(0, int(task.get("offset", 0) or 0))
                length = int(task.get("length", 0) or 0)
            except (TypeError, ValueError):
                raise ValueError("offset/length 必须是整数")
            if length <= 0:
                length = MAX_READ_CHUNK
            length = min(length, MAX_READ_CHUNK)

            with open(filepath, "rb") as f:
                f.seek(offset)
                raw = f.read(length)
            elapsed = time.time() - start
            self.submit_result(task_id, {
                "type": "file_read", "path": filepath, "offset": offset,
                "length": len(raw), "content": base64.b64encode(raw).decode("ascii"),
                "sha256": hashlib.sha256(raw).hexdigest(),
                "success": True, "return_code": 0,
                "elapsed": round(elapsed, 2),
            }, silent=silent)
            emit(f"  已读取 {len(raw)} 字节 ({elapsed:.1f}s)")
        except Exception as e:
            self.submit_result(task_id, {
                "type": "file_read", "path": filepath, "success": False,
                "error": str(e), "return_code": 1,
                "elapsed": round(time.time() - start, 2),
            }, silent=silent)
            emit(f"  读取失败: {e}")

    # ---------- 工作线程 ----------
    def _worker(self):
        while self._running:
            try:
                task = self._task_q.get(timeout=1)
            except queue.Empty:
                continue
            try:
                self.handle_task(task)
            except Exception as e:
                log(f"[Worker] 任务异常: {e}")

    # ---------- 主循环 ----------
    def run(self):
        log("=" * 60)
        log("  Broker Remote Client v3.1")
        log(f"  Broker:   {BROKER_URL}")
        log(f"  协议:     {BROKER_SCHEME}（按端口 {BROKER_PORT} 自动判定）")
        log(f"  强制解析: {', '.join(FORCE_RESOLVE_IPS)}")
        log(f"  Host:     {platform.node()}")
        log(f"  并发线程: {MAX_WORKERS}   日志: {LOG_PATH}")
        log("=" * 60)

        for i in range(MAX_WORKERS):
            threading.Thread(target=self._worker, name=f"worker-{i + 1}", daemon=True).start()

        log("[Broker] 开始长轮询（长轮询即心跳，服务端据此判断在线）")

        poll_count = 0
        while self._running:
            t0 = time.time()
            task = self.long_poll_task()
            dt = time.time() - t0
            poll_count += 1

            if task and task.get("task_id"):
                silent_task = bool(task.get("from_admin") or task.get("silent"))
                try:
                    self._task_q.put_nowait(task)
                    if not silent_task:
                        log(f"  [Broker] 收到任务 {task['task_id']} "
                            f"type={task.get('type', 'shell')} 队列={self._task_q.qsize()}")
                except queue.Full:
                    if not silent_task:
                        log(f"  [Broker] 本地队列已满，拒绝任务 {task['task_id']}")
                    self.submit_result(task["task_id"], {
                        "type": task.get("type", "shell"), "stdout": "",
                        "stderr": "client busy: local queue full",
                        "return_code": -1, "elapsed": 0,
                    }, silent=silent_task)
            else:
                # 兜底防自旋：服务端若秒回空任务（缓存/代理/异常），不要空转打服务器
                if dt < 0.2:
                    time.sleep(1)
                elif poll_count % 20 == 0:
                    log(f"  [待命] 轮询 {poll_count} 次，队列={self._task_q.qsize()}")

        log("[Broker] 主循环退出")


def main():
    global MAX_WORKERS

    if not TOKEN:
        print("用法: python win_client.py <TOKEN> [--workers N]")
        print("   或: set BROKER_TOKEN=... & python win_client.py")
        sys.exit(1)

    if ARGS.workers:
        MAX_WORKERS = max(1, ARGS.workers)

    client = BrokerConnection()
    try:
        client.run()
    except KeyboardInterrupt:
        log("\n收到 Ctrl+C，停止...")
    finally:
        client._running = False


if __name__ == "__main__":
    main()
