#!/usr/bin/env python3
"""
Broker Server - 运行在 Agent 沙箱中

支持两种任务类型：
  - shell: 远程执行 cmd/powershell 命令（通用）
  - mcp:   Roblox Studio MCP 工具调用（专用）

在线判断：客户端持续长轮询 /api/task，服务端记录最后一次轮询时间，
超时窗口 = LONG_POLL_TIMEOUT + 15s 即判定离线。无需独立心跳。

MCP 端点：
  POST /api/mcp/call     - AI 提交工具调用
  GET  /api/result/<id>      - AI 取结果（即时返回，202 表示 pending）
  GET  /api/result/wait/<id> - AI 长轮询取结果（阻塞等待，实时返回）
  GET  /api/mcp/result/<id>  - 同上（兼容旧路径）
  GET  /api/mcp/tools    - AI 获取工具列表（动态发现）
  POST /api/mcp/tools    - Windows 客户端上报工具列表
  GET  /api/mcp/status   - MCP 客户端状态

文件端点：
  POST /api/file         - AI 下发文件（base64 → 客户端落盘）
  POST /api/file/read    - AI 读取客户端文件指定区间（base64 回传，支持分块）
"""
import json
import time
import uuid
import threading
import os
from collections import deque
from flask import Flask, request, jsonify

app = Flask(__name__)

# ============ 配置 ============
AUTH_TOKEN = os.environ.get("BROKER_TOKEN", "mLJfiJ_qDVMnLP-ca-UfWapzH9zdGe56L224Qw5kUII")
PORT = int(os.environ.get("PORT") or os.environ.get("BROKER_PORT") or 9099)
LONG_POLL_TIMEOUT = int(os.environ.get("BROKER_LONG_POLL", "25"))
RESULT_TTL = int(os.environ.get("BROKER_RESULT_TTL", "900"))  # 结果保留秒数，防内存泄漏
# 全局默认超时（秒），服务端统一控制；0 表示用各任务类型的内置默认值
BROKER_DEFAULT_TIMEOUT = int(os.environ.get("BROKER_DEFAULT_TIMEOUT", "0"))
# 在线判断窗口：长轮询超时 + 缓冲
ONLINE_TIMEOUT = LONG_POLL_TIMEOUT + 15
# AI 取结果的长轮询超时（秒）
RESULT_WAIT_TIMEOUT = int(os.environ.get("BROKER_RESULT_WAIT", "90"))

# ============ 内存存储 ============
pending_commands = deque()
results = {}
command_history = deque(maxlen=100)
lock = threading.Lock()
cmd_event = threading.Event()
result_events = {}  # task_id -> threading.Event，用于长轮询结果通知

# 客户端状态（统一，靠长轮询判断在线）
client_status = {
    "last_poll_time": 0,       # 最后一次长轮询 /api/task 的时间
    "total_executed": 0,       # 总执行命令数
    "total_mcp_calls": 0,      # 总 MCP 调用次数
    "tools": [],               # MCP 工具列表
    "tools_updated": 0,        # 工具列表最后更新时间
    "studio_pid": None,        # StudioMCP.exe PID
}

# ============ 认证 ============
def check_auth():
    """鉴权：优先 query token，其次 X-Broker-Token 头，最后 Authorization。
    注意：发布到应用网关后，Authorization 头会被网关自身的鉴权覆盖，
    因此不能把它作为唯一凭据。"""
    token = request.args.get("token", "").strip()
    if not token:
        token = request.headers.get("X-Broker-Token", "").strip()
    if not token:
        token = request.headers.get("Authorization", "").replace("Bearer ", "").strip()
    return token == AUTH_TOKEN

def require_auth():
    if not check_auth():
        return jsonify({"error": "unauthorized"}), 401
    return None

def is_client_online():
    now = time.time()
    return (now - client_status["last_poll_time"]) < ONLINE_TIMEOUT

# ============ 通用 Shell 命令端点 ============

@app.route("/api/command", methods=["POST"])
def submit_command():
    err = require_auth()
    if err: return err
    data = request.get_json(force=True)
    cmd = data.get("command", "").strip()
    if not cmd:
        return jsonify({"error": "command is empty"}), 400
    task_id = str(uuid.uuid4())[:8]
    with lock:
        pending_commands.append({
            "task_id": task_id,
            "type": "shell",
            "command": cmd,
            "shell": data.get("shell", "cmd"),
            "timeout": data.get("timeout", BROKER_DEFAULT_TIMEOUT or 300),
            "timestamp": time.time(),
        })
        command_history.append({"task_id": task_id, "command": cmd, "timestamp": time.time(), "status": "queued"})
    cmd_event.set()
    return jsonify({"task_id": task_id, "status": "queued"})

# ============ MCP 专用端点 ============

@app.route("/api/mcp/call", methods=["POST"])
def mcp_call():
    """AI 提交 MCP 工具调用"""
    err = require_auth()
    if err: return err
    data = request.get_json(force=True)
    tool_name = data.get("tool", "").strip()
    if not tool_name:
        return jsonify({"error": "tool name is empty"}), 400
    task_id = str(uuid.uuid4())[:8]
    with lock:
        pending_commands.append({
            "task_id": task_id,
            "type": "mcp",
            "tool": tool_name,
            "arguments": data.get("arguments", {}),
            "timeout": data.get("timeout", BROKER_DEFAULT_TIMEOUT or 60),
            "timestamp": time.time(),
        })
        command_history.append({"task_id": task_id, "command": f"mcp:{tool_name}", "timestamp": time.time(), "status": "queued"})
    cmd_event.set()
    print(f"[MCP CALL] {task_id}: {tool_name}")
    return jsonify({"task_id": task_id, "status": "queued"})

@app.route("/api/mcp/result/<task_id>", methods=["GET"])
@app.route("/api/result/<task_id>", methods=["GET"])
def get_result(task_id):
    """AI 取任务结果（即时返回，202 表示 pending）"""
    err = require_auth()
    if err: return err
    with lock:
        if task_id in results:
            return jsonify(results[task_id])
    return jsonify({"status": "pending", "task_id": task_id}), 202

@app.route("/api/result/wait/<task_id>", methods=["GET"])
def wait_result(task_id):
    """AI 长轮询取任务结果（阻塞等待，实时返回）。
    客户端回传结果时通过 result_events[task_id].set() 唤醒。"""
    err = require_auth()
    if err: return err
    # 结果可能已经就绪
    with lock:
        if task_id in results:
            return jsonify(results[task_id])
        # 注册 per-task Event
        if task_id not in result_events:
            result_events[task_id] = threading.Event()
        ev = result_events[task_id]
    # 阻塞等待结果通知，最多等 RESULT_WAIT_TIMEOUT 秒
    ev.wait(timeout=RESULT_WAIT_TIMEOUT)
    with lock:
        if task_id in results:
            # 清理 Event
            result_events.pop(task_id, None)
            return jsonify(results[task_id])
    # 超时
    with lock:
        result_events.pop(task_id, None)
    return jsonify({"status": "pending", "task_id": task_id, "message": "wait timeout"}), 202

@app.route("/api/mcp/tools", methods=["GET", "POST"])
def mcp_tools():
    """GET: AI 获取工具列表 / POST: Windows 客户端上报工具列表"""
    err = require_auth()
    if err: return err
    if request.method == "POST":
        data = request.get_json(force=True)
        with lock:
            client_status["tools"] = data.get("tools", [])
            client_status["tools_updated"] = time.time()
        print(f"[MCP] Tools reported: {len(client_status['tools'])} tools")
        return jsonify({"status": "ok", "count": len(client_status["tools"])})
    else:
        with lock:
            return jsonify({
                "tools": client_status["tools"],
                "tools_updated": client_status["tools_updated"],
                "client_online": is_client_online(),
            })

@app.route("/api/mcp/status", methods=["GET"])
def mcp_status_endpoint():
    """MCP 客户端状态（兼容旧接口，在线判断改为基于长轮询）"""
    err = require_auth()
    if err: return err
    with lock:
        return jsonify({
            "online": is_client_online(),
            "tools_count": len(client_status["tools"]),
            "tools_updated": client_status["tools_updated"],
            "total_calls": client_status["total_mcp_calls"],
            "studio_pid": client_status["studio_pid"],
        })

# ============ 文件下发端点 ============
# 客户端已实现 type=file_save（base64 解码后落盘），此处只负责入队。
MAX_FILE_B64 = int(os.environ.get("BROKER_MAX_FILE_B64", str(90 * 1024 * 1024)))

@app.route("/api/file", methods=["POST"])
def push_file():
    """AI 下发文件到客户端。
    请求体：{"path": "E:\\\\tmp\\\\a.bin", "content": "<base64>", "timeout": 300}
    客户端收到后 base64 解码并写入 path（已存在则覆盖）。"""
    err = require_auth()
    if err: return err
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
    task_id = str(uuid.uuid4())[:8]
    with lock:
        pending_commands.append({
            "task_id": task_id,
            "type": "file_save",
            "path": path,
            "content": content,
            "timeout": data.get("timeout", BROKER_DEFAULT_TIMEOUT or 300),
            "timestamp": time.time(),
        })
        command_history.append({
            "task_id": task_id, "command": f"file_save:{path}",
            "timestamp": time.time(), "status": "queued",
        })
    cmd_event.set()
    print(f"[FILE] {task_id}: {path} ({len(content)} b64 chars)")
    return jsonify({
        "task_id": task_id, "status": "queued", "path": path,
        "b64_len": len(content), "size": len(content) * 3 // 4,
    })

MAX_FILE_READ = int(os.environ.get("BROKER_MAX_FILE_READ", str(20 * 1024 * 1024)))

@app.route("/api/file/read", methods=["POST"])
def read_file():
    """AI 请求读取客户端文件的指定区间。
    请求体：{"path": "E:\\\\tmp\\\\a.bin", "offset": 0, "length": 20971520}
    length=0 表示用客户端默认值（默认 20MB，上限由客户端 MAX_READ_CHUNK 控制）。
    结果通过 /api/result/<task_id> 或 /api/result/wait/<task_id> 取回：
    {"type":"file_read","content":"<base64>","sha256":"...","offset":...,"length":...}
    """
    err = require_auth()
    if err: return err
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
    task_id = str(uuid.uuid4())[:8]
    with lock:
        pending_commands.append({
            "task_id": task_id,
            "type": "file_read",
            "path": path,
            "offset": offset,
            "length": length,
            "timeout": data.get("timeout", BROKER_DEFAULT_TIMEOUT or 120),
            "timestamp": time.time(),
        })
        command_history.append({
            "task_id": task_id, "command": f"file_read:{path}@{offset}+{length}",
            "timestamp": time.time(), "status": "queued",
        })
    cmd_event.set()
    print(f"[FILE READ] {task_id}: {path} offset={offset} length={length}")
    return jsonify({
        "task_id": task_id, "status": "queued", "path": path,
        "offset": offset, "length": length,
    })

# ============ 任务分发端点（Windows 客户端长轮询） ============

@app.route("/api/task", methods=["GET"])
def get_task():
    """Windows 客户端长轮询取任务（shell 或 mcp）。
    长轮询本身就是心跳：每次调用更新 last_poll_time。"""
    err = require_auth()
    if err: return err
    # 先 clear 再复查队列，避免 clear 吞掉新任务的唤醒信号
    cmd_event.clear()
    with lock:
        client_status["last_poll_time"] = time.time()
        if pending_commands:
            return jsonify(pending_commands.popleft())
    cmd_event.wait(timeout=LONG_POLL_TIMEOUT)
    with lock:
        client_status["last_poll_time"] = time.time()
        if pending_commands:
            return jsonify(pending_commands.popleft())
    return jsonify({"task_id": None})

@app.route("/api/result", methods=["POST"])
def submit_result():
    """Windows 客户端回传结果（shell 或 mcp）"""
    err = require_auth()
    if err: return err
    data = request.get_json(force=True)
    task_id = data.get("task_id")
    with lock:
        data["_ts"] = time.time()
        results[task_id] = data
        client_status["total_executed"] += 1
        if data.get("type") == "mcp":
            client_status["total_mcp_calls"] += 1
        for h in command_history:
            if h["task_id"] == task_id:
                h["status"] = f"done(rc={data.get('return_code', data.get('success', '?'))})"
                break
        # 唤醒长轮询等待结果的 AI 端
        if task_id in result_events:
            result_events[task_id].set()
    print(f"[RESULT] {task_id}: {str(data)[:200]}")
    return jsonify({"status": "ok"})

# ============ 通用状态端点 ============

@app.route("/api/status", methods=["GET"])
def api_status():
    err = require_auth()
    if err: return err
    with lock:
        online = is_client_online()
        return jsonify({
            "client_online": online,
            "mcp_tools_count": len(client_status["tools"]),
            "pending_commands": len(pending_commands),
            "total_executed": client_status["total_executed"],
            "total_mcp_calls": client_status["total_mcp_calls"],
            "last_poll_time": client_status["last_poll_time"],
        })

# 兼容旧心跳端点（客户端不再调用，保留以防旧版客户端连接）
@app.route("/api/heartbeat", methods=["POST"])
@app.route("/api/mcp/heartbeat", methods=["POST"])
def heartbeat():
    err = require_auth()
    if err: return err
    return jsonify({"status": "ok"})

# ============ Dashboard ============

@app.route("/")
def dashboard():
    # 看板同样需要鉴权，避免命令历史与工具列表裸奔
    if not check_auth():
        return ("<h1>401</h1><p>需要 token：/?token=YOUR_TOKEN</p>", 401)
    with lock:
        online = is_client_online()
        tools = client_status["tools"]
        pending = len(pending_commands)
        history = list(command_history)[-20:]

    def fmt_time(ts):
        if not ts: return "N/A"
        return time.strftime("%H:%M:%S", time.localtime(ts))

    tools_html = "".join(f'<tr><td>{t.get("name","")}</td><td>{t.get("title","")}</td></tr>' for t in tools)
    history_html = "".join(f'<tr><td>{fmt_time(h["timestamp"])}</td><td class="cmd">{h["command"][:60]}</td><td>{h["status"]}</td></tr>' for h in history)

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
<h2>客户端状态</h2>
<p>客户端: <span class="{'online' if online else 'offline'}">{'🟢 在线' if online else '🔴 离线'}</span>
 | 工具数: {len(tools)} | 待执行: {pending}</p>
</div>
<div class="card"><h2>MCP 工具 ({len(tools)})</h2><table><tr><th>name</th><th>title</th></tr>{tools_html}</table></div>
<div class="card"><h2>历史</h2><table><tr><th>时间</th><th>命令</th><th>状态</th></tr>{history_html}</table></div>
</body></html>"""

# ============ 文件下载端点 ============

@app.route("/api/download/<filename>", methods=["GET"])
def download_file(filename):
    """让 Windows 客户端下载脚本文件"""
    err = require_auth()
    if err: return err
    # 只允许下载 Win 目录下的 .py 文件
    if not filename.endswith(".py"):
        return jsonify({"error": "only .py files"}), 400
    filepath = os.path.join(os.path.dirname(os.path.abspath(__file__)), filename)
    if not os.path.exists(filepath):
        return jsonify({"error": f"{filename} not found"}), 404
    with open(filepath, "r", encoding="utf-8") as f:
        content = f.read()
    return jsonify({"filename": filename, "content": content, "size": len(content)})

def _result_cleaner():
    """后台线程：定期清理过期结果，防止 results 字典无界增长。"""
    while True:
        time.sleep(60)
        cutoff = time.time() - RESULT_TTL
        with lock:
            stale = [k for k, v in results.items() if v.get("_ts", 0) < cutoff]
            for k in stale:
                results.pop(k, None)
            stale_ev = [k for k in result_events if k not in results]
            for k in stale_ev:
                result_events.pop(k, None)
        if stale:
            print(f"[CLEAN] 清理 {len(stale)} 条过期结果")


if __name__ == "__main__":
    threading.Thread(target=_result_cleaner, daemon=True).start()
    print("=" * 60)
    print(f"  Broker Server on 0.0.0.0:{PORT} (long poll {LONG_POLL_TIMEOUT}s)")
    print(f"  Auth Token: {AUTH_TOKEN}")
    print("=" * 60)
    app.run(host="0.0.0.0", port=PORT, debug=False, threaded=True)
