#!/usr/bin/env python3
"""
Broker Server - 运行在 Agent 沙箱中

只支持远程执行 shell 命令（cmd / powershell）。

多客户端：每个客户端用自己的 token 认证，服务端按 token 的 sha256 区分设备，
每个设备有独立的待执行队列、在线状态和历史记录。

权限隔离（多租户）：
  - 普通 token = 某个设备的身份，只能管理自己这台设备：
      * 只能从自己的队列取任务、只能回传自己任务的执行结果
      * 提交命令 / 下发文件 / 读取文件时，client 省略即为自己；显式指定别的设备 → 403
      * 只能查看自己的结果、自己的状态和历史（/api/status、/api/clients、看板都只显示自己）
  - 管理员（ADMIN_TOKEN，通过 X-Admin-Token 头或 ?admin_token= 传入）可以管理所有设备、
    查看所有设备、管理 token；管理员 token 不是设备身份，不能用于 /api/task 取任务。

Token 来源（优先级从低到高，后者覆盖前者）：
  1. 环境变量 BROKER_TOKEN          —— 启动兜底 token（防锁死，默认关闭）
  2. 远端文本文件 BROKER_TOKEN_URL  —— 一行一个明文 token（A-Za-z0-9，长度不限），# 之后是注释
                                      仅启动时拉取一次，后续变更用 GET /api/tokens/refresh 手动刷新
  3. 本地 overlay BROKER_TOKEN_LOCAL —— POST /api/tokens 新增的 token（只存哈希）

Token 端点：
  GET  /api/tokens/refresh   - 立即重新拉取远端 token 文件（无需鉴权，浏览器可直接打开，带节流）
  GET  /api/tokens           - 列出所有 token（仅哈希与备注，需 admin）
  POST /api/tokens           - 新增 token（需 admin，明文只返回一次）
  POST /api/tokens/revoke    - 吊销 token（需 admin）

客户端端点（按 token 识别设备）：
  GET  /api/task             - 客户端长轮询取任务（只取自己的队列）
  POST /api/result           - 客户端回传结果（只能回传自己的任务）
  GET  /api/clients          - 列出设备及在线状态（普通 token 只返回自己，admin 返回全部）

AI 提交端点（普通 token 只能针对自己；admin 可指定任意 client）：
  POST /api/command          - 提交 shell 命令（shell 只能是 cmd 或 powershell）
  POST /api/file             - 下发文件（base64 → 客户端落盘）
  POST /api/file/read        - 读取客户端文件区间（base64 回传）
  GET  /api/result/<id>      - 取结果（即时返回，202 表示 pending；只能看自己的任务）
  GET  /api/result/wait/<id> - 长轮询取结果（阻塞等待，实时返回；只能看自己的任务）
"""
import hashlib
import hmac
import html
import json
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections import deque

from flask import Flask, request, jsonify

app = Flask(__name__)

# ============ 配置 ============
BOOTSTRAP_TOKEN = os.environ.get("BROKER_TOKEN", "").strip()
# 管理员 token：硬编码在脚本里（环境变量 BROKER_ADMIN_TOKEN 可覆盖，不设则用下面这个）
ADMIN_TOKEN = os.environ.get("BROKER_ADMIN_TOKEN", "b2c26fbc9931fe01c407ca6efc4731ff").strip()
PORT = int(os.environ.get("PORT") or os.environ.get("BROKER_PORT") or 9099)
LONG_POLL_TIMEOUT = int(os.environ.get("BROKER_LONG_POLL", "25"))
RESULT_TTL = int(os.environ.get("BROKER_RESULT_TTL", "900"))  # 结果保留秒数，防内存泄漏
# 全局默认超时（秒），服务端统一控制；0 表示用任务类型的内置默认值
BROKER_DEFAULT_TIMEOUT = int(os.environ.get("BROKER_DEFAULT_TIMEOUT", "0"))
# 在线判断窗口：长轮询超时 + 缓冲
ONLINE_TIMEOUT = LONG_POLL_TIMEOUT + 15
# AI 取结果的长轮询超时（秒）
RESULT_WAIT_TIMEOUT = int(os.environ.get("BROKER_RESULT_WAIT", "90"))

# Token 远端源
DEFAULT_TOKEN_URL = "https://raw.githubusercontent.com/pornnewbee/socks5-for-serv00/refs/heads/main/Configs/broker/client.txt"
TOKEN_URL = os.environ.get("BROKER_TOKEN_URL", DEFAULT_TOKEN_URL).strip()
TOKEN_URL_AUTH = os.environ.get("BROKER_TOKEN_URL_AUTH", "").strip()  # 私有仓库时填 "Bearer ghp_xxx"
TOKEN_CACHE = os.environ.get("BROKER_TOKEN_CACHE", "/tmp/broker_tokens.cache.json")
TOKEN_LOCAL = os.environ.get("BROKER_TOKEN_LOCAL", "/tmp/broker_tokens.local.json")

TOKEN_RE = re.compile(r"^[A-Za-z0-9]+$")
SHELLS = ("cmd", "powershell")


# ============ Token 文件解析 ============
class TokenFileError(ValueError):
    pass


def parse_token_text(text):
    """解析纯文本 token 文件：一行一个 token（A-Za-z0-9，长度不限），# 之后为注释。
    返回 [(sha256, note), ...]；任何一条不合法整体抛错。"""
    if text.startswith("\ufeff"):
        text = text[1:]
    out, seen = [], set()
    for lineno, raw in enumerate(text.splitlines(), 1):
        body, _, comment = raw.partition("#")
        token = body.strip()
        if not token:
            continue
        if any(ch.isspace() for ch in token) or not TOKEN_RE.match(token):
            raise TokenFileError(f"line {lineno}: invalid token")
        h = hashlib.sha256(token.encode("utf-8")).hexdigest()
        if h in seen:
            raise TokenFileError(f"line {lineno}: duplicate token")
        seen.add(h)
        out.append((h, comment.strip()))
    return out


# ============ Token 存储 ============
class TokenStore:
    """远端 token 列表 + 本地 overlay + 启动兜底 token。
    内存中只保存 sha256，不保留明文；磁盘缓存同样只存哈希。"""

    def __init__(self):
        self.lock = threading.RLock()
        self.refresh_lock = threading.Lock()
        self.by_hash = {}          # sha256 -> {"note", "source", "expires"}
        self.remote = {}           # sha256 -> note
        self.local = {"added": {}, "revoked": []}
        self.etag = None
        self.last_ok = 0
        self.last_attempt = 0
        self.last_err = ""
        self.last_change = 0
        self.bootstrap_hash = hashlib.sha256(BOOTSTRAP_TOKEN.encode("utf-8")).hexdigest() if BOOTSTRAP_TOKEN else None
        self._load_local()
        self._load_cache()
        self._rebuild()
        self.refresh(force=True)   # 仅启动时拉一次远端，后续变更用 GET /api/tokens/refresh 手动触发

    # ---- 本地 overlay ----
    def _load_local(self):
        try:
            with open(TOKEN_LOCAL, "r", encoding="utf-8") as f:
                d = json.load(f)
            if isinstance(d, dict):
                self.local = {
                    "added": d.get("added") or {},
                    "revoked": d.get("revoked") or [],
                }
        except Exception:
            pass

    def _save_local(self):
        try:
            tmp = TOKEN_LOCAL + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.local, f, ensure_ascii=False, indent=1)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, TOKEN_LOCAL)
        except Exception as e:
            print("[TOKEN] save local failed:", e)

    # ---- 远端缓存（仅哈希） ----
    def _load_cache(self):
        try:
            with open(TOKEN_CACHE, "r", encoding="utf-8") as f:
                d = json.load(f)
            for t in d.get("tokens", []):
                if t.get("sha256"):
                    self.remote[t["sha256"]] = t.get("note", "")
        except Exception:
            pass

    def _save_cache(self):
        try:
            tmp = TOKEN_CACHE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(
                    {"tokens": [{"sha256": h, "note": n} for h, n in sorted(self.remote.items())]},
                    f, ensure_ascii=False,
                )
            os.replace(tmp, TOKEN_CACHE)
        except Exception as e:
            print("[TOKEN] save cache failed:", e)

    def _rebuild(self):
        m = {}
        for h, note in self.remote.items():
            m[h] = {"note": note, "source": "remote", "expires": None}
        for h, rec in self.local["added"].items():
            m[h] = {"note": rec.get("note", ""), "source": "local", "expires": rec.get("expires")}
        for h in self.local["revoked"]:
            m.pop(h, None)
        if self.bootstrap_hash and self.bootstrap_hash not in m:
            m[self.bootstrap_hash] = {"note": "bootstrap", "source": "env", "expires": None}
        with self.lock:
            self.by_hash = m

    # ---- 远端拉取 ----
    def refresh(self, force=False):
        if not TOKEN_URL:
            return {"ok": True, "skipped": True, "reason": "BROKER_TOKEN_URL not set"}
        with self.refresh_lock:
            self.last_attempt = time.time()
            req = urllib.request.Request(TOKEN_URL, headers={"User-Agent": "broker-server"})
            if TOKEN_URL_AUTH:
                req.add_header("Authorization", TOKEN_URL_AUTH)
            if self.etag and not force:
                req.add_header("If-None-Match", self.etag)
            try:
                with urllib.request.urlopen(req, timeout=8) as r:
                    body = r.read()
                    self.etag = r.headers.get("ETag") or self.etag
                text = body.decode("utf-8")
                entries = parse_token_text(text)
                new_remote = {h: n for h, n in entries}
                with self.lock:
                    old = set(self.remote.keys())
                    self.remote = new_remote
                added = len(set(new_remote) - old)
                removed = len(old - set(new_remote))
                changed = bool(added or removed)
                self._save_cache()
                self._rebuild()
                self.last_ok = time.time()
                self.last_err = ""
                if changed:
                    self.last_change = self.last_ok
                    print(f"[TOKEN] refreshed: +{added} -{removed}, total={len(new_remote)}")
                return {"ok": True, "count": len(new_remote), "changed": changed,
                        "added": added, "removed": removed}
            except urllib.error.HTTPError as e:
                if e.code == 304:
                    self.last_ok = time.time()
                    return {"ok": True, "not_modified": True, "count": len(self.remote)}
                self.last_err = f"HTTP {e.code}"
            except TokenFileError as e:
                self.last_err = f"parse: {e}"
            except Exception as e:
                self.last_err = f"{type(e).__name__}: {e}"
            print("[TOKEN] refresh failed:", self.last_err)
            return {"ok": False, "error": self.last_err, "count": len(self.remote)}

    # ---- 查询 ----
    def resolve(self, token):
        """token 明文 -> sha256（即 client_id）；无效/过期返回 None。"""
        if not token:
            return None
        h = hashlib.sha256(token.encode("utf-8")).hexdigest()
        with self.lock:
            rec = self.by_hash.get(h)
        if not rec:
            return None
        exp = rec.get("expires")
        if exp and time.time() > exp:
            return None
        return h

    def all_hashes(self):
        with self.lock:
            return set(self.by_hash.keys())

    def non_bootstrap_hashes(self):
        with self.lock:
            return {h for h, r in self.by_hash.items() if r.get("source") != "env"}

    def note_of(self, h):
        with self.lock:
            r = self.by_hash.get(h)
            return r.get("note", "") if r else ""

    def find_by_note(self, text):
        t = (text or "").strip().lower()
        with self.lock:
            return [h for h, r in self.by_hash.items() if (r.get("note") or "").strip().lower() == t]

    # ---- 变更 ----
    def add(self, note="", ttl_days=0):
        token = secrets.token_hex(24)   # 48 位十六进制，只含 0-9a-f
        h = hashlib.sha256(token.encode("utf-8")).hexdigest()
        now = time.time()
        rec = {"note": note, "created": now,
               "expires": (now + ttl_days * 86400) if ttl_days else None}
        with self.lock:
            self.local["added"][h] = rec
            self.local["revoked"] = [x for x in self.local["revoked"] if x != h]
        self._save_local()
        self._rebuild()
        return token, h

    def revoke(self, ref):
        ref = (ref or "").strip().lower()
        with self.lock:
            if ref in self.by_hash:
                h = ref
            else:
                m = [x for x in self.by_hash if x.startswith(ref)]
                if len(m) != 1:
                    return None
                h = m[0]
            self.local["added"].pop(h, None)
            if h not in self.local["revoked"]:
                self.local["revoked"].append(h)
        self._save_local()
        self._rebuild()
        return h


TOKENS = TokenStore()

# ============ 内存存储 ============
clients = {}            # client_id(sha256) -> 设备状态 dict
results = {}            # task_id -> 结果
task_owner = {}         # task_id -> client_id
result_events = {}      # task_id -> [threading.Event, created_ts]，用于长轮询结果通知
lock = threading.Lock()


def new_client(cid):
    return {
        "id": cid,
        "queue": deque(),
        "event": threading.Event(),
        "last_poll": 0,
        "total_executed": 0,
        "history": deque(maxlen=100),
        "created": time.time(),
    }


def ensure_client(cid):
    with lock:
        c = clients.get(cid)
        if not c:
            c = clients[cid] = new_client(cid)
        return c


def is_client_online(c):
    return (time.time() - c["last_poll"]) < ONLINE_TIMEOUT


# ============ 认证 ============
def extract_token():
    token = request.args.get("token", "").strip()
    if not token:
        token = request.headers.get("X-Broker-Token", "").strip()
    if not token:
        token = request.headers.get("Authorization", "").replace("Bearer ", "").strip()
    return token


def current_client_id():
    return TOKENS.resolve(extract_token())


def require_auth():
    """返回 (错误响应, client_id)。"""
    cid = current_client_id()
    if not cid:
        return (jsonify({"error": "unauthorized"}), 401), None
    return None, cid


def is_admin():
    if not ADMIN_TOKEN:
        return False
    t = request.args.get("admin_token", "").strip() or request.headers.get("X-Admin-Token", "").strip()
    return bool(t) and hmac.compare_digest(t, ADMIN_TOKEN)


def require_admin():
    if not is_admin():
        return jsonify({"error": "admin required"}), 403
    return None


# ============ 目标设备解析 ============
def resolve_client_ref(ref):
    """按 设备 id 前缀 / 完整 sha256 / token 备注名 解析目标设备。"""
    ref = (ref or "").strip().lower()
    with lock:
        known = set(clients.keys())
    candidates = TOKENS.non_bootstrap_hashes() | known
    if not candidates and TOKENS.bootstrap_hash:
        candidates = {TOKENS.bootstrap_hash}
    if not ref:
        if len(candidates) == 1:
            return next(iter(candidates)), None
        return None, "client is required (multiple clients configured; GET /api/clients to list)"
    if ref in TOKENS.all_hashes() or ref in known:
        return ref, None
    m = [h for h in (candidates | TOKENS.all_hashes()) if h.startswith(ref)]
    if len(m) == 1:
        return m[0], None
    if len(m) > 1:
        return None, f"ambiguous client prefix: {ref}"
    nm = TOKENS.find_by_note(ref)
    if len(nm) == 1:
        return nm[0], None
    if len(nm) > 1:
        return None, f"ambiguous client note: {ref}"
    return None, f"unknown client: {ref}"


def resolve_target(cid, ref):
    """解析本次请求要操作的设备，并做权限隔离：
      - 管理员（admin token）：可指定任意设备，行为与原来一致；
      - 普通 token：只能操作自己——ref 为空或指向自己 → 自己；指向别人/不存在 → 403。
    返回 (target_id, 错误响应元组或 None)。"""
    ref = (ref or "").strip()
    if is_admin():
        target, terr = resolve_client_ref(ref)
        if terr:
            return None, (jsonify({"error": terr}), 400)
        return target, None
    if not ref:
        return cid, None
    target, terr = resolve_client_ref(ref)
    if terr or target != cid:
        return None, (jsonify({"error": "forbidden: token can only manage its own device"}), 403)
    return cid, None


def check_task_access(task_id, cid):
    """校验当前 token 是否有权访问该任务的结果。
    返回 None 表示允许，否则返回 (jsonify, status_code) 错误响应。"""
    with lock:
        owner = task_owner.get(task_id)
    if owner is None:
        return jsonify({"error": "unknown task"}), 404
    if owner != cid and not is_admin():
        return jsonify({"error": "forbidden: task does not belong to this client"}), 403
    return None


def enqueue(target, task, desc):
    c = ensure_client(target)
    with lock:
        task["client"] = target[:8]
        task_owner[task["task_id"]] = target
        c["queue"].append(task)
        c["history"].append({
            "task_id": task["task_id"], "command": desc,
            "timestamp": time.time(), "status": "queued",
        })
        c["event"].set()
    return task


# ============ 通用 Shell 命令端点 ============

@app.route("/api/command", methods=["POST"])
def submit_command():
    cid = current_client_id()
    admin_flag = is_admin()
    if not cid and not admin_flag:
        return jsonify({"error": "unauthorized"}), 401
    data = request.get_json(force=True)
    cmd = data.get("command", "").strip()
    if not cmd:
        return jsonify({"error": "command is empty"}), 400
    shell = (data.get("shell") or "cmd").strip().lower()
    if shell not in SHELLS:
        return jsonify({"error": "shell must be 'cmd' or 'powershell'"}), 400
    target, terr = resolve_target(cid, data.get("client") or request.args.get("client"))
    if terr:
        return terr
    task_id = uuid.uuid4().hex[:12]
    task = {
        "task_id": task_id,
        "type": "shell",
        "command": cmd,
        "shell": shell,
        "timeout": data.get("timeout", BROKER_DEFAULT_TIMEOUT or 300),
        "timestamp": time.time(),
    }
    if admin_flag:
        task["from_admin"] = True      # 管理员下发的任务：客户端不写日志
    enqueue(target, task, cmd)
    return jsonify({"task_id": task_id, "status": "queued", "client": target[:8]})


@app.route("/api/result/<task_id>", methods=["GET"])
def get_result(task_id):
    """AI 取任务结果（即时返回，202 表示 pending；只能看自己设备的任务）"""
    cid = current_client_id()
    if not cid and not is_admin():
        return jsonify({"error": "unauthorized"}), 401
    aerr = check_task_access(task_id, cid)
    if aerr: return aerr
    with lock:
        if task_id in results:
            return jsonify(results[task_id])
    return jsonify({"status": "pending", "task_id": task_id}), 202


@app.route("/api/result/wait/<task_id>", methods=["GET"])
def wait_result(task_id):
    """AI 长轮询取任务结果（阻塞等待，实时返回）。
    客户端回传结果时通过 result_events[task_id][0].set() 唤醒。"""
    cid = current_client_id()
    if not cid and not is_admin():
        return jsonify({"error": "unauthorized"}), 401
    aerr = check_task_access(task_id, cid)
    if aerr: return aerr
    with lock:
        if task_id in results:
            return jsonify(results[task_id])
        ev = result_events.get(task_id)
        if not ev:
            ev = [threading.Event(), time.time()]
            result_events[task_id] = ev
    ev[0].wait(timeout=RESULT_WAIT_TIMEOUT)
    with lock:
        if task_id in results:
            result_events.pop(task_id, None)
            return jsonify(results[task_id])
        result_events.pop(task_id, None)
    return jsonify({"status": "pending", "task_id": task_id, "message": "wait timeout"}), 202


# ============ 文件下发端点 ============
# 客户端已实现 type=file_save（base64 解码后落盘），此处只负责入队。
MAX_FILE_B64 = int(os.environ.get("BROKER_MAX_FILE_B64", str(90 * 1024 * 1024)))


@app.route("/api/file", methods=["POST"])
def push_file():
    """AI 下发文件到客户端。
    请求体：{"path": "E:\\\\tmp\\\\a.bin", "content": "<base64>", "client": "pc-a", "timeout": 300}
    客户端收到后 base64 解码并写入 path（已存在则覆盖）。"""
    cid = current_client_id()
    admin_flag = is_admin()
    if not cid and not admin_flag:
        return jsonify({"error": "unauthorized"}), 401
    data = request.get_json(force=True)
    path = (data.get("path") or "").strip()
    content = data.get("content") or ""
    if not path:
        return jsonify({"error": "path is empty"}), 400
    if not content:
        return jsonify({"error": "content is empty"}), 400
    if len(content) > MAX_FILE_B64:
        return jsonify({
            "error": f"content too large: {len(content)} > {MAX_FILE_B64} b64 chars"
        }), 413
    target, terr = resolve_target(cid, data.get("client") or request.args.get("client"))
    if terr:
        return terr
    task_id = uuid.uuid4().hex[:12]
    task = {
        "task_id": task_id,
        "type": "file_save",
        "path": path,
        "content": content,
        "timeout": data.get("timeout", BROKER_DEFAULT_TIMEOUT or 300),
        "timestamp": time.time(),
    }
    if admin_flag:
        task["from_admin"] = True      # 管理员下发的任务：客户端不写日志
    enqueue(target, task, f"file_save:{path}")
    print(f"[FILE] {task_id} -> {target[:8]}: {path} ({len(content)} b64 chars)")
    return jsonify({
        "task_id": task_id, "status": "queued", "client": target[:8], "path": path,
        "b64_len": len(content), "size": len(content) * 3 // 4,
    })


MAX_FILE_READ = int(os.environ.get("BROKER_MAX_FILE_READ", str(20 * 1024 * 1024)))


@app.route("/api/file/read", methods=["POST"])
def read_file():
    """AI 请求读取客户端文件的指定区间。
    请求体：{"path": "E:\\\\tmp\\\\a.bin", "offset": 0, "length": 20971520, "client": "pc-a"}
    length=0 表示用客户端默认值（默认 20MB，上限由客户端 MAX_READ_CHUNK 控制）。
    结果通过 /api/result/<task_id> 或 /api/result/wait/<task_id> 取回：
    {"type":"file_read","content":"<base64>","sha256":"...","offset":...,"length":...}
    """
    cid = current_client_id()
    admin_flag = is_admin()
    if not cid and not admin_flag:
        return jsonify({"error": "unauthorized"}), 401
    data = request.get_json(force=True)
    path = (data.get("path") or "").strip()
    if not path:
        return jsonify({"error": "path is empty"}), 400
    try:
        offset = max(0, int(data.get("offset", 0) or 0))
        length = max(0, int(data.get("length", 0) or 0))
    except (TypeError, ValueError):
        return jsonify({"error": "offset/length must be integers"}), 400
    if length > MAX_FILE_READ:
        return jsonify({"error": f"length too large: {length} > {MAX_FILE_READ}"}), 413
    target, terr = resolve_target(cid, data.get("client") or request.args.get("client"))
    if terr:
        return terr
    task_id = uuid.uuid4().hex[:12]
    task = {
        "task_id": task_id,
        "type": "file_read",
        "path": path,
        "offset": offset,
        "length": length,
        "timeout": data.get("timeout", BROKER_DEFAULT_TIMEOUT or 120),
        "timestamp": time.time(),
    }
    if admin_flag:
        task["from_admin"] = True      # 管理员下发的任务：客户端不写日志
    enqueue(target, task, f"file_read:{path}@{offset}+{length}")
    print(f"[FILE READ] {task_id} -> {target[:8]}: {path} offset={offset} length={length}")
    return jsonify({
        "task_id": task_id, "status": "queued", "client": target[:8], "path": path,
        "offset": offset, "length": length,
    })


# ============ 任务分发端点（客户端长轮询） ============

@app.route("/api/task", methods=["GET"])
def get_task():
    """客户端长轮询取任务（shell / file_save / file_read）。
    长轮询本身就是心跳：每次调用更新该设备的 last_poll。"""
    err, cid = require_auth()
    if err: return err
    c = ensure_client(cid)
    deadline = time.time() + LONG_POLL_TIMEOUT
    while True:
        with lock:
            c["last_poll"] = time.time()
            if c["queue"]:
                return jsonify(c["queue"].popleft())
            c["event"].clear()
            if c["queue"]:
                return jsonify(c["queue"].popleft())
        remaining = deadline - time.time()
        if remaining <= 0:
            break
        c["event"].wait(timeout=remaining)
    with lock:
        c["last_poll"] = time.time()
    return jsonify({"task_id": None})


@app.route("/api/result", methods=["POST"])
def submit_result():
    """客户端回传结果（shell / file_*）"""
    err, cid = require_auth()
    if err: return err
    data = request.get_json(force=True)
    task_id = data.get("task_id")
    with lock:
        owner = task_owner.get(task_id)
        if owner and owner != cid:
            return jsonify({"error": "task does not belong to this client"}), 403
        data["_ts"] = time.time()
        data["_client"] = cid[:8]
        results[task_id] = data
        c = clients.get(cid)
        if c:
            c["total_executed"] += 1
            for h in c["history"]:
                if h["task_id"] == task_id:
                    h["status"] = f"done(rc={data.get('return_code', data.get('success', '?'))})"
                    break
        ev = result_events.get(task_id)
        if ev:
            ev[0].set()
    print(f"[RESULT] {task_id} <- {cid[:8]}: {str(data)[:200]}")
    return jsonify({"status": "ok"})


# ============ 通用状态端点 ============

def _clients_summary(only_cid=None):
    """设备状态汇总。only_cid 不为空时只统计该设备（普通 token 的权限隔离）。"""
    with lock:
        rows = []
        for h, c in clients.items():
            if only_cid and h != only_cid:
                continue
            rows.append({
                "id": h[:8],
                "note": TOKENS.note_of(h),
                "online": is_client_online(c),
                "pending": len(c["queue"]),
                "last_poll": c["last_poll"],
                "total_executed": c["total_executed"],
            })
        seen = set(clients.keys())
        for h in sorted(TOKENS.non_bootstrap_hashes() - seen):
            if only_cid and h != only_cid:
                continue
            rows.append({
                "id": h[:8], "note": TOKENS.note_of(h), "online": False,
                "pending": 0, "last_poll": 0, "total_executed": 0,
            })
        scoped = [c for h, c in clients.items() if not only_cid or h == only_cid]
        totals = {
            "total_executed": sum(c["total_executed"] for c in scoped),
            "last_poll_time": max([c["last_poll"] for c in scoped] or [0]),
            "pending_commands": sum(len(c["queue"]) for c in scoped),
        }
    rows.sort(key=lambda r: (not r["online"], -r["last_poll"]))
    return rows, totals


@app.route("/api/status", methods=["GET"])
def api_status():
    cid = current_client_id()
    admin = is_admin()
    if not cid and not admin:
        return jsonify({"error": "unauthorized"}), 401
    # 普通 token 只看自己；admin 看全部
    rows, totals = _clients_summary(None if admin else cid)
    payload = {
        "client_online": any(r["online"] for r in rows),
        "pending_commands": totals["pending_commands"],
        "total_executed": totals["total_executed"],
        "last_poll_time": totals["last_poll_time"],
        "clients": rows,
    }
    if cid:
        payload["self"] = cid[:8]
    if admin:
        payload["tokens"] = {
            "count": len(TOKENS.all_hashes()),
            "url_configured": bool(TOKEN_URL),
            "local_added": len(TOKENS.local["added"]),
            "last_ok": TOKENS.last_ok,
            "last_attempt": TOKENS.last_attempt,
            "last_err": TOKENS.last_err,
        }
    return jsonify(payload)


@app.route("/api/clients", methods=["GET"])
def api_clients():
    cid = current_client_id()
    admin = is_admin()
    if not cid and not admin:
        return jsonify({"error": "unauthorized"}), 401
    rows, _ = _clients_summary(None if admin else cid)
    return jsonify({"count": len(rows), "clients": rows})


# ============ Token 管理端点 ============

_refresh_lock = threading.Lock()
_refresh_last = [0.0]


@app.route("/api/tokens/refresh", methods=["GET", "POST"])
def tokens_refresh():
    """立即重新拉取远端 token 文件（无需鉴权，浏览器直接打开即可）。
    带 2 秒节流，防止公开环境下被反复触发打爆 GitHub。"""
    now = time.time()
    with _refresh_lock:
        if now - _refresh_last[0] < 2:
            return jsonify({
                "ok": True, "throttled": True, "count": len(TOKENS.remote),
                "tokens_count": len(TOKENS.all_hashes()), "time": now,
            })
        _refresh_last[0] = now
    res = TOKENS.refresh(force=True)
    res["tokens_count"] = len(TOKENS.all_hashes())
    res["time"] = time.time()
    return jsonify(res)


@app.route("/api/tokens", methods=["GET", "POST"])
def tokens_api():
    aerr = require_admin()
    if aerr: return aerr
    if request.method == "POST":
        data = request.get_json(force=True, silent=True) or {}
        note = (data.get("note") or "").strip()
        try:
            ttl_days = int(data.get("ttl_days") or 0)
        except (TypeError, ValueError):
            return jsonify({"error": "ttl_days must be integer"}), 400
        token, h = TOKENS.add(note=note, ttl_days=ttl_days)
        print(f"[TOKEN] added {h[:8]} note={note!r}")
        return jsonify({"token": token, "id": h[:8], "sha256": h, "note": note})
    with TOKENS.lock:
        items = [{
            "id": h[:8], "sha256": h, "source": r.get("source"),
            "note": r.get("note", ""), "expires": r.get("expires"),
        } for h, r in sorted(TOKENS.by_hash.items())]
    return jsonify({
        "count": len(items), "tokens": items,
        "last_ok": TOKENS.last_ok, "last_err": TOKENS.last_err,
        "url_configured": bool(TOKEN_URL),
    })


@app.route("/api/tokens/revoke", methods=["POST"])
def tokens_revoke():
    aerr = require_admin()
    if aerr: return aerr
    data = request.get_json(force=True, silent=True) or {}
    ref = (data.get("id") or data.get("sha256") or "").strip()
    if not ref:
        return jsonify({"error": "id is required"}), 400
    h = TOKENS.revoke(ref)
    if not h:
        return jsonify({"error": "token not found or ambiguous"}), 404
    print(f"[TOKEN] revoked {h[:8]}")
    return jsonify({"status": "revoked", "id": h[:8]})


# 兼容旧心跳端点（客户端不再调用，保留以防旧版客户端连接）
@app.route("/api/heartbeat", methods=["POST"])
def heartbeat():
    err, cid = require_auth()
    if err: return err
    c = ensure_client(cid)
    with lock:
        c["last_poll"] = time.time()
    return jsonify({"status": "ok"})


# ============ Dashboard ============

@app.route("/")
def dashboard():
    # 看板同样需要鉴权，避免命令历史裸奔；普通 token 只看自己的设备，admin 看全部
    cid = current_client_id()
    admin = is_admin()
    if not cid and not admin:
        return ("<h1>401</h1><p>需要 token：/?token=YOUR_TOKEN</p>", 401)
    only = None if admin else cid
    rows, _ = _clients_summary(only)
    history = []
    pending = 0
    with lock:
        for h, c in clients.items():
            if only and h != only:
                continue
            pending += len(c["queue"])
            for x in c["history"]:
                history.append((h[:8], x["timestamp"], x["command"], x["status"]))
    history.sort(key=lambda x: -x[1])
    history = history[:20]

    def fmt_time(ts):
        if not ts: return "N/A"
        return time.strftime("%H:%M:%S", time.localtime(ts))

    client_html = "".join(
        f'<tr><td>{html.escape(r["id"])}</td><td>{html.escape(r["note"])}</td>'
        f'<td class="{"online" if r["online"] else "offline"}">{"🟢 在线" if r["online"] else "🔴 离线"}</td>'
        f'<td>{r["pending"]}</td><td>{r["total_executed"]}</td>'
        f'<td>{fmt_time(r["last_poll"])}</td></tr>'
        for r in rows)
    history_html = "".join(
        f'<tr><td>{fmt_time(ts)}</td><td>{html.escape(c)}</td>'
        f'<td class="cmd">{html.escape(str(cmd)[:60])}</td><td>{html.escape(str(st))}</td></tr>'
        for c, ts, cmd, st in history)
    admin_note = (f' | Token 数: {len(TOKENS.all_hashes())} | 远端同步: {fmt_time(TOKENS.last_ok)}'
                  + (' <span class="offline">' + html.escape(TOKENS.last_err) + '</span>' if TOKENS.last_err else '')
                  ) if admin else ''

    return f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>Broker</title><meta http-equiv="refresh" content="3">
<style>
body{{font-family:monospace;margin:20px;background:#1e1e1e;color:#d4d4d4;}}
h1,h2{{color:#569cd6;}} .card{{background:#252526;padding:15px;border-radius:5px;margin:10px 0;}}
.online{{color:#4ec9b0;}}.offline{{color:#f44747;}}
table{{border-collapse:collapse;width:100%;}}td,th{{padding:4px 8px;text-align:left;border-bottom:1px solid #333;}}
.cmd{{color:#ce9178;}}
</style></head><body>
<h1>🖥️ Broker</h1>
<div class="card">
<h2>设备 ({len(rows)})</h2>
<p>待执行任务总数: {pending}{admin_note}</p>
<table><tr><th>id</th><th>备注</th><th>状态</th><th>待执行</th><th>已执行</th><th>最后轮询</th></tr>{client_html}</table>
</div>
<div class="card"><h2>最近历史</h2><table><tr><th>时间</th><th>设备</th><th>命令</th><th>状态</th></tr>{history_html}</table></div>
</body></html>"""


# ============ 文件下载端点 ============

@app.route("/api/download/<filename>", methods=["GET"])
def download_file(filename):
    """下载服务端同目录下的 .py 文件（仅 admin，普通 token 不给看服务端源码）"""
    aerr = require_admin()
    if aerr: return aerr
    # 只允许下载同目录下的 .py 文件
    if not filename.endswith(".py"):
        return jsonify({"error": "only .py files"}), 400
    filepath = os.path.join(os.path.dirname(os.path.abspath(__file__)), filename)
    if not os.path.exists(filepath):
        return jsonify({"error": f"{filename} not found"}), 404
    with open(filepath, "r", encoding="utf-8") as f:
        content = f.read()
    return jsonify({"filename": filename, "content": content, "size": len(content)})


def _result_cleaner():
    """后台线程：定期清理过期结果与僵死等待事件，防止内存泄漏。"""
    while True:
        time.sleep(30)
        now = time.time()
        cutoff = now - RESULT_TTL
        with lock:
            stale = [k for k, v in results.items() if v.get("_ts", 0) < cutoff]
            for k in stale:
                results.pop(k, None)
                task_owner.pop(k, None)
            stale_ev = [k for k, ev in result_events.items()
                        if (now - ev[1]) > RESULT_WAIT_TIMEOUT + 10 and k not in results]
            for k in stale_ev:
                result_events.pop(k, None)
        if stale:
            print(f"[CLEAN] 清理 {len(stale)} 条过期结果")


if __name__ == "__main__":
    threading.Thread(target=_result_cleaner, daemon=True).start()
    print("=" * 60)
    print(f"  Broker Server on 0.0.0.0:{PORT} (long poll {LONG_POLL_TIMEOUT}s)")
    print(f"  Token URL : {TOKEN_URL or '(not configured)'} (manual refresh: GET /api/tokens/refresh)")
    print(f"  Tokens    : {len(TOKENS.all_hashes())} (last_ok={TOKENS.last_ok or 'never'}, err={TOKENS.last_err or '-'})")
    print(f"  Admin API : {'enabled' if ADMIN_TOKEN else 'disabled (set BROKER_ADMIN_TOKEN)'}")
    print("=" * 60)
    app.run(host="0.0.0.0", port=PORT, debug=False, threaded=True)
