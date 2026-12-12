"""qq_admin_ui.py — QQ 机器人管理 UI（本机 Web 界面）

浏览器打开 http://127.0.0.1:39765 ：
  - 状态：daemon / agent / NapCat 连接、账号、统计、模型链降级状态
  - 模型：降级链排序编辑、暂停/恢复机器人
  - 人设/风格卡：在线编辑 personas/current.md 与 styles/current_style.md
  - 记忆：memory_stream.jsonl 浏览与清空
  - 表情包：仓库清单

安全模型：仅绑定 127.0.0.1；所有读写文件路径均为模块级常量；
不做鉴权（回环绑定 + 本机单用户场景），勿将端口暴露到局域网。

用法：python qq_admin_ui.py [--port 39765] [--daemon-port 39763] [--agent-port 39764]
"""

import argparse
import hmac
import http.client
import json
import os
import pathlib
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import qq_common as C
import qq_evolved
import qq_memory
from qq_protocol_status import snowluma_protocol_status
import qq_services as S
if C.PLATFORM_MODE:
    import qq_platform as platform

DATA_DIR = C.DATA_DIR
TOKEN_PATH = os.path.join(DATA_DIR, "token")
API_KEY_PATH = os.path.join(DATA_DIR, "zhipu_api_key")
MODEL_CHAIN_PATH = os.path.join(DATA_DIR, "model_chain.json")
MODEL_ROUTES_PATH = os.path.join(DATA_DIR, "model_routes.json")
GROUPS_PATH = os.path.join(DATA_DIR, "group_whitelist.json")
GROUP_MODES_PATH = os.path.join(DATA_DIR, "group_reply_modes.json")
PRIVATE_CONFIG_PATH = os.path.join(DATA_DIR, "private_config.json")
REPLY_CONFIG_PATH = os.path.join(DATA_DIR, "reply_config.json")
PERSONA_COLLECTION_PATH = os.path.join(DATA_DIR, "personas", "collection.json")
STYLE_PATH = os.path.join(DATA_DIR, "styles", "current_style.md")
MEMORY_STREAM_PATH = os.path.join(DATA_DIR, "memory_stream.jsonl")
KEYS_PATH = os.path.join(DATA_DIR, "api_keys.json")
STICKERS_PATH = os.path.join(DATA_DIR, "stickers.json")
STICKER_USES_PATH = os.path.join(DATA_DIR, "sticker_uses.json")
EVOLVED_PATH = os.path.join(DATA_DIR, "styles", "evolved.json")
PERSONA_ROUTES_PATH = os.path.join(DATA_DIR, "persona_routes.json")
MEMBER_PROFILES_PATH = os.path.join(DATA_DIR, "member_profiles.json")


def _mp_write(members):
    d = load_json_const(MEMBER_PROFILES_PATH, {})
    if not isinstance(d, dict):
        d = {}
    d["members"] = members
    write_const(MEMBER_PROFILES_PATH, json.dumps(d, ensure_ascii=False, indent=2))
STICKERS_ROOT = pathlib.Path(os.path.join(DATA_DIR, "stickers"))
WS_TOKEN_PATH = os.path.join(DATA_DIR, "ws_token")
UI_TOKEN_PATH = os.path.join(DATA_DIR, "ui_token")


def _app_icon_png():
    """返回应用图标 PNG 路径（只读定位，不创建、不复制任何文件）。
    定位顺序同 qq_app._asset_dir()：打包后 sys._MEIPASS（或 exe 目录）/assets/icon.png；
    源码运行时 C.SCRIPTS_DIR 上级/assets/icon.png；均缺失时回退 C.DATA_DIR/assets/app_icon.png；
    仍找不到返回空串。"""
    if getattr(sys, "frozen", False):
        base = getattr(sys, "_MEIPASS", None) or os.path.dirname(
            os.path.abspath(sys.executable))
        asset_dir = os.path.join(base, "assets")
    else:
        asset_dir = os.path.join(os.path.dirname(C.SCRIPTS_DIR), "assets")
    for p in (os.path.join(asset_dir, "icon.png"),
              os.path.join(C.DATA_DIR, "assets", "app_icon.png")):
        if os.path.isfile(p):
            return p
    return ""


def ui_token():
    """管理台访问令牌（统一委托给 qq_services.ensure_ui_token）。"""
    return S.ensure_ui_token()


# ---- 管理台安全辅助：密钥不回传页面（GET 打码）+ 请求体上限 ----

def _secret_set(v):
    """「已配置」判断：原值去掉首尾空白后非空。GET 只回布尔，不回原值。"""
    return bool(str(v or "").strip())


_URL_CRED_RE = re.compile(r"^([A-Za-z][A-Za-z0-9+.\-]*://)[^/@]*@")


def _mask_url_cred(u):
    """URL 打码：仅把 ://用户:密码@ 一段换成 //***@，其余原样；无凭据原样返回。"""
    return _URL_CRED_RE.sub(r"\1***@", str(u or ""), count=1)


def _voice_cfg_public(v):
    """语音配置的对外副本（GET /api/voice/meta、保存后的回包都用它）：
    三个 Key 只回 <键名>_set 布尔；接口地址打码；其余原样。"""
    d = dict(v or {})
    for k in ("zhipu_key", "sf_key", "custom_key"):
        d[k + "_set"] = _secret_set(d.get(k))
        d.pop(k, None)
    d["custom_base"] = _mask_url_cred(d.get("custom_base"))
    return d


def _sticker_pool_ok(pool):
    """表情包库名（用作子目录名）：禁路径分隔符/Windows 保留字符/控制字符/../
    首尾点空格与单独的点；汉字、字母、数字、空格、下划线、短横线、emoji 放行。"""
    p = str(pool or "")
    if not p or len(p) > 40 or p == "." or p.startswith("_"):
        return False
    if any(c in p for c in '/\\:*?"<>|'):
        return False
    if any(ord(c) < 32 or 0x7F <= ord(c) <= 0x9F for c in p):
        return False
    if ".." in p or p[0] in ". " or p[-1] in ". ":
        return False
    return True


# 请求体上限：现有合法请求体最大是表情包上传（8MB 图 → base64 约 10.7MB，
# 外加 JSON 包装），取其上、默认 64MB。超过直接 413。
_MAX_BODY_BYTES = 64 * 1024 * 1024


class _BodyError(Exception):
    """请求体非法（超大/坏 JSON/非对象）：由 do_POST 捕获转 _reply。"""

    def __init__(self, code, msg):
        super().__init__(msg)
        self.code = code
        self.msg = msg

DEFAULT_UI_PORT = 39765
DEFAULT_DAEMON_PORT = 39763
DEFAULT_AGENT_PORT = 39764

PORTS = {"daemon": DEFAULT_DAEMON_PORT, "agent": DEFAULT_AGENT_PORT}


def _agent_port():
    """agent 管理口实际端口：配置优先（自定义端口场景代理打错机的根因）。"""
    try:
        return int(C.load_app_config().get("agent_admin_port",
                                           PORTS["agent"]))
    except (TypeError, ValueError):
        return PORTS["agent"]


def _daemon_port():
    try:
        return int(C.load_app_config().get("daemon_port", PORTS["daemon"]))
    except (TypeError, ValueError):
        return PORTS["daemon"]

# 最近一次「启动机器人」任务的实时状态（内存态，UI 进程内）
# 必须 RLock：启动 worker 在 with _boot_lock 块内调 _boot_state_persist()
# （persist 自己也要拿锁）——普通 Lock 不可重入 → 启动一结束就自死锁且
# 永久持锁，power/status、runlog 全挂（0.1.15 状态页打不开的根因）
_boot_lock = threading.RLock()
_boot_state = {"running": False, "done": False, "failed": False,
               "started_at": 0.0, "final": "", "steps": []}

def _boot_state_persist():
    """把最近一次启动任务结果写盘——UI 重启后状态页仍能看到失败原因。"""
    try:
        with _boot_lock:
            data = {"failed": _boot_state["failed"], "final": _boot_state["final"],
                    "done": _boot_state["done"], "running": False,
                    "steps": _boot_state["steps"][-40:], "ts": time.time()}
        write_const(os.path.join(DATA_DIR, "boot_state.json"),
                    json.dumps(data, ensure_ascii=False))
    except Exception:
        pass


def _boot_state_resolve_if_recovered():
    """上次启动若因「账号未登录」失败、而此刻 WS 已连上（扫码完成后
    daemon 自动重连成功），把启动记录标记为已恢复——运行日志/状态页的
    「启动失败」红字不再残留吓人（历史过程行保留，仅终态改为已恢复）。"""
    with _boot_lock:
        if not _boot_state["failed"] or _boot_state["running"]:
            return
        if "未登录" not in str(_boot_state.get("final") or ""):
            return
        _boot_state["failed"] = False
        _boot_state["final"] = "已恢复：登录成功，组件全部在线（此前启动时的登录等待失败已解决）"
        _boot_state["steps"] = (_boot_state.get("steps") or [])[-40:] + [{
            "ts": time.time(), "component": "napcat",
            "ok": True, "message": "检测到 WS 已连接——账号登录成功，启动失败标记自动解除"}]
        _boot_state_persist()


def _boot_state_load():
    """UI 刚启动、内存态为空时，从盘上恢复最近一次启动结果。"""
    try:
        d = json.loads(read_const(os.path.join(DATA_DIR, "boot_state.json"), "{}"))
        if isinstance(d, dict) and d.get("final"):
            with _boot_lock:
                if not _boot_state["steps"] and not _boot_state["running"]:
                    _boot_state.update({"steps": d.get("steps") or [],
                                        "failed": bool(d.get("failed")),
                                        "done": bool(d.get("done")),
                                        "final": str(d.get("final"))[:200],
                                        "running": False})
    except Exception:
        pass


# NapCat 活性看门狗（UI 进程内运行：能调 power_off/on 做整机恢复而不自杀）
_wd_lock = threading.Lock()
_wd_state = {"events": [], "strikes": 0, "last_check": 0.0, "busy": False,
             "last_result": "", "last_comp": 0.0, "last_full": 0.0,
             "full_times": []}

# 最近一次「检查更新」结果（内存缓存；只在用户点检查或自动检查时刷新）
_update_lock = threading.Lock()
_update_cache = {}


def _wd_event(kind, detail):
    with _wd_lock:
        _wd_state["events"].insert(0, {"ts": time.time(), "kind": kind,
                                       "detail": str(detail)[:200]})
        del _wd_state["events"][20:]


def _wd_notify_owner(cfg, text):
    """尽力把看门狗事件私聊告知主人（daemon 可用才会成功，失败忽略）。"""
    owner = str(cfg.get("owner_qq") or "").strip()
    if not owner:
        return
    try:
        token = read_const(TOKEN_PATH)
        conn = http.client.HTTPConnection("127.0.0.1", _daemon_port(), timeout=8)
        body = json.dumps({"chat_type": "private", "chat_id": owner,
                           "texts": [text]}, ensure_ascii=False).encode("utf-8")
        conn.request("POST", "/send", body, {"Content-Type": "application/json",
                                             "X-QQBot-Token": token})
        conn.getresponse().read()
        conn.close()
    except Exception:
        pass


def _wd_recover(cfg, scope="components"):
    """自动恢复。scope:
      components = 只补启没在跑的本程序组件（绝不动 QQ/NapCat，避免反复登录触发风控）
      full       = 整机电源周期（NapCat+daemon+agent）——仅用于 WS 半死（TCP 在但不推事件）
    带冷却：components 5 分钟内不重复；full 15 分钟内不重复且每小时最多 3 次。
    """
    now = time.time()
    with _wd_lock:
        if _wd_state["busy"]:
            return "上一次恢复仍在进行"
        if scope == "full":
            if now - _wd_state.get("last_full", 0) < 900:
                return "整机恢复冷却中，跳过"
            recent = [t for t in _wd_state.get("full_times", []) if now - t < 3600]
            if len(recent) >= 3:
                _wd_state["last_result"] = "整机恢复过于频繁（1 小时 3 次），已暂停自动恢复，请人工检查"
                return _wd_state["last_result"]
        elif now - _wd_state.get("last_comp", 0) < 300:
            return "补启冷却中，跳过"
        _wd_state["busy"] = True
    try:
        if scope == "full":
            S.power_off(cfg, include_napcat=True)
            time.sleep(2)
            notes = S.power_on(cfg)
            ok = any(n.get("component") == "napcat" and n.get("ok") for n in notes)
            result = "WS 半死：已整机重启 NapCat 与组件" + ("（成功）" if ok else "（WS 未就绪，可能需扫码）")
            with _wd_lock:
                _wd_state["last_full"] = time.time()
                _wd_state["full_times"] = recent + [time.time()]
            _wd_notify_owner(cfg, "看门狗：" + result)
        else:
            parts = []
            if not S.port_open(_daemon_port()):
                parts.append(S.ensure_daemon(cfg))
            if not S.port_open(_agent_port()):
                parts.append(S.ensure_agent(cfg))
            result = "已补启组件（未动 QQ）：" + ("；".join(p for p in parts if p) or "无需补启")
            with _wd_lock:
                _wd_state["last_comp"] = time.time()
        _wd_event("recover", result)
        return result
    finally:
        with _wd_lock:
            _wd_state["busy"] = False


# 「调不到模型」的中文一句话与处置提示。与状态页红卡的 _mhCn/_mhHint 键一致
# 同义：页面文案在 JS 侧拼，私聊文案在 Python 侧拼，改一边记得对齐另一边。
_MH_CN = {
    "api_host_blocked": "模型服务的域名被解析到非公网地址（多半是代理的 TUN 模式）",
    "dns_failed": "模型服务域名解析失败",
    "auth": "模型服务鉴权失败或密钥无效、欠费",
    "rate_limit": "模型服务限流或并发超限",
    "network": "连接模型服务失败（网络异常）",
    "server": "模型服务端故障（5xx）",
    "model_chain_cooling": "模型链全部条目都在冷却",
    "budget": "单次调用预算耗尽",
    "other": "未知错误",
}
_MH_HINT = {
    "api_host_blocked": "多半是代理软件开了 TUN 模式（假 IP）：关掉 TUN 模式，或把模型服务的域名加进代理的 fake-ip 过滤名单",
    "dns_failed": "检查网络与 DNS",
    "auth": "到模型管理里检查密钥是否有效、是否欠费",
    "rate_limit": "等一会儿或降低并发",
    "network": "检查网络；如果是代理软件的 TUN 模式，关掉试试",
    "server": "模型服务端故障，稍等；可临时把模型链里别的条目排到前面",
    "model_chain_cooling": "全部条目都在冷却，稍等；可在模型管理里点「立即使用」",
    "budget": "服务端不稳时段超时的单条会被放弃，稍等自恢复；持续出现可在模型链设置里加大输出预算",
    "other": "到「运行日志」页看最近一次报错原文",
}

# 同一次故障只报一次的记忆（按 first_fail_ts 认故障；ok 恢复即清除）
_mh_alert_lock = threading.Lock()
_mh_alert_state = {"alerted_ts": None, "recovered": False}


def _wd_model_health(cfg):
    """巡检末尾追加的一步：agent 还调不调得到模型（2026-11-29 故障防复发——
    组件巡检只看「在不在跑、WS 通不通」，看不见「调不调得到模型」：域名被
    代理 TUN 模式解析成假 IP，收到 2519 条回 0 条，十几小时无人知晓）。

    health.ok 为假且 first_fail_ts 距今 ≥180 秒 → 私聊主人一次；同一次故障
    按 first_fail_ts 记忆只报一次，ok 恢复后清除，报过警的再补一声「已恢复」。
    只告警：不进 _wd_recover、不动 strikes——调不到模型是网络或密钥的问题，
    重启机器人没用，重启 NapCat 还可能再触发风控。
    agent 不可达（状态未知）时本轮不判定。"""
    r = proxy_get("agent", _agent_port(), "/admin/status",
                  read_const(TOKEN_PATH), timeout=4)
    if not r.get("ok"):
        return
    h = r.get("health") or {}
    notify = None
    with _mh_alert_lock:
        if h.get("ok"):
            if _mh_alert_state["alerted_ts"] is not None:
                notify = "recovered"
            _mh_alert_state["alerted_ts"] = None
            _mh_alert_state["recovered"] = False
        else:
            ff = h.get("first_fail_ts")
            try:
                ff = float(ff)
            except (TypeError, ValueError):
                return
            if time.time() - ff >= 180 and _mh_alert_state["alerted_ts"] != ff:
                _mh_alert_state["alerted_ts"] = ff
                _mh_alert_state["recovered"] = False
                notify = "fail"
    if notify == "fail":
        cat = str(h.get("category") or "other")
        _wd_notify_owner(
            cfg, "看门狗：机器人调不到模型（%s），收到消息也回不了。%s"
            % (_MH_CN.get(cat, _MH_CN["other"]), _MH_HINT.get(cat, _MH_HINT["other"])))
    elif notify == "recovered":
        _wd_notify_owner(cfg, "看门狗：机器人已恢复调用模型。")


def _wd_check_once():
    """单次健康检查。返回 (healthy, detail)。连续异常累计 strikes，达阈值动作。

    分级：只有 daemon 活着但动作通道没响应（WS 半死）才值得重启 QQ；
    daemon 不在跑/没连上，最多补启组件，绝不为此重启 NapCat。
    """
    cfg = C.load_app_config()
    if not cfg.get("watchdog_enabled"):
        return True, "disabled"
    with _boot_lock:
        if _boot_state["running"]:
            return True, "boot-in-progress"
    daemon_up = S.port_open(_daemon_port())
    napcat_up = S.port_open(6099)
    if not daemon_up and not napcat_up:
        with _wd_lock:  # 用户主动停止的全部组件：不算故障
            _wd_state["strikes"] = 0
        return True, "all-stopped"
    healthy, detail, scope = True, "", "components"
    if daemon_up:
        r = proxy_get("daemon", _daemon_port(), "/status",
                      read_const(TOKEN_PATH), timeout=4)
        if not r.get("ok"):
            healthy, detail = False, "daemon /status 异常"
        elif not r.get("ws_connected"):
            healthy, detail = False, "WS 未连接（daemon 会自动重连）"
        elif r.get("ws_alive") is False:  # 老版本 daemon 无此字段时不误报
            healthy, detail = False, "WS 半死（动作通道无响应）"
            scope = "full"
        if r.get("ws_connected"):
            _boot_state_resolve_if_recovered()
    else:
        healthy, detail = False, "daemon 未运行（NapCat 仍在线）"
    if healthy:
        with _wd_lock:
            _wd_state["last_check"] = time.time()
            _wd_state["strikes"] = 0
            _wd_state["last_result"] = "正常"
        # 组件全正常也要看「调不调得到模型」（2026-11-29 故障正是这种形态）
        _wd_model_health(cfg)
        return True, "ok"
    with _wd_lock:
        _wd_state["last_check"] = time.time()
        _wd_state["strikes"] += 1
        strikes = _wd_state["strikes"]
    _wd_event("alert", "第 %d 次探测异常：%s" % (strikes, detail))
    if strikes >= 2:
        mode = str(cfg.get("watchdog_mode") or "auto")
        if mode == "auto":
            result = _wd_recover(cfg, scope)
            with _wd_lock:
                _wd_state["strikes"] = 0
                _wd_state["last_result"] = result
            _wd_model_health(cfg)
            return False, result
        _wd_notify_owner(cfg, "看门狗：检测到机器人推送异常（%s）。当前为仅告警模式，请到控制台手动重启。" % detail)
        with _wd_lock:
            _wd_state["last_result"] = "告警：%s" % detail
    _wd_model_health(cfg)
    return healthy, detail


def _svc_out(line):
    """UI 服务进程的结构化日志（stdout 由启动方重定向到服务日志文件）。
    注意：qq_admin_ui 不 import qq_daemon（那边是 daemon 进程的东西）——
    _gsv_autostart 曾误调 daemon 的 out() → NameError 被双层 except 吞掉，
    自启动线程无声死亡（配置开着也从没真正拉起过引擎）。"""
    print("[%s] %s" % (time.strftime("%H:%M:%S"), line), flush=True)


def _gsv_autostart():
    """应用启动时可选拉起本地语音引擎（voice.gsv_autostart，默认关）。
    模型加载阻塞最多 2 分钟，独立线程不拖慢 UI 服务。"""
    time.sleep(8)
    try:
        import qq_tts as _T
        cfg = _T.voice_cfg()
        if not cfg.get("gsv_autostart"):
            return
        st = _T.gsv_status(cfg, ours=False)
        if st.get("running"):
            return
        _svc_out("GSV_AUTOSTART launching engine…")
        r = _T.gsv_start(cfg)
        _svc_out("GSV_AUTOSTART %s"
                 % ("ok" if r.get("ok") else "fail: %s" % r.get("error", "")))
    except Exception as e:
        try:
            _svc_out("GSV_AUTOSTART error %r" % e)
        except Exception:
            pass


def _watchdog_loop():
    while True:
        try:
            cfg = C.load_app_config()
            interval = int(cfg.get("watchdog_interval") or 120)
            interval = max(60, min(600, interval))
        except Exception:
            interval = 120
        time.sleep(interval)
        try:
            _wd_check_once()
        except Exception:
            pass


WEB_DIR = pathlib.Path(C.SCRIPTS_DIR).resolve().parent / "web"


def _web_file(rel_path):
    target = (WEB_DIR / rel_path).resolve()
    target.relative_to(WEB_DIR.resolve())
    return target.read_bytes()


def _tail_lines(path, n=250):
    """读日志文件尾部 n 行（忽略读取异常，返回字符串行列表）。"""
    p = pathlib.Path(path)
    try:
        with p.open("r", encoding="utf-8", errors="replace") as f:
            return [ln.rstrip("\n") for ln in f.readlines()[-n:] if ln.strip()]
    except OSError:
        return []


_LINE_TS = re.compile(r"^\[(?:\d{2}-\d{2} )?(\d{2}:\d{2}:\d{2})\]\s?")


def _split_ts(ln):
    """剥离日志行首 [HH:MM:SS] 时间戳（旧日志无前缀返回空串）。"""
    m = _LINE_TS.match(ln)
    return (m.group(1), ln[m.end():]) if m else ("", ln)


def _parse_daemon_line(ln):
    """daemon.log 单行 → 展示记录 dict；AGENT_* 前缀做轻量摘要。"""
    ts, ln = _split_ts(ln)
    if ln.startswith("AGENT_EVENT "):
        try:
            ev = json.loads(ln[len("AGENT_EVENT "):])
            if not ts:
                ts = time.strftime("%H:%M:%S", time.localtime(float(ev.get("ts", 0) or 0)))
            chat = ("群%s" % ev.get("chat_id")) if ev.get("chat_type") == "group" \
                else ("私聊%s" % ev.get("chat_id"))
            trig = ev.get("trigger_reason")
            tag = "触发:%s" % trig if ev.get("triggered") else "旁观"
            text = str(ev.get("text", ""))[:48]
            return {"src": "daemon", "level": "info" if ev.get("triggered") else "dim",
                    "ts": ts,
                    "text": "[%s] %s：%s（%s）" % (chat,
                                                  ev.get("sender_name", "?"), text, tag)}
        except ValueError:
            pass
        return {"src": "daemon", "level": "dim", "ts": ts, "text": ln}
    if ln.startswith("AGENT_LOG "):
        try:
            rec = json.loads(ln[len("AGENT_LOG "):])
            msg = str(rec.get("msg", ""))
            detail = str(rec.get("detail", ""))[:80]
            if msg == "ws_connected":
                return {"src": "daemon", "level": "ok", "ts": ts, "text": "WS 已连接：%s" % detail}
            if msg == "ws_disconnected":
                return {"src": "daemon", "level": "warn", "ts": ts, "text": "WS 断开（自动重连中）：%s" % detail}
            if msg == "login":
                return {"src": "daemon", "level": "ok", "ts": ts,
                        "text": "已登录：%s(%s)" % (rec.get("nickname", "?"), rec.get("user_id", "?"))}
            return {"src": "daemon", "level": "dim", "ts": ts, "text": msg + (" " + detail if detail else "")}
        except ValueError:
            pass
    if "Traceback" in ln:
        return {"src": "daemon", "level": "err", "ts": ts, "text": "异常堆栈（详见 daemon.log）"}
    return {"src": "daemon", "level": "dim", "ts": ts, "text": ln[:200]}


def _parse_agent_lines(lines):
    """agent.log 行列表 → 展示记录列表；Python 堆栈连续段折叠为一条。"""
    out, i, n = [], 0, len(lines)
    while i < n:
        ts, ln = _split_ts(lines[i])
        if ln.startswith("Traceback"):
            j = i + 1
            cause = ""
            while j < n and (lines[j].startswith("  ") or lines[j].startswith("\t")
                             or lines[j].startswith("File ")):
                if ": " in lines[j] and not lines[j].lstrip().startswith("File"):
                    cause = lines[j].strip()
                j += 1
            out.append({"src": "agent", "level": "err", "ts": ts,
                        "text": "异常：" + (cause or "堆栈见 agent.log")[:120]})
            i = j
            continue
        if ln.startswith("AGENT_DONE "):
            out.append({"src": "agent", "level": "ok", "ts": ts, "text": "回复完成 " + ln[11:140]})
        elif ln.startswith("AGENT_SKIP "):
            out.append({"src": "agent", "level": "dim", "ts": ts, "text": "静默跳过 " + ln[11:140]})
        elif ln.startswith("AGENT_READY "):
            out.append({"src": "agent", "level": "info", "ts": ts, "text": "大脑就绪 " + ln[12:140]})
        elif ln.startswith("AGENT_MODEL_FAIL"):
            out.append({"src": "agent", "level": "warn", "ts": ts, "text": "模型失败 " + ln[17:150]})
        elif ln.startswith("AGENT_VISION_FAIL"):
            out.append({"src": "agent", "level": "warn", "ts": ts, "text": "视觉失败 " + ln[18:150]})
        elif ln.startswith("AGENT_ERROR "):
            out.append({"src": "agent", "level": "err", "ts": ts, "text": "处理失败 " + ln[12:150]})
        elif ln.startswith("AGENT_EVOLVE "):
            out.append({"src": "agent", "level": "info", "ts": ts, "text": ln[:140]})
        elif ln.startswith("AGENT_LOOP_ERROR"):
            out.append({"src": "agent", "level": "err", "ts": ts, "text": ln[:140]})
        elif ln.startswith("AGENT_SHUTDOWN"):
            out.append({"src": "agent", "level": "warn", "ts": ts, "text": "大脑已停止"})
        else:
            out.append({"src": "agent", "level": "dim", "ts": ts, "text": ln[:140]})
        i += 1
    return out


_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def _parse_napcat_lines(lines):
    """NapCat 控制台输出 → 运行日志条目（去 ANSI 色码；保留密钥与二维码原文）。"""
    out = []
    for ln in lines:
        s = _ANSI_RE.sub("", ln).rstrip()
        if not s:
            continue
        m = re.match(r"^(?:\d{2}-\d{2} )?(\d{2}:\d{2}:\d{2})\s+\[(\w+)\]\s*(.*)$", s)
        if m:
            lvl = {"error": "err", "warn": "warn"}.get(m.group(2), "info")
            out.append({"src": "napcat", "level": lvl,
                        "ts": m.group(1), "text": m.group(3)[:400]})
        else:
            out.append({"src": "napcat", "level": "info", "ts": "",
                        "text": s[:400]})
    return out


def collect_runlog(src="all", tail=250):
    """聚合 daemon/agent/NapCat 日志与启动任务步骤 → 展示记录列表（正序）。"""
    items = []
    if src in ("all", "daemon"):
        items += [_parse_daemon_line(ln) for ln in
                  _tail_lines(os.path.join(C.logs_dir(), "daemon.log"), tail)]
    if src in ("all", "agent"):
        items += _parse_agent_lines(
            _tail_lines(os.path.join(C.logs_dir(), "agent.log"), tail))
    if src == "napcat":
        items += _parse_napcat_lines(_tail_lines(
            str(S.napcat_console_log()), tail))
    if src in ("all", "boot"):
        _boot_state_load()
        with _boot_lock:
            steps = list(_boot_state["steps"])
            meta = {"running": _boot_state["running"], "failed": _boot_state["failed"],
                    "final": _boot_state["final"]}
        for s in steps:
            items.append({"src": "boot", "level": "info",
                          "ts": time.strftime("%H:%M:%S", time.localtime(float(s.get("ts", 0) or 0))),
                          "text": "[%s] %s" % (s.get("component", "?"), s.get("message", ""))})
        if meta["final"]:
            items.append({"src": "boot", "level": "err" if meta["failed"] else "info",
                          "ts": time.strftime("%H:%M:%S"),
                          "text": "启动任务：%s" % meta["final"]})
    return items


def read_const(path, default=""):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.read()
    except OSError:
        return default


def load_json_const(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def write_const(path, text):
    """写模块级常量路径文件（本文件所有写入路径均为常量）。
    首次保存时父目录可能尚不存在（如 styles/ 在第一次存风格卡前不会建）
    → 先自建目录，否则 tmp.write_text 直接抛 FileNotFoundError，旧版表现为
    前端"保存失败：网络错误"；tmp 带进程号，避免固定名被杀软反复盯上。
    os.replace 可能撞上 agent/daemon 进程的瞬时读句柄（Windows 读句柄不共享
    删除权）→ PermissionError；重试若干次后就地写兜底，避免保存必现失败。"""
    p = pathlib.Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name("%s.ui.%d.tmp" % (p.name, os.getpid()))
    tmp.write_text(text, encoding="utf-8")
    for i in range(6):
        try:
            os.replace(str(tmp), str(p))
            return
        except PermissionError:
            time.sleep(0.05 * (i + 1))
    try:
        p.write_text(text, encoding="utf-8")
        tmp.unlink()
    except OSError:
        raise


# 按用途选模型（model_routes.json）：四条路由 reply/gate/judge/memo，
# null/缺键/文件不存在＝跟随主链；预算是每条路由 5–600 的秒数。
# caption（识图）不在这里——它就是「识图模型」那一格设置。
MODEL_ROUTE_NAMES = ("reply", "gate", "judge", "memo")
MODEL_ROUTE_BUDGET_DEFAULTS = {"reply": 200, "gate": 30, "judge": 30, "memo": 200}


def _model_routes_read():
    """读 model_routes.json 并规范化（与 agent 侧同一套回退规则）。"""
    d = load_json_const(MODEL_ROUTES_PATH, {})
    rin = d.get("routes") if isinstance(d, dict) and isinstance(d.get("routes"), dict) else {}
    routes = {}
    for k in MODEL_ROUTE_NAMES:
        v = rin.get(k)
        if isinstance(v, dict):
            m = str(v.get("model", "")).strip()
            kid = str(v.get("key", "")).strip()
            routes[k] = {"model": m, "key": kid} if m else None
        else:
            routes[k] = None
    bin_ = d.get("budget") if isinstance(d, dict) and isinstance(d.get("budget"), dict) else {}
    budget = {}
    for k in MODEL_ROUTE_NAMES:
        try:
            v = int(bin_.get(k))
        except (TypeError, ValueError):
            v = MODEL_ROUTE_BUDGET_DEFAULTS[k]
        budget[k] = max(5, min(600, v))
    return {"routes": routes, "budget": budget}


def _model_chain_entries():
    """模型链条目清单（下拉选项只来自这里）：[{model, key}]，链里写成字符串
    的条目 key 为空串；超过 8 条的截断与 agent 侧 _chain_candidates 一致。"""
    cfg = load_json_const(MODEL_CHAIN_PATH, {})
    models = cfg.get("models")
    if not isinstance(models, list):
        return []
    out = []
    for e in models[:8]:
        if isinstance(e, dict):
            m = str(e.get("model", "")).strip()
            kid = str(e.get("key", "")).strip()
        else:
            m, kid = str(e).strip(), ""
        if m:
            out.append({"model": m, "key": kid})
    return out


def _sticker_pool_items(data, pool):
    """取指定库条目；兼容旧版 {"items":[...]} 扁平结构（视为通用库）。"""
    if not isinstance(data, dict):
        return []
    if pool == "_global" and isinstance(data.get("items"), list) and "_global" not in data:
        return data["items"]
    entry = data.get(pool)
    if isinstance(entry, dict):
        return entry.get("items", [])
    return []


def _sticker_uses_all():
    """sticker_uses.json：{"<池>": {"<id>": 次数}}（agent 发送段写）。
    文件不存在 / 坏 JSON / 结构不对 → 当作空（{}）。"""
    d = load_json_const(STICKER_USES_PATH, {})
    return d if isinstance(d, dict) else {}


def _sticker_pool_next_id(data, pool):
    entry = data.get(pool) if isinstance(data, dict) else None
    if isinstance(entry, dict) and isinstance(entry.get("next_id"), int):
        return entry["next_id"]
    return 1


def _sticker_persona_pool_names():
    """人设库清单：personas/collection.json 顶层键里不以下划线开头的。
    表情包页的下拉与同步端的目标校验都只从这里来（两处同源，才不会再出现
    「下拉里有、后台不认」）。"""
    personas = load_json_const(PERSONA_COLLECTION_PATH, {})
    if not isinstance(personas, dict):
        return []
    return [str(n) for n in personas.keys() if not str(n).startswith("_")]


def _sniff_image_ext(raw):
    """按魔数识别图片扩展名（QQ 表情 URL 无扩展名）。"""
    if raw[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    if raw[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if raw[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return ".webp"
    if raw[:2] == b"BM":
        return ".bmp"
    return ""


def _assert_public_host(host, port):
    """字面量 + DNS 解析后逐地址复核公网（防内网/rebinding）。
    通过后返回 (host, ip)：ip 是校验时解析到的公网地址——连接必须钉住它，
    不能再按域名建连（按域名连会二次解析，DNS 重绑定可以钻校验与连接之间的空子）。"""
    import ipaddress
    import socket
    h = str(host or "").strip().rstrip(".").lower()
    if not h or h == "localhost" or h.endswith(".local") or h.endswith(".internal"):
        raise ValueError("blocked host: %r" % h)
    try:
        addr = ipaddress.ip_address(h)
        if not addr.is_global:
            raise ValueError("blocked non-global ip: %s" % h)
        return h, str(addr)
    except ValueError as e:
        if "blocked" in str(e):
            raise
    infos = socket.getaddrinfo(h, int(port), socket.AF_UNSPEC, socket.SOCK_STREAM)
    for info in infos:
        ip = info[4][0]
        if not ipaddress.ip_address(ip).is_global:
            raise ValueError("host %s 解析到非公网地址 %s" % (h, ip))
    return h, infos[0][4][0]


def _http_get_public(url, timeout, max_bytes=8 * 1024 * 1024):
    """下载公网 URL：仅 http/https；host 校验后用校验时拿到的那个 IP 直连
    （Host 头与 TLS server_hostname 仍用原域名；不跟随自动重定向，
    逐跳重新校验并重新钉住；https 走系统证书校验；明文 http 允许）。"""
    import ssl
    current = str(url)
    for _ in range(4):
        p = urllib.parse.urlsplit(current)
        if p.scheme not in ("http", "https"):
            raise ValueError("bad scheme")
        port = p.port or (443 if p.scheme == "https" else 80)
        host, ip = _assert_public_host(p.hostname, port)
        path = p.path or "/"
        if p.query:
            path += "?" + p.query
        # 钉住校验过的 IP 建连：https 先裸连再按原域名包 TLS（证书/SNI 用原域名），
        # 然后把 socket 交给 http.client（sock 已就位就不会再走 connect 二次解析）
        raw = socket.create_connection((ip, port), timeout=timeout)
        if p.scheme == "https":
            sock = ssl.create_default_context().wrap_socket(raw, server_hostname=host)
            conn = http.client.HTTPSConnection(host, port, timeout=timeout)
            conn.sock = sock
        else:
            conn = http.client.HTTPConnection(host, port, timeout=timeout)
            conn.sock = raw
        try:
            # Host 头与 http.client 自拼规则一致：默认端口（80/443）不带端口，
            # 非默认端口带 host:port（否则按 Host 找不到站点）
            host_hdr = host if port == (443 if p.scheme == "https" else 80) \
                else "%s:%d" % (host, port)
            conn.request("GET", path, headers={"User-Agent": "Mozilla/5.0 qq-bot",
                                               "Host": host_hdr})
            resp = conn.getresponse()
            if 300 <= resp.status < 400:
                loc = resp.headers.get("Location")
                resp.read()
                if not loc:
                    raise ValueError("redirect without location")
                current = urllib.parse.urljoin(current, loc)
                continue
            if resp.status != 200:
                raise ValueError("http_%d" % resp.status)
            return resp.read(max_bytes)
        finally:
            conn.close()
    raise ValueError("too many redirects")


def _sticker_thumb_bytes(pool, sid):
    """按 pool+id 读表情包缩略图文件（路径组件校验 + 归属 stickers 根目录）。
    返回 (content_type, bytes) 或抛 ValueError。"""
    data = load_json_const(STICKERS_PATH, {})
    entry = data.get(pool) if isinstance(data, dict) else None
    if not isinstance(entry, dict):
        raise ValueError("库不存在")
    name = ""
    for it in entry.get("items", []):
        if it.get("id") == sid:
            name = str(it.get("file", ""))
            break
    if not name:
        raise ValueError("条目不存在")
    import re as _re
    _BAD_SEG = _re.compile(r'[/:*?"<>|\x00]')
    parts = [q for q in name.replace("\\", "/").split("/") if q]
    if not parts or any(len(q) > 80 or _BAD_SEG.search(q) or q in (".", "..") for q in parts):
        raise ValueError("文件名非法")
    ext = os.path.splitext(parts[-1])[1].lower()
    ctype = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
             ".gif": "image/gif", ".webp": "image/webp", ".bmp": "image/bmp"}.get(ext)
    if not ctype:
        raise ValueError("非图片类型")
    root = os.path.realpath(str(STICKERS_ROOT))
    path = os.path.realpath(os.path.join(root, *parts))
    if not path.startswith(root + os.sep):
        raise ValueError("路径越界")
    raw = pathlib.Path(path).read_bytes()
    return ctype, raw


def _napcat_action(action, params, timeout_sec=25):
    """连 NapCat WS 调用一次 action 并等待 echo 响应（复用 daemon 的 WS 客户端）。"""
    import threading as _th
    import qq_daemon as QD
    token = read_const(WS_TOKEN_PATH)
    box = {}

    def cb(ev):
        if isinstance(ev, dict) and ev.get("echo") == "ui_sync":
            box["resp"] = ev

    ws = QD.WSClient("ws://127.0.0.1:%d" % C.load_app_config()["napcat_ws_port"],
                     token, on_event=cb)
    _th.Thread(target=ws.run_forever, daemon=True).start()
    try:
        deadline = time.time() + 10
        while not ws.connected and time.time() < deadline:
            time.sleep(0.3)
        if not ws.connected:
            raise RuntimeError("NapCat WS 未连接（机器人未启动？）")
        ws.send_text(json.dumps({"action": action, "params": params,
                                 "echo": "ui_sync"}, ensure_ascii=False))
        deadline = time.time() + timeout_sec
        while "resp" not in box and time.time() < deadline:
            time.sleep(0.3)
        if "resp" not in box:
            raise TimeoutError("NapCat 响应超时")
        return box["resp"]
    finally:
        ws.close()


def sync_qq_favorite_stickers(pool, count):
    """拉取当前登录 QQ 的收藏表情 URL 并下载入库（按 URL 去重）。"""
    import hashlib
    import qq_daemon as QD
    resp = _napcat_action("fetch_custom_face", {"count": int(count)})
    if resp.get("retcode") not in (0, 1):
        raise RuntimeError("fetch_custom_face 失败: %s" % resp.get("wording"))
    urls = resp.get("data") or []
    if not isinstance(urls, list):
        raise RuntimeError("返回结构异常")
    data = load_json_const(STICKERS_PATH, {})
    if not isinstance(data, dict):
        data = {}
    entry = data.get(pool)
    if not isinstance(entry, dict):
        entry = {"next_id": 1, "items": []}
        data[pool] = entry
    known_urls = {str(it.get("url", "")) for it in entry.get("items", [])}
    added, failed = 0, 0
    subdir = pathlib.Path(STICKERS_ROOT) if pool == "_global" \
        else pathlib.Path(STICKERS_ROOT) / pool
    subdir.mkdir(parents=True, exist_ok=True)
    for url in urls:
        url = str(url)
        if url in known_urls:
            continue
        try:
            raw = _http_get_public(url, timeout=15)
            ext = _sniff_image_ext(raw) or ".gif"
            name = "f_%s%s" % (hashlib.md5(url.encode()).hexdigest()[:12], ext)
            (subdir / name).write_bytes(raw)
            sid = int(entry.get("next_id", 1))
            entry["next_id"] = sid + 1
            entry["items"].append({
                "id": sid,
                "file": (name if pool == "_global" else pool + "/" + name),
                "pool": "" if pool == "_global" else pool,
                "tags": ["QQ收藏"], "desc": "QQ收藏表情", "uses": 0,
                "url": url, "added": int(time.time())})
            known_urls.add(url)
            added += 1
        except Exception:
            failed += 1
    write_const(STICKERS_PATH, json.dumps(data, ensure_ascii=False, indent=2))
    return added, failed, len(urls)


def stickers_sync_pools(src_pool, dst_pool):
    """把源库的表情复制到目标库（2026-12-02 用户裁决：同步=合并——已有的
    跳过，不删不覆盖）。返回 (copied, skipped, missing)；参数不合法抛
    ValueError（端点转 400）。
    - 校验：from 必须是 stickers.json 顶层的池；to 是 stickers.json 顶层的池、
      "_global"（不存在或为空时自动建，立刻落条目）、或人设库名（
      personas/collection.json 顶层键，与下拉同源 _sticker_persona_pool_names；
      没条目时按 upload 同结构自动建，但只在真的复制了至少一张才落条目——
      源库为空或文件全缺失时不留空壳库）；其它未知名字仍抛「目标库不存在」。
      "_settings" 不是池；from == to 拒绝；池名沿用 upload 的同一把尺
      （_sticker_pool_ok）。
    - 去重：目标池里已有「文件内容 sha256 相同」的条目 → skipped。
    - 复制：新文件落在目标池自己的落盘规则上（_global 在根目录、其余在
      <池名>/ 子目录；文件名照 upload 用 st_<uuid>，收藏池照 sync-qq 用
      内容寻名 f_<md5>）；新条目 id 取目标池 next_id 并自增，tags/desc 照抄，
      uses: 0，added=当前时间戳（与 upload 同格式）。写回用 write_const，
      重复同步第二次 copied 必为 0（幂等）。"""
    import hashlib
    src_pool = str(src_pool or "").strip()
    dst_pool = str(dst_pool or "").strip()
    if not src_pool or not dst_pool:
        raise ValueError("要指定源库和目标库")
    if src_pool == dst_pool:
        raise ValueError("源库和目标库不能相同")
    if src_pool == "_settings" or dst_pool == "_settings":
        raise ValueError("_settings 不是表情库")
    for p in (src_pool, dst_pool):
        if p != "_global" and not _sticker_pool_ok(p):
            raise ValueError("库名非法：不能用 / \\ : * ? \" < > | 和 ..")
    data = load_json_const(STICKERS_PATH, {})
    if not isinstance(data, dict):
        data = {}
    src_items = _sticker_pool_items(data, src_pool)
    if not isinstance(data.get(src_pool), dict) and not src_items:
        raise ValueError("源库不存在")
    dst_entry = data.get(dst_pool)
    persona_auto = False
    if dst_pool != "_global" and not isinstance(dst_entry, dict):
        if dst_pool in _sticker_persona_pool_names():
            # 没建过的人设库：按 upload 同结构自动建；空复制不落盘（见函数尾）
            persona_auto = True
        else:
            raise ValueError("目标库不存在")
    if not isinstance(dst_entry, dict):
        # 不存在或为空的 _global（含旧扁平结构）：自动建，旧 items 原样保留
        dst_entry = {"next_id": _sticker_pool_next_id(data, dst_pool),
                     "items": _sticker_pool_items(data, dst_pool)}
        if not persona_auto:
            data[dst_pool] = dst_entry
    root = pathlib.Path(STICKERS_ROOT)

    def _pool_file(it):
        rel = str(it.get("file", "") or "")
        if not rel:
            return None
        p = (root / rel).resolve()
        if not str(p).startswith(str(root.resolve()) + os.sep) or not p.is_file():
            return None
        return p

    def _digest(p):
        return hashlib.sha256(p.read_bytes()).hexdigest()

    dst_hashes = set()
    for it in dst_entry.get("items", []):
        if not isinstance(it, dict):
            continue
        fp = _pool_file(it)
        if fp is None:
            continue
        try:
            dst_hashes.add(_digest(fp))
        except OSError:
            continue
    copied = skipped = missing = 0
    for it in src_items:
        if not isinstance(it, dict):
            continue
        src_fp = _pool_file(it)
        if src_fp is None:
            missing += 1
            continue
        try:
            raw = src_fp.read_bytes()
        except OSError:
            missing += 1
            continue
        digest = hashlib.sha256(raw).hexdigest()
        if digest in dst_hashes:
            skipped += 1
            continue
        ext = src_fp.suffix.lower() or ".png"
        if dst_pool.startswith("fav_"):
            name = "f_%s%s" % (hashlib.md5(raw).hexdigest()[:12], ext)
        else:
            name = "st_%s%s" % (uuid.uuid4().hex[:12], ext)
        subdir = root if dst_pool == "_global" else root / dst_pool
        subdir.mkdir(parents=True, exist_ok=True)
        (subdir / name).write_bytes(raw)
        sid = int(dst_entry.get("next_id", 1) or 1)
        dst_entry["next_id"] = sid + 1
        dst_entry["items"].append({
            "id": sid,
            "file": (name if dst_pool == "_global" else dst_pool + "/" + name),
            "pool": "" if dst_pool == "_global" else dst_pool,
            # tags/desc 原样照抄：入库/编辑时已各自校验过（update 允许备注
            # 200 字、标签 15 个），同步是库间复制、不做入口截断——截断会把
            # 模型选表情依赖的备注悄悄改短
            "tags": [str(t) for t in (it.get("tags") or [])],
            "desc": str(it.get("desc", "") or ""),
            "uses": 0, "added": int(time.time())})
        dst_hashes.add(digest)
        copied += 1
    if persona_auto:
        if not copied:
            # 空复制（源库为空 / 文件全缺失）：不把空壳人设库写进
            # stickers.json——上面没动过 data，这里直接返回即逐字节不变
            return copied, skipped, missing
        data[dst_pool] = dst_entry
    write_const(STICKERS_PATH, json.dumps(data, ensure_ascii=False, indent=2))
    return copied, skipped, missing


def proxy_get(kind, port, path, token="", timeout=2.5):
    return _proxy_component(kind, port, "GET", path, None, token, timeout)


def proxy_post(kind, port, path, body, token="", timeout=30):
    return _proxy_component(kind, port, "POST", path, body, token, timeout)


def _proxy_component(kind, port, method, path, body, token, timeout):
    conn = http.client.HTTPConnection("127.0.0.1", int(port), timeout=min(timeout, 0.5))
    try:
        # Verify ownership on the same connection that will carry the control token.
        if not S.identify_service(conn, kind) or conn.sock is None:
            if S.port_open(port):
                return {"ok": False, "error_code": "port_conflict",
                        "error": f"端口 {port} 已被其他进程占用"}
            return {"ok": False,
                    "error": "机器人服务未启动：请到「状态」页点「启动机器人」后再试"}
        conn.sock.settimeout(timeout)
        headers = {"Accept": "application/json"}
        if token:
            headers["X-QQBot-Token"] = token
        if body is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(body).encode("utf-8")
        conn.request(method, path, body=body, headers=headers)
        return json.loads(conn.getresponse().read())
    except (OSError, http.client.HTTPException, ValueError) as error:
        return {"ok": False, "error": str(error)}
    finally:
        conn.close()


# ---- ZCode 沙箱来源跨域（设置键 ui_allow_sandbox_cors，默认开；跨域仍只放行沙箱来源）----
# 侧栏试验插件（qq-bot-sidebar-test）把管理台页面本身当插件页返回，页面脚本
# 要从 ZCode 沙箱来源跨域调本机管理台接口。开关开着且请求带 Origin 时按
# 「ZCode 插件沙箱来源」形态放行：scheme 恰为 zcode-sandbox、host 为
# plugin- 后面全是十六进制字符。其余来源（http/https/null/空/shell 壳/别的
# scheme）一律不放行。鉴权与该开关无关：带令牌的请求照旧必须过 _authed。
_SANDBOX_SCHEME = "zcode-sandbox://"
_SANDBOX_HEX = frozenset("0123456789abcdef")


class UiHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def _cors_origin(self):
        """开关开着且 Origin 属于 Antigravity MCP App / ZCode 插件沙箱来源 → 返回该 Origin。
        所有 /api/* 接口仍强制校验 128 位 X-UI-Token 请求头。"""
        if C.load_app_config().get("ui_allow_sandbox_cors") is not True:
            return None
        origin = str(self.headers.get("Origin") or "").strip()
        if not origin:
            return None
        low = origin.lower()
        if low == "null":
            return "null"
        if low.startswith(("vscode-webview://", "antigravity://", "antigravity-sandbox://",
                           "http://127.0.0.1:", "http://localhost:")):
            return origin
        if low.startswith("https://") and (low.endswith(".usercontent.goog") or ".antigravity." in low):
            return origin
        if origin.startswith(_SANDBOX_SCHEME):
            host = origin[len(_SANDBOX_SCHEME):].lower()
            if host.startswith("plugin-"):
                rest = host[len("plugin-"):]
                if rest and all(c in _SANDBOX_HEX for c in rest):
                    return origin
        return None

    def _cors_apply(self):
        """实际请求的响应出口（_reply / _reply_bytes / _html）统一走这里：
        条件满足才加两个跨域头，否则什么都不加（与从前逐字节一致）。"""
        origin = self._cors_origin()
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")

    def do_OPTIONS(self):
        # 跨域预检：只在开关开着且来源是 ZCode 插件沙箱时放行（204+四个头，
        # 不带 Allow-Credentials——鉴权走请求头令牌，不走 cookie）。
        # 预检不鉴权、不读请求体。其余情况与未知路径同款 404、零跨域头。
        origin = self._cors_origin()
        if not origin:
            return self._reply(404, {"ok": False, "error": "not found"})
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", origin)
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-UI-Token")
        self.send_header("Access-Control-Max-Age", "600")
        self.end_headers()

    def _reply(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        if C.PLATFORM_MODE:
            self.send_header("Cache-Control", "no-store")
        self._cors_apply()
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _reply_bytes(self, content_type, raw, cache_control="no-cache"):
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", cache_control)
        self._cors_apply()
        self.end_headers()
        self.wfile.write(raw)

    def _html(self, tk=""):
        if C.PLATFORM_MODE:
            if not platform.session_authed(self):
                return self._reply_bytes("text/html; charset=utf-8", platform.LOGIN_PAGE, "no-store")
            token = platform.CSRF_HEADER
        else:
            token = ui_token()
            token = token if tk.strip() == token else ""
        try:
            page = _web_file("index.html").decode("utf-8")
        except OSError:
            return self._reply(500, {"ok": False, "error": "web/index.html missing"})
        page = page.replace("__UITOKEN__", token).replace("__PLATFORM_MODE__", "1" if C.PLATFORM_MODE else "0")
        return self._reply_bytes("text/html; charset=utf-8", page.encode("utf-8"), "no-cache, no-store, must-revalidate")

    def _authed(self, u, q):
        """API 鉴权：X-UI-Token 头或 ?tk= 与令牌一致。页面本身始终可加载（锁定态）。"""
        if C.PLATFORM_MODE:
            return platform.browser_authed(self)
        want = ui_token().strip()
        # strip：粘贴的令牌/URL 参数可能带首尾空白（记事本复制常见），容错比对；
        # 恒时比较（compare_digest）：避免逐字符比对漏出计时侧信道
        got = (self.headers.get("X-UI-Token", "") or str(q.get("tk") or "")).strip()
        return hmac.compare_digest(got.encode("utf-8"), want.encode("utf-8"))

    def handle_one_request(self):
        # 兜底：任何 handler 异常都返回 JSON 而不是让连接挂断——
        # 否则前端只能显示无信息的「网络错误」，真实原因被埋没
        try:
            super().handle_one_request()
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
            pass  # 连接类异常：对方已断，无从回包
        except Exception as e:
            try:
                self._reply(500, {"ok": False, "error": "%r" % e})
            except Exception:
                pass
        else:
            return
        # 走到结尾一律关连接：请求没正常走完，连接可能已断或响应写了一半，
        # 若 close_connection 仍为 False，handle() 会在这条连接上继续读下一个
        # 请求——死连接上立刻再抛、再吞，线程无限空转（生产旧进程曾积
        # 160 个这类空转线程后对外停止响应）。
        self.close_connection = True

    def _body(self):
        """读 JSON 请求体：超上限 413、坏 JSON 400、非对象 400（原来静默当空对象）。
        由 do_POST 捕获 _BodyError 后统一回给页面。"""
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            n = 0
        if n <= 0:
            return {}
        if n > _MAX_BODY_BYTES:
            raise _BodyError(413, "请求体超过上限（%d MB）"
                             % (_MAX_BODY_BYTES // (1024 * 1024)))
        raw = self.rfile.read(n)
        try:
            obj = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise _BodyError(400, "请求体不是合法 JSON")
        if not isinstance(obj, dict):
            raise _BodyError(400, "请求体应为 JSON 对象")
        return obj

    def do_GET(self):
        u = urllib.parse.urlsplit(self.path)
        probe = S.service_probe(u.path, "ui")
        if probe is not None:
            return self._reply(200, probe)
        q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
        if u.path.startswith("/api/v1/tasks") or u.path == "/v1/messages":
            from qq_integrations.http import handle
            if handle(self):
                return
        if C.PLATFORM_MODE and u.path in {"/health/live", "/health/ready"}:
            live = u.path == "/health/live"
            ready = live or platform.status()["ok"]
            return self._reply(200 if ready else 503, {"ok": ready})
        if u.path == "/" or u.path == "/index.html":
            return self._html(str(q.get("tk") or ""))
        if u.path in ("/style.css", "/app.js"):
            ctype = "text/css; charset=utf-8" if u.path.endswith(".css") else "application/javascript; charset=utf-8"
            try:
                return self._reply_bytes(ctype, _web_file(u.path.lstrip("/")), cache_control="no-cache")
            except OSError:
                return self._reply(404, {"ok": False, "error": "not found"})
        if u.path == "/app-icon.png":
            p = _app_icon_png()
            if not p:
                return self._reply(404, {"ok": False, "error": "not found"})
            try:
                raw = pathlib.Path(p).read_bytes()
            except OSError:
                return self._reply(404, {"ok": False, "error": "not found"})
            return self._reply_bytes("image/png", raw, cache_control="no-store")
        if not self._authed(u, q):
            return self._reply(401, {"ok": False, "error": "unauthorized"})
        if C.PLATFORM_MODE and u.path == "/api/v1/platform/instance":
            daemon = proxy_get("daemon", _daemon_port(), "/status", read_const(TOKEN_PATH))
            protocol = snowluma_protocol_status(C.load_app_config(), daemon)
            return self._reply(200, {**platform.status(), "protocol": protocol})
        if C.PLATFORM_MODE and u.path == "/api/v1/platform/runtime":
            return self._reply(200, platform.runtime_status())
        if C.PLATFORM_MODE and u.path == "/api/v1/platform/tasks":
            from qq_integrations.tasks import Queue
            return self._reply(200, {"ok": True, "tasks": Queue().list()})
        if u.path == "/api/daemon-status":
            daemon = proxy_get("daemon", _daemon_port(), "/status", read_const(TOKEN_PATH))
            protocol = snowluma_protocol_status(C.load_app_config(), daemon)
            return self._reply(200, {**daemon, "protocol": protocol})
        if u.path == "/api/agent-status":
            r = proxy_get("agent", _agent_port(), "/admin/status",
                          read_const(TOKEN_PATH))
            return self._reply(200, r)
        if u.path == "/api/agent-queues":
            # 处理队列（agent 的 /admin/queues 只读透传；会话号已由 agent 打码）
            r = proxy_get("agent", _agent_port(), "/admin/queues",
                          read_const(TOKEN_PATH))
            return self._reply(200, r if r.get("ok") else
                               {"ok": False, "workers": 0, "busy": 0,
                                "sessions": []})
        if u.path == "/api/power/status":
            if C.PLATFORM_MODE:
                state = platform.status()
                return self._reply(200, {
                    "ok": True, "running": not state["ok"], "done": state["ok"],
                    "failed": False, "steps": [],
                    "final": ("机器人已启动" if state.get("desired_running") else "机器人已停止")
                    if state["ok"] else "机器人服务等待就绪",
                })
            _boot_state_load()
            with _boot_lock:
                snap = {"running": _boot_state["running"], "done": _boot_state["done"],
                        "failed": _boot_state["failed"], "final": _boot_state["final"],
                        "started_at": _boot_state["started_at"],
                        "steps": list(_boot_state["steps"])}
            return self._reply(200, {"ok": True, **snap})
        if u.path == "/api/group-modes":
            data = load_json_const(GROUP_MODES_PATH, {})
            modes = {str(k): v for k, v in data.items() if isinstance(v, dict)} \
                if isinstance(data, dict) else {}
            return self._reply(200, {"ok": True, "modes": modes})
        if u.path == "/api/keys":
            data = load_json_const(KEYS_PATH, {})
            keys = data.get("keys") if isinstance(data.get("keys"), list) else []
            primary = str(data.get("primary", "")).strip()
            # 一次性迁移：尚无备用 Key 且旧主 Key 文件存在 → 收编为 k1 并设主
            if not keys:
                legacy = ""
                try:
                    with open(os.path.join(C.DATA_DIR, "zhipu_api_key"),
                              "r", encoding="utf-8") as f:
                        legacy = f.read().strip()
                except OSError:
                    pass
                if legacy:
                    keys = [{"id": "k1", "label": "默认", "key": legacy}]
                    primary = "k1"
                    write_const(KEYS_PATH, json.dumps(
                        {"keys": keys, "primary": primary},
                        ensure_ascii=False, indent=2))
            out = []
            for e in keys:
                if isinstance(e, dict) and e.get("id"):
                    k = str(e.get("key", ""))
                    prov = str(e.get("provider") or "zhipu")
                    out.append({"id": e["id"], "label": str(e.get("label", "")),
                                "mask": (k[:6] + "…" + k[-4:]) if len(k) > 14 else "…",
                                "primary": e["id"] == primary,
                                "provider": prov,
                                "provider_label": C.API_PROVIDERS.get(
                                    prov, {}).get("label", "自定义 OpenAI 兼容"),
                                "base_url": str(e.get("base_url", ""))[:200]})
            providers = [{"id": pid, "label": info["label"]} for pid, info in C.API_PROVIDERS.items()]
            providers.append({"id": "custom", "label": "自定义 OpenAI 兼容"})
            return self._reply(200, {"ok": True, "keys": out, "providers": providers})
        if u.path == "/api/app-info":
            return self._reply(200, {
                "ok": True,
                "version": C.APP_VERSION,
                "data_dir": C.DATA_DIR,
                "python": sys.version.split()[0],
                "platform": sys.platform,
            })
        if u.path == "/api/runlog":
            src = q.get("src", "all")
            if src not in ("all", "daemon", "agent", "boot", "napcat"):
                src = "all"
            return self._reply(200, {"ok": True, "src": src,
                                     "lines": collect_runlog(src, tail=250)})
        if u.path == "/api/ctx-log":
            # 上下文注入日志（每条触发消息的完整 messages；排查"她怎么想出这话的"）
            import glob as _glob
            ctx_dir = os.path.join(DATA_DIR, "logs", "context")
            files = sorted(_glob.glob(os.path.join(ctx_dir, "ctx_*.jsonl")),
                           reverse=True)[:3]
            items = []
            for fp in files:
                try:
                    with open(fp, "r", encoding="utf-8") as f:
                        for ln in f.readlines()[-120:]:
                            try:
                                items.append(json.loads(ln))
                            except ValueError:
                                continue
                except OSError:
                    continue
            items = items[-120:]
            rc = load_json_const(REPLY_CONFIG_PATH, {})
            return self._reply(200, {"ok": True, "items": items,
                                     "enabled": rc.get("context_log_enabled", True)})
        if u.path == "/api/ctx-log-detail":
            # 单条上下文全文（?i=<ts>）
            import glob as _glob
            want_ts = str(q.get("i") or "")
            ctx_dir = os.path.join(DATA_DIR, "logs", "context")
            for fp in sorted(_glob.glob(os.path.join(ctx_dir, "ctx_*.jsonl")),
                             reverse=True)[:3]:
                try:
                    with open(fp, "r", encoding="utf-8") as f:
                        for ln in f:
                            try:
                                rec = json.loads(ln)
                            except ValueError:
                                continue
                            if str(rec.get("ts")) == want_ts:
                                return self._reply(200, {"ok": True, "rec": rec})
                except OSError:
                    continue
            return self._reply(200, {"ok": False, "error": "记录不存在或已滚动清理"})
        if u.path == "/api/config":
            from qq_ai_providers import PROVIDER_DEFAULT_CHAINS

            cfg = load_json_const(MODEL_CHAIN_PATH, {"models": [], "paused": False})
            return self._reply(200, {"ok": True, "models": cfg.get("models", []),
                                     "vision_model": cfg.get("vision_model", ""),
                                     "thinking": cfg.get("thinking", {}),
                                     "model_suggestions": PROVIDER_DEFAULT_CHAINS})
        if u.path == "/api/groups":
            data = load_json_const(GROUPS_PATH, {})
            # 生效状态以 daemon 实际在用的为准：/status 的 wl_state 与 ws_connected
            # 走同一条 proxy 路径。文件不存在时 daemon 回退启动参数（没给=所有群
            # 生效；给了=只在那几个群），页面不再按空文件硬编 allow_all/groups。
            # 老版本 daemon 没有 wl_groups/wl_allow_all 字段时不影响本接口。
            wl_state, wl_error = "", ""
            wl_groups, wl_allow_all = None, None
            st = proxy_get("daemon", _daemon_port(), "/status",
                           read_const(TOKEN_PATH))
            if st.get("ok"):
                wl_state = str(st.get("wl_state") or "")
                wl_error = str(st.get("wl_error") or "")[:200]
                if isinstance(st.get("wl_groups"), list):
                    wl_groups = [str(x) for x in st["wl_groups"]]
                if isinstance(st.get("wl_allow_all"), bool):
                    wl_allow_all = st["wl_allow_all"]
            if not os.path.isfile(GROUPS_PATH):
                if wl_state == "default_all":
                    data = {"enabled": True, "allow_all": True, "groups": []}
                elif wl_state == "default_groups":
                    data = {"enabled": True,
                            "allow_all": bool(wl_allow_all) if wl_allow_all is not None else False,
                            "groups": wl_groups if wl_groups is not None else []}
                # daemon 没跑或状态未知：维持读文件的默认（等价旧行为）
            return self._reply(200, {"ok": True,
                                     "enabled": bool(data.get("enabled", True)),
                                     "allow_all": bool(data.get("allow_all", False)),
                                     "groups": data.get("groups", []),
                                     "wl_state": wl_state, "wl_error": wl_error})
        if u.path == "/api/private-config":
            data = load_json_const(PRIVATE_CONFIG_PATH, {})
            return self._reply(200, {"ok": True,
                                     "enabled": bool(data.get("enabled", False)),
                                     "allow_all": bool(data.get("allow_all", True)),
                                     "qq_whitelist": data.get("qq_whitelist", []),
                                     "typing_enabled": bool(data.get("typing_enabled", False)),
                                     "typing_seconds": max(1, min(10, int(data.get("typing_seconds") or 2)))})
        if u.path == "/api/personas":
            data = load_json_const(PERSONA_COLLECTION_PATH, {})
            active = str(data.get("_active", ""))
            names = [k for k in data.keys() if not k.startswith("_")]
            return self._reply(200, {"ok": True, "active": active, "names": names,
                                     "global": str(data.get("_global", "")),
                                     "text": str(data.get(active, ""))})
        if u.path == "/api/personas/detail":
            data = load_json_const(PERSONA_COLLECTION_PATH, {})
            name = q.get("name", "")
            if not name or name.startswith("_") or name not in data:
                return self._reply(400, {"ok": False, "error": "人设不存在"})
            return self._reply(200, {"ok": True, "name": name, "text": str(data.get(name, ""))})
        if u.path == "/api/personas/migrate-cmd":
            import qq_persona_io as _PIO
            return self._reply(200, {"ok": True, "command": _PIO.migrate_command()})
        if u.path == "/api/evolved":
            data = load_json_const(EVOLVED_PATH, {})
            personas = load_json_const(PERSONA_COLLECTION_PATH, {})
            active = str(personas.get("_active", "")) if isinstance(personas, dict) else ""
            rows = []
            if isinstance(personas, dict):
                for name in personas.keys():
                    if str(name).startswith("_"):
                        continue
                    entry = data.get(name) if isinstance(data, dict) else None
                    notes = []
                    if isinstance(entry, dict):
                        for i, n in enumerate(entry.get("notes", [])):
                            # 读时兜底（qq_evolved.normalize）：旧 {ts,note} 条目
                            # 补 kind/status/score/uses/feedback 的缺省值
                            if not (isinstance(n, dict) and str(n.get("note", "")).strip()):
                                continue
                            e = qq_evolved.normalize(n, i)
                            notes.append({"note": e["note"], "kind": e["kind"],
                                          "status": e["status"], "score": e["score"],
                                          "uses": e["uses"], "evidence": e["evidence"],
                                          "pos": e["feedback"]["pos"],
                                          "neg": e["feedback"]["neg"]})
                    rows.append({"name": str(name), "active": name == active,
                                 "enabled": bool(entry.get("enabled", True)) if isinstance(entry, dict) else True,
                                 "notes": notes})
            cfg2 = C.load_app_config()
            try:
                maxn = max(30, min(300, int(cfg2.get("evolved_max_notes") or 30)))
            except (TypeError, ValueError):
                maxn = 30
            try:
                inj = max(4, min(40, int(cfg2.get("evolved_inject_notes") or 12)))
            except (TypeError, ValueError):
                inj = 12
            try:
                amax = max(20, min(100, int(cfg2.get("evolved_active_max") or 20)))
            except (TypeError, ValueError):
                amax = 20
            return self._reply(200, {"ok": True, "personas": rows,
                                     "max_notes": maxn,
                                     "inject_notes": inj,
                                     "feedback_enabled": bool(cfg2.get("evolve_feedback_enabled")),
                                     "active_max": amax})
        if u.path == "/api/file":
            kind = q.get("kind")
            if kind == "persona":
                data = load_json_const(PERSONA_COLLECTION_PATH, {})
                return self._reply(200, {"ok": True, "text": str(data.get(str(data.get("_active", "")), ""))})
            if kind == "style":
                return self._reply(200, {"ok": True, "text": read_const(STYLE_PATH)})
            return self._reply(400, {"ok": False, "error": "kind 必须是 persona|style"})
        if u.path == "/api/memory":
            items = []
            try:
                with open(MEMORY_STREAM_PATH, "r", encoding="utf-8") as f:
                    for i, ln in enumerate(f):
                        try:
                            r = json.loads(ln)
                        except ValueError:
                            continue
                        r = qq_memory.normalize(r, i)  # 旧条目补 kind/src/conf/hits/mid
                        r["idx"] = i  # 文件全局行号（编辑/删除定位用）
                        r["time"] = time.strftime(
                            "%m-%d %H:%M", time.localtime(r.get("ts", 0)))
                        items.append(r)
            except OSError:
                pass
            return self._reply(200, {"ok": True, "items": items[-100:]})
        if u.path == "/api/member-profiles":
            try:
                d = load_json_const(MEMBER_PROFILES_PATH, {})
            except Exception:
                d = {}
            members = d.get("members") if isinstance(d, dict) else {}
            rows = []
            for qq, m in (members or {}).items():
                if not isinstance(m, dict):
                    continue
                rows.append({"qq": str(qq), "name": str(m.get("name") or ""),
                             "note": str(m.get("note") or ""),
                             "groups": [str(g) for g in (m.get("groups") or [])],
                             "updated": int(m.get("updated") or 0)})
            rows.sort(key=lambda x: (-x["updated"], x["qq"]))
            return self._reply(200, {"ok": True, "members": rows})
        if u.path == "/api/plugins/market":
            try:
                import qq_plugins as _qp
                ml = _qp.market_list()
                if not ml.get("ok"):
                    return self._reply(200, ml)
                host = _qp.PluginHost()
                local = host.scan()  # {name: (manifest, dir, builtin)}
                for it in ml["plugins"]:
                    loc = local.get(it["name"])
                    it["installed"] = bool(loc)
                    it["builtin"] = bool(loc and loc[2])
                    if loc:
                        it["local_version"] = str((loc[0] or {}).get("version") or "")
                return self._reply(200, ml)
            except Exception as e:
                return self._reply(500, {"ok": False, "error": repr(e)})
        if u.path == "/api/plugins":
            import qq_plugins as _qp
            host = _qp.PluginHost()
            out = []
            for name, (mf, pdir, builtin) in sorted(host.scan().items()):
                mf = dict(mf) if isinstance(mf, dict) else {}
                st = host._state()
                en_map = st.get("enabled") if isinstance(st.get("enabled"), dict) else {}
                set_map = (st.get("settings") or {}).get(name) if isinstance(st.get("settings"), dict) else {}
                defaults = {s.get("key"): s.get("default")
                            for s in (mf.get("settings") or []) if isinstance(s, dict)}
                values = dict(defaults)
                if isinstance(set_map, dict):
                    values.update(set_map)
                out.append({"name": name, "title": str(mf.get("title") or name),
                            "category": str(mf.get("category") or "其他"),
                            "description": str(mf.get("description") or ""),
                            "version": str(mf.get("version") or ""),
                            "builtin": builtin,
                            "default_enabled": bool(mf.get("default_enabled", False)),
                            "enabled": host.enabled(name, bool(mf.get("default_enabled", False))),
                            "settings": mf.get("settings") or [],
                            "values": values,
                            "page": mf.get("page") or None,
                            "page_js": os.path.isfile(os.path.join(str(pdir), "page.js")),
                            # 消耗预估（可选）：manifest 声明 cost_estimate.route
                            # → 前端对启用插件调该 route 取 {"pct": 数字}
                            "cost_route": (mf.get("cost_estimate") or {}).get("route") or ""})
            return self._reply(200, {"ok": True, "plugins": out})
        if u.path == "/api/daily-summaries":
            # 分天存储的日报+热点历史（daily_summaries/<date>.json）
            sdir = pathlib.Path(DATA_DIR) / "daily_summaries"
            date = str(q.get("date") or "").strip()
            if date:
                p = sdir / (date[:10] + ".json")
                if not p.is_file():
                    return self._reply(404, {"ok": False, "error": "该日无记录"})
                try:
                    return self._reply(200, json.loads(
                        p.read_text(encoding="utf-8")))
                except (OSError, ValueError) as e:
                    return self._reply(200, {"ok": False, "error": str(e)[:120]})
            out = []
            if sdir.is_dir():
                for f in sorted(sdir.glob("*.json"), reverse=True):
                    try:
                        d = json.loads(f.read_text(encoding="utf-8"))
                        out.append({"date": d.get("date") or f.stem[:10],
                                    "report": str(d.get("report") or "")[:80],
                                    "hot": str(d.get("hot") or "")[:60],
                                    "stats": d.get("stats") or {}})
                    except (OSError, ValueError):
                        continue
            return self._reply(200, {"ok": True, "days": out[:90]})
        if u.path == "/api/plugins/pagejs":
            # 插件包自带页面脚本（随插件 zip 分发，更新插件即更新页面）；
            # 停用的插件不回脚本内容（与页面侧不注入同一道闸，双保险）
            import qq_plugins as _qp
            name = str(q.get("name") or "").strip()
            if not _qp._safe_name(name):
                return self._reply(400, {"ok": False, "error": "插件名非法"})
            host = _qp.PluginHost()
            for nm, (mf, pdir, _b) in host.scan().items():
                if nm == name:
                    mf = mf if isinstance(mf, dict) else {}
                    if not host.enabled(name, bool(mf.get("default_enabled", False))):
                        return self._reply(200, {"ok": True, "js": "",
                                                 "disabled": True})
                    pj = os.path.join(str(pdir), "page.js")
                    if os.path.isfile(pj):
                        try:
                            return self._reply(200, {"ok": True, "js":
                                pathlib.Path(pj).read_text(encoding="utf-8")[:200000]})
                        except OSError as e:
                            return self._reply(200, {"ok": False, "error": repr(e)})
                    return self._reply(200, {"ok": False, "error": "该插件不带 page.js"})
            return self._reply(404, {"ok": False, "error": "插件不存在"})
        if u.path == "/api/persona-routes":
            d = load_json_const(PERSONA_ROUTES_PATH, {})
            routes = (d.get("routes") or []) if isinstance(d, dict) else []
            return self._reply(200, {"ok": True,
                                     "routes": [r for r in routes if isinstance(r, dict)],
                                     "active": str(load_json_const(
                                         PERSONA_COLLECTION_PATH, {}).get("_active", ""))})
        if u.path == "/api/bili/status":
            try:
                import qq_bilibili as _qb
                import qq_plugins as _qp
                cfg0 = C.load_app_config()
                ph = _qp.PluginHost()
                def _ps(k, dv):
                    return ph.setting("bili_scroll", k, dv)
                return self._reply(200, {"ok": True,
                                         "uid": _qb.logged_in_uid(),
                                         "owner_uid": str(cfg0.get("owner_bilibili_uid") or ""),
                                         "brief": _qb.brief_load(),
                                         "share": {"share_enabled": bool(_ps("share_enabled", False)),
                                                   "share_bili_owner": bool(_ps("share_bili_owner", _ps("share_bili_dm", False))),
                                                   "share_bili_others": bool(_ps("share_bili_others", False)),
                                                   "share_bili_uids": str(_ps("share_bili_uids", "") or ""),
                                                   "share_qq_owner": bool(_ps("share_qq_owner", _ps("share_qq", False))),
                                                   "share_qq_others": bool(_ps("share_qq_others", False)),
                                                   "share_qq_users": str(_ps("share_qq_users", "") or ""),
                                                   "share_qq_group": bool(_ps("share_qq_group", False)),
                                                   "share_qq_groups": str(_ps("share_qq_groups", "") or "")}})
            except Exception as e:
                return self._reply(500, {"ok": False, "error": repr(e)})
        if u.path == "/api/chatimport/status":
            # 聊天记录隔离库状态（qq/wx 两源共用端点；会话仅存 DATA_DIR）
            import qq_chatimport as _CI
            src = q.get("source", "qq")
            return self._reply(200, {"ok": True, "source": src,
                                     "label": _CI.SOURCES.get(src, {}).get("label", ""),
                                     "hint": _CI.SOURCES.get(src, {}).get("hint", ""),
                                     "probe": _CI.probe(src),
                                     "sessions": _CI.sessions(src)})
        if u.path == "/api/bili/qr":
            p = pathlib.Path(os.path.join(C.DATA_DIR, "bilibili_qr.png"))
            if p.exists():
                return self._reply_bytes("image/png", p.read_bytes())
            return self._reply(404, {"ok": False, "error": "二维码不存在"})
        if u.path == "/api/stickers/thumb":
            try:
                ctype, raw = _sticker_thumb_bytes(q.get("pool", "_global"),
                                                  int(q.get("id", "0")))
                return self._reply_bytes(ctype, raw)
            except Exception as e:
                body = json.dumps({"ok": False, "error": repr(e)}).encode("utf-8")
                return self._reply_bytes("application/json", body)
        if u.path == "/api/stickers":
            pool = q.get("pool", "_global")
            data = load_json_const(STICKERS_PATH, {})
            items = _sticker_pool_items(data, pool)
            # 用过次数（读时叠加，不改 stickers.json）：stickers.json 里的
            # uses ＋ sticker_uses.json 里 池→id 的计数（agent 发送段写）
            pool_uses = _sticker_uses_all().get(pool)
            if not isinstance(pool_uses, dict):
                pool_uses = {}
            for it in items:
                if not isinstance(it, dict):
                    continue
                try:
                    it["uses"] = int(it.get("uses", 0) or 0) \
                        + int(pool_uses.get(str(it.get("id")), 0))
                except (TypeError, ValueError):
                    pass
            bot_qq = str(C.load_app_config().get("bot_qq") or "").strip()
            fav_pool = ("fav_" + bot_qq) if bot_qq else ""
            fav_present = bool(fav_pool) and isinstance(data.get(fav_pool), dict) \
                and data[fav_pool].get("items")
            pools = [{"id": "_global", "label": "通用库"}]
            for n in _sticker_persona_pool_names():
                pools.append({"id": n, "label": "%s（人设库）" % n})
            if fav_present:
                pools.append({"id": fav_pool,
                              "label": "%s的收藏表情（QQ收藏）" % bot_qq, "fav": True})
            settings = data.get("_settings") if isinstance(data.get("_settings"), dict) else {}
            return self._reply(200, {"ok": True, "pool": pool, "items": items,
                                     "pools": pools, "fav_pool": fav_pool if fav_present else "",
                                     "fav_enabled": bool(settings.get("fav_enabled", True)),
                                     "bot_qq": bot_qq})
        if u.path == "/api/app-config":
            cfg = C.load_app_config()
            # 密钥不回传页面（状态页每 10 秒拉一次，原值不该进 DOM）：
            # GitHub 令牌只回「是否已配置」；出站代理可能带账号密码 → 打码
            raw_token = str(cfg.pop("update_token", "") or "")
            cfg["update_token_set"] = _secret_set(raw_token)
            cfg["api_proxy"] = _mask_url_cred(cfg.get("api_proxy"))
            cfg["autostart_with_windows"] = S.autostart_enabled()
            cfg["zcode_installed"] = C.zcode_installed()
            return self._reply(200, {"ok": True, **cfg})
        if u.path == "/api/apikey-status":
            key = read_const(API_KEY_PATH)
            mask = (key[:6] + "..." + key[-4:]) if len(key) >= 12 else ("已设置" if key else "")
            return self._reply(200, {"ok": True, "set": bool(key), "mask": mask})
        if u.path == "/api/autostart":
            return self._reply(200, {"ok": True, "enabled": S.autostart_enabled()})
        if u.path == "/api/cache/stats":
            return self._reply(200, S.cache_stats())
        if u.path == "/api/task/status":
            tid = str(q.get("id") or "")
            with _TASKS_LOCK:
                t = _TASKS.get(tid)
                t = dict(t) if t else None
            if not t:
                return self._reply(404, {"ok": False, "error": "任务不存在"})
            return self._reply(200, t)
        if u.path == "/api/voice/meta":
            # 语音回复元数据：供应商（含计费说明）+ 预设音色表 + 本地引擎状态
            # config 里的 Key 不回原值（*_set 布尔），接口地址打码（_voice_cfg_public）
            import qq_tts as _T
            import qq_gsv_ft as _F
            return self._reply(200, {
                "ok": True,
                "providers": {k: {"label": v["label"], "billing": v["billing"]}
                              for k, v in _T.PROVIDERS.items()},
                "edge_voices": _T.EDGE_VOICES,
                "zhipu_voices": _T.ZHIPU_VOICES,
                "sf_models": _T.SF_MODELS,
                "sf_voices": _T.SF_VOICES,
                "config": _voice_cfg_public(_T.voice_cfg()),
                "gsv": _T.gsv_status(_T.voice_cfg()),
                "gsv_voices": _T.gsv_voice_list(),
                "gsv_ft_models": [{"id": str(mid), "name": str(m.get("name") or mid)}
                                  for mid, m in (_F.load_index() or {}).items()],
            })
        if u.path == "/api/lark/meta":
            # 飞书互通：配置 + SDK 可用性
            import qq_lark as _L
            c = _L.cfg()
            c = dict(c)
            c.pop("app_secret", None)
            return self._reply(200, {"ok": True, "config": c,
                                     "sdk": _L.sdk_available()})
        if u.path == "/api/lark/chats":
            # 拉取机器人所在的飞书群（设置页下拉）
            import qq_lark as _L
            try:
                return self._reply(200, {"ok": True, "chats": _L.list_chats()})
            except Exception as e:
                return self._reply(200, {"ok": False, "error": str(e)[:200]})
        if u.path == "/api/usage":
            usage_path = pathlib.Path(os.path.join(DATA_DIR, "usage_log.jsonl"))
            now = time.time()
            bounds = {"d30": now - 30 * 86400, "d7": now - 7 * 86400}
            today_start = time.mktime(time.strptime(
                time.strftime("%Y-%m-%d"), "%Y-%m-%d"))
            totals = {"total_tokens": 0, "total_calls": 0,
                      "d30_tokens": 0, "d30_calls": 0,
                      "d7_tokens": 0, "d7_calls": 0,
                      "today_tokens": 0, "today_calls": 0}
            daily = {}
            hourly = {}
            by_model = {}
            by_route = {}
            try:
                for ln in usage_path.read_text(encoding="utf-8").splitlines():
                    try:
                        r = json.loads(ln)
                    except ValueError:
                        continue
                    ts = float(r.get("ts", 0) or 0)
                    mt = int(r.get("total_tokens", 0) or 0)
                    mp = int(r.get("prompt_tokens", 0) or 0)
                    mc = int(r.get("completion_tokens", 0) or 0)
                    model = str(r.get("model", "?"))
                    totals["total_tokens"] += mt
                    totals["total_calls"] += 1
                    if ts >= bounds["d30"]:
                        totals["d30_tokens"] += mt
                        totals["d30_calls"] += 1
                        day = time.strftime("%Y-%m-%d", time.localtime(ts))
                        de = daily.setdefault(day, {"date": day, "tokens": 0, "calls": 0})
                        de["tokens"] += mt
                        de["calls"] += 1
                    if ts >= bounds["d7"]:
                        totals["d7_tokens"] += mt
                        totals["d7_calls"] += 1
                    if ts >= today_start:
                        totals["today_tokens"] += mt
                        totals["today_calls"] += 1
                        hour = time.strftime("%H:00", time.localtime(ts))
                        he = hourly.setdefault(hour, {"hour": hour, "tokens": 0, "calls": 0})
                        he["tokens"] += mt
                        he["calls"] += 1
                    e = by_model.setdefault(model, {"model": model, "calls": 0,
                                                    "prompt": 0, "completion": 0,
                                                    "total": 0, "_last": 0})
                    e["calls"] += 1
                    e["prompt"] += mp
                    e["completion"] += mc
                    e["total"] += mt
                    e["_last"] = max(e["_last"], ts)
                    # 按用途聚合：route 缺字段或为空的旧记录归「未标注」
                    rt = str(r.get("route") or "").strip() or "未标注"
                    er = by_route.setdefault(rt, {"route": rt, "calls": 0,
                                                  "prompt": 0, "completion": 0,
                                                  "total": 0})
                    er["calls"] += 1
                    er["prompt"] += mp
                    er["completion"] += mc
                    er["total"] += mt
            except OSError:
                pass
            rows = []
            for e in sorted(by_model.values(), key=lambda x: -x["total"]):
                rows.append({"model": e["model"], "calls": e["calls"],
                             "prompt": e["prompt"], "completion": e["completion"],
                             "total": e["total"],
                             "last": time.strftime("%m-%d %H:%M",
                                                   time.localtime(e["_last"])) if e["_last"] else "-"})
            route_rows = [{"route": e["route"], "calls": e["calls"],
                           "prompt": e["prompt"], "completion": e["completion"],
                           "total": e["total"]}
                          for e in sorted(by_route.values(), key=lambda x: -x["total"])]
            # 近30天逐日序列（无数据日补零，供趋势曲线）
            daily_rows = []
            for i in range(29, -1, -1):
                day = time.strftime("%Y-%m-%d", time.localtime(now - i * 86400))
                de = daily.get(day, {"date": day, "tokens": 0, "calls": 0})
                daily_rows.append({"date": day, "tokens": de["tokens"], "calls": de["calls"]})
            now_hour = int(time.strftime("%H", time.localtime(now)))
            hourly_rows = []
            for h in range(0, now_hour + 1):
                key = "%02d:00" % h
                he = hourly.get(key, {"hour": key, "tokens": 0, "calls": 0})
                hourly_rows.append({"label": key, "tokens": he["tokens"], "calls": he["calls"]})
            return self._reply(200, {"ok": True, **totals, "by_model": rows,
                                     "by_route": route_rows,
                                     "daily": daily_rows, "hourly": hourly_rows})
        if u.path == "/api/reply-config":
            data = load_json_const(REPLY_CONFIG_PATH, {})
            try:
                _vp = min(1.0, max(0.0, float(data.get("vision_prob", 0.3))))
            except (TypeError, ValueError):
                _vp = 0.3
            # 表情包使用频率（缺键/坏值 → 默认 0.3）
            try:
                _srp = min(1.0, max(0.0, float(data.get("sticker_rate_prob", 0.3))))
            except (TypeError, ValueError):
                _srp = 0.3
            # 每库最多注入张数（缺键/坏值/布尔 → 0＝不限；钳 0–200）
            _smc_raw = data.get("sticker_menu_cap", 0)
            try:
                _smc = 0 if isinstance(_smc_raw, bool) \
                    else min(200, max(0, int(_smc_raw)))
            except (TypeError, ValueError):
                _smc = 0
            # 取图限频上限（用户可设）：缺键/坏值 → 默认（0 = 该项不限）
            try:
                _rif_m = max(0, min(1000, int(data.get("risk_limit_image_fetch_per_min", 10))))
            except (TypeError, ValueError):
                _rif_m = 10
            try:
                _rif_d = max(0, min(100000, int(data.get("risk_limit_image_fetch_per_day", 150))))
            except (TypeError, ValueError):
                _rif_d = 150
            # 等到了就接上后续内容（2026-12-03）：开关只有明确 False 才算关
            # （与 daemon/agent 同一口径）；等待窗口秒数缺键/坏值 → 60，钳 10–600
            try:
                _wfw = max(10, min(600, int(data.get("wait_follow_window_sec", 60))))
            except (TypeError, ValueError):
                _wfw = 60
            return self._reply(200, {"ok": True,
                                     "reply_mode": data.get("reply_mode", "standard"),
                                     "keywords": data.get("keywords", []),
                                     "chat_probability": data.get("chat_probability", 0.15),
                                     "chat_interesting": data.get("chat_interesting", True),
                                     "chat_min_interval_sec": data.get("chat_min_interval_sec", 45),
                                     "vision_enabled": data.get("vision_enabled", False),
                                     "vision_mode": str(data.get("vision_mode") or "all")[:8],
                                     "vision_prob": _vp,
                                     "chat_max_len": data.get("chat_max_len", 80),
                                     "risk_limit_image_fetch": data.get("risk_limit_image_fetch", True),
                                     "risk_limit_image_fetch_per_min": _rif_m,
                                     "risk_limit_image_fetch_per_day": _rif_d,
                                     "risk_proactive_downscale": data.get("risk_proactive_downscale", False),
                                     "risk_human_pace": data.get("risk_human_pace", True),
                                     "chat_anti_interrupt": data.get("chat_anti_interrupt", True),
                                     "web_search_enabled": data.get("web_search_enabled", False),
                                     "reaction_enabled": data.get("reaction_enabled", True),
                                     "reaction_emojis": data.get("reaction_emojis") or list(C.REACT_EMOJI_IDS),
                                     "sticker_rate_enabled": data.get("sticker_rate_enabled", False),
                                     "sticker_rate_prob": _srp,
                                     "sticker_menu_cap": _smc,
                                     "abuse_guard_enabled": data.get("abuse_guard_enabled", True),
                                     "task_bridge_enabled": data.get("task_bridge_enabled", True),
                                     "remote_control_enabled": data.get("remote_control_enabled", True),
                                     "draw_enabled": data.get("draw_enabled", True),
                                     "daily_review_enabled": data.get("daily_review_enabled", True),
                                     "econ_enabled": data.get("econ_enabled", False),
                                     "econ_manual": bool(data.get("econ_manual", False)),
                                     "econ_start": data.get("econ_start", "14:00"),
                                     "econ_end": data.get("econ_end", "18:00"),
                                     "econ_days": data.get("econ_days", [0, 1, 2, 3, 4]),
                                     "econ_active": C.econ_active(data),
                                     "proactive_groups_enabled": data.get("proactive_groups_enabled", False),
                                     "proactive_private_enabled": data.get("proactive_private_enabled", False),
                                     "proactive_groups_probability": data.get("proactive_groups_probability",
                                                                               data.get("proactive_probability", 0.1)),
                                     "proactive_private_probability": data.get("proactive_private_probability",
                                                                                data.get("proactive_probability", 0.1)),
                                     "proactive_groups_min_interval_sec": data.get("proactive_groups_min_interval_sec",
                                                                                   data.get("proactive_min_interval_sec", 1800)),
                                     "proactive_private_min_interval_sec": data.get("proactive_private_min_interval_sec",
                                                                                    data.get("proactive_min_interval_sec", 1800)),
                                     "proactive_groups_silent_start": data.get("proactive_groups_silent_start", "22:00"),
                                     "proactive_groups_silent_end": data.get("proactive_groups_silent_end", "08:00"),
                                     "proactive_hourly_cap": data.get("proactive_hourly_cap", 2),
                                     "nudge_enabled": bool(data.get("nudge_enabled", True)),
                                     "nudge_group_enabled": bool(data.get("nudge_group_enabled", False)),
                                     "nudge_delay_min_sec": data.get("nudge_delay_min_sec", 150),
                                     "nudge_delay_max_sec": data.get("nudge_delay_max_sec", 300),
                                     "nudge_max_strikes": data.get("nudge_max_strikes", 2),
                                     "env_pulse_enabled": bool(data.get("env_pulse_enabled", False)),
                                     "member_profiles_enabled": bool(data.get("member_profiles_enabled", False)),
                                     "bili_scroll_enabled": bool(data.get("bili_scroll_enabled", False)),
                                     "bili_share_enabled": bool(data.get("bili_share_enabled", False)),
                                     "bili_scroll_window_min": data.get("bili_scroll_window_min", 180),
                                     "bili_scroll_keywords": str(data.get("bili_scroll_keywords", "")),
                                     "lean_ctx_enabled": data.get("lean_ctx_enabled", True),
                                     "dyn_ctx_enabled": data.get("dyn_ctx_enabled", True),
                                     # 按话题挑记忆（WP-12）：没写过的键（或值非法）
                                     # 按 recent 显示＝从前的做法
                                     "memory_recall": (str(data.get("memory_recall") or "")
                                                       if str(data.get("memory_recall") or "")
                                                       in ("recent", "keyword") else "recent"),
                                     # 上下文日志的开关：设置页「隐私与数据」卡要显示当前状态
                                     # （写入仍走 /api/ctx-log-toggle，运行日志页那个开关是同一个）
                                     "context_log_enabled": bool(data.get("context_log_enabled", True)),
                                     # 对话架构 v2：没在配置里写过的键取 agent 的默认值，页面显示的
                                     # 就是实际生效的
                                     "prompt_v2": bool(data.get("prompt_v2", C.ARCH_V2_DEFAULTS["prompt_v2"])),
                                     "reply_v2": bool(data.get("reply_v2", C.ARCH_V2_DEFAULTS["reply_v2"])),
                                     "reply_json": bool(data.get("reply_json", C.ARCH_V2_DEFAULTS["reply_json"])),
                                     "vision_caption": bool(data.get("vision_caption",
                                                                      C.ARCH_V2_DEFAULTS["vision_caption"])),
                                     "vision_caption_model": str(data.get("vision_caption_model")
                                                                 or C.ARCH_V2_DEFAULTS["vision_caption_model"]),
                                     "vision_caption_daily_cap": data.get(
                                         "vision_caption_daily_cap",
                                         C.ARCH_V2_DEFAULTS["vision_caption_daily_cap"]),
                                     # 会改变机器人表现的几项：没写过的键取默认值（=从前的做法，
                                     # 「直接@必须回应」除外）
                                     "direct_must_reply": bool(data.get(
                                         "direct_must_reply", C.ARCH_V2_DEFAULTS["direct_must_reply"])),
                                     "len_follow_group": bool(data.get(
                                         "len_follow_group", C.ARCH_V2_DEFAULTS["len_follow_group"])),
                                     "react_only": bool(data.get("react_only", C.ARCH_V2_DEFAULTS["react_only"])),
                                     "proactive_mode": (str(data.get("proactive_mode") or "")
                                                        if str(data.get("proactive_mode") or "")
                                                        in C.ARCH_V2_MODES["proactive_mode"]
                                                        else C.ARCH_V2_DEFAULTS["proactive_mode"]),
                                     "nudge_mode": (str(data.get("nudge_mode") or "")
                                                    if str(data.get("nudge_mode") or "")
                                                    in C.ARCH_V2_MODES["nudge_mode"]
                                                    else C.ARCH_V2_DEFAULTS["nudge_mode"]),
                                     "hist_lines": data.get("hist_lines", C.ARCH_V2_DEFAULTS["hist_lines"]),
                                     "hist_budget_chars": data.get(
                                         "hist_budget_chars", C.ARCH_V2_DEFAULTS["hist_budget_chars"]),
                                     "wait_gate_enabled": data.get("wait_gate_enabled", True),
                                     "burst_merge_enabled": data.get("burst_merge_enabled", True),
                                     "text_img_merge_enabled": data.get("text_img_merge_enabled", True),
                                     "wait_follow_enabled": data.get("wait_follow_enabled") is not False,
                                     "wait_follow_window_sec": _wfw,
                                     "botloop_guard_enabled": data.get("botloop_guard_enabled", True),
                                     "botloop_cooldown_min": data.get("botloop_cooldown_min", 60),
                                     "botloop_quiet_mode": data.get("botloop_quiet_mode", False),
                                     "botloop_quiet_minutes": data.get("botloop_quiet_minutes", 15),
                                     "botloop_verdict_intent": data.get("botloop_verdict_intent", False),
                                     # 统一工具循环（WP-07 A2a，2026-12-03 裁决默认开）：
                                     # 读不到、坏值按默认＝开，只有布尔 false 才算关
                                     # （与机器人侧 _tool_loop_on 一致）
                                     "tool_loop_enabled": data.get("tool_loop_enabled") is not False,
                                     # 复述确认（默认关）：不是布尔 true 的一律当关
                                     "tool_confirm_write": data.get("tool_confirm_write") is True,
                                     # D 批两个工具开关（默认关）：读取容错，
                                     # 不是布尔 true 的一律当关
                                     "tool_web_fetch_enabled": data.get("tool_web_fetch_enabled") is True,
                                     "tool_cross_chat_search": data.get("tool_cross_chat_search") is True,
                                     "tool_group_files_enabled": data.get("tool_group_files_enabled") is True,
                                     # 精简清单（lazydoc）：读取容错，
                                     # 不是布尔 true 的一律当关
                                     "tool_doc_lazy": data.get("tool_doc_lazy") is True,
                                     # 主人自然语言指令（C2b）：读取容错，不是布尔 true 的一律当关
                                     "owner_intent_enabled": data.get("owner_intent_enabled") is True,
                                     "proactive_private_silent_start": data.get("proactive_private_silent_start", "22:00"),
                                     "proactive_private_silent_end": data.get("proactive_private_silent_end", "08:00"),
                                     "token_limit_enabled": data.get("token_limit_enabled", False),
                                     "token_limit_hours": data.get("token_limit_hours", 1),
                                     "token_limit_max": data.get("token_limit_max", 100000)})
        if u.path == "/api/token-limit":
            cfg = load_json_const(REPLY_CONFIG_PATH, {})
            enabled = bool(cfg.get("token_limit_enabled"))
            try:
                hours = max(1, min(24, int(cfg.get("token_limit_hours", 1))))
                cap = int(cfg.get("token_limit_max", 0))
            except (TypeError, ValueError):
                hours, cap = 1, 0
            cutoff = time.time() - hours * 3600
            used = 0
            try:
                with open(os.path.join(C.DATA_DIR, "usage_log.jsonl"),
                          "r", encoding="utf-8") as f:
                    for ln in f:
                        try:
                            r = json.loads(ln)
                        except ValueError:
                            continue
                        if r.get("ts", 0) >= cutoff:
                            used += int(r.get("total_tokens", 0) or 0)
            except OSError:
                pass
            return self._reply(200, {"ok": True, "enabled": enabled, "used": used,
                                     "cap": cap, "hours": hours,
                                     "hold": bool(enabled and cap > 0 and used >= cap)})
        if u.path == "/api/group-names":
            r = proxy_get("daemon", _daemon_port(),
                          "/group-list" + ("?refresh=1" if q.get("refresh") else ""),
                          read_const(TOKEN_PATH), timeout=15)
            return self._reply(200, r if isinstance(r, dict) else {"ok": False})
        if u.path == "/api/friend-names":
            r = proxy_get("daemon", _daemon_port(),
                          "/friend-list" + ("?refresh=1" if q.get("refresh") else ""),
                          read_const(TOKEN_PATH), timeout=15)
            return self._reply(200, r if isinstance(r, dict) else {"ok": False})
        if u.path == "/api/gadmin":
            # 群管模块：配置加载（daemon /group-admin 转发）
            r = proxy_get("daemon", _daemon_port(), "/group-admin",
                          read_const(TOKEN_PATH), timeout=15)
            return self._reply(200, r if isinstance(r, dict) else {"ok": False})
        if u.path == "/api/gadmin-chat":
            # 自然语言群管开关状态
            r = proxy_get("daemon", _daemon_port(), "/group-admin",
                          read_const(TOKEN_PATH), timeout=15)
            on = bool(isinstance(r, dict) and r.get("chat_enabled"))
            return self._reply(200, {"ok": True, "enabled": on})
        if u.path == "/api/snowluma/status":
            cfg = C.load_app_config()
            return self._reply(200, S.snowluma_status(cfg))
        if u.path == "/api/sandbox/history":
            ct = "group" if q.get("chat_type") == "group" else "private"
            cid = str(q.get("chat_id") or "").strip() or "10001"
            r = proxy_get("daemon", _daemon_port(),
                          "/history?chat_type=%s&chat_id=%s&limit=40" % (
                              urllib.parse.quote(ct), urllib.parse.quote(cid)),
                          read_const(TOKEN_PATH))
            if not r.get("ok"):
                return self._reply(200, {"ok": False, "items": []})
            items = list(reversed(r.get("items") or []))
            return self._reply(200, {"ok": True, "items": items})
        if u.path == "/api/backends":
            cfg = C.load_app_config()
            return self._reply(200, {
                "ok": True,
                "current": S.protocol_backend(cfg),
                "backends": S.PROTOCOL_BACKENDS,
            })
        if u.path in ("/api/zcode-status", "/api/agy-status"):
            import subprocess as _sp
            running = bool(os.environ.get("ANTIGRAVITY_LS_ADDRESS"))
            if not running and os.name != "nt":
                try:
                    chk = _sp.run(["pgrep", "-fi", "antigravity|language_server"],
                                  capture_output=True, text=True, timeout=4)
                    running = (chk.returncode == 0)
                except (OSError, _sp.SubprocessError):
                    pass
            elif not running and os.name == "nt":
                try:
                    chk = _sp.run(["tasklist", "/FI", "IMAGENAME eq ZCode.exe", "/NH"],
                                  capture_output=True, text=True, timeout=8,
                                  creationflags=getattr(_sp, "CREATE_NO_WINDOW", 0))
                    running = "zcode.exe" in (chk.stdout or "").lower()
                except (OSError, _sp.SubprocessError):
                    pass
            cfg = C.load_app_config()
            return self._reply(200, {"ok": True,
                                     "installed": C.zcode_installed(),
                                     "agy_installed": C.agy_installed(),
                                     "running": running,
                                     "bridge": bool(cfg.get("zcode_bridge_enabled"))})
        if u.path == "/api/watchdog":
            cfg = C.load_app_config()
            with _wd_lock:
                snap = {"events": list(_wd_state["events"]),
                        "strikes": _wd_state["strikes"],
                        "last_check": _wd_state["last_check"],
                        "last_result": _wd_state["last_result"],
                        "busy": _wd_state["busy"]}
            return self._reply(200, {"ok": True,
                                     "enabled": bool(cfg.get("watchdog_enabled")),
                                     "mode": str(cfg.get("watchdog_mode") or "auto"),
                                     "interval": int(cfg.get("watchdog_interval") or 120),
                                     **snap})
        if u.path == "/api/backups":
            cfg = C.load_app_config()
            root = pathlib.Path(str(cfg.get("backup_dir") or "").strip()
                                or os.path.join(DATA_DIR, "backups"))
            items = []
            try:
                for sub in sorted(root.iterdir(), reverse=True):
                    if not sub.is_dir():
                        continue
                    if C.PLATFORM_MODE:
                        meta = platform.read_json(sub / "snapshot.json", {})
                        if meta.get("schema_version") == 1:
                            items.append({"name": sub.name, "count": len(meta.get("paths", []))})
                        continue
                    n = sum(1 for f in C.backup_files_for(cfg)
                            if ((sub / os.path.basename(f)).is_file()
                                or (sub / os.path.basename(f)).is_dir()))
                    if n:
                        items.append({"name": sub.name, "files": n,
                                      "mtime": sub.stat().st_mtime})
            except OSError:
                pass
            return self._reply(200, {"ok": True, "backups": items,
                                     "root": str(root)})
        if u.path == "/api/devctrl-flow":
            import qq_bot_agent as _A
            return self._reply(200, {"ok": True, "flow": _A.devctrl_flow(),
                                     "defaults": _A._DEFAULT_FLOW})
        if u.path == "/api/devctrl-code":
            # 码的唯一有效来源在 agent 进程：UI 只做代理，绝不本地生成。
            r = proxy_get("agent", _agent_port(), "/admin/devctrl-code",
                          read_const(TOKEN_PATH))
            if not r.get("ok"):
                return self._reply(200, {"ok": False, "code": "", "expires_in": 0,
                                         "error": r.get("error", "agent 未运行")})
            return self._reply(200, r)
        return self._reply(404, {"ok": False, "error": "not found"})

    def do_POST(self):
        u = urllib.parse.urlsplit(self.path)
        q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
        if u.path.startswith("/api/v1/tasks") or u.path == "/v1/messages":
            from qq_integrations.http import handle
            if handle(self):
                return
        if C.PLATFORM_MODE and u.path == "/api/v1/platform/session":
            try:
                body = self._body()
            except _BodyError as e:
                return self._reply(e.code, {"ok": False, "error": e.msg})
            return platform.session_route(self, body, ui_token())
        if not self._authed(u, q):
            self.close_connection = True
            return self._reply(401, {"ok": False, "error": "unauthorized"})
        try:
            body = self._body()
        except _BodyError as e:
            return self._reply(e.code, {"ok": False, "error": e.msg})
        if C.PLATFORM_MODE:
            if u.path == "/api/v1/platform/logout":
                return platform.logout(self)
            if u.path == "/api/v1/platform/instance":
                action = body.get("action")
                if action not in ("start", "stop", "restart"):
                    return self._reply(400, {"ok": False, "error": "不支持的实例操作"})
                platform.set_power(action)
                return self._reply(202, {"ok": True})
            if u.path == "/api/v1/platform/runtime":
                action, backend = body.get("action"), body.get("backend")
                if action not in ("start", "stop", "restart", "logs", "remove") or (
                    action == "start" and backend not in ("napcat", "snowluma")
                ):
                    return self._reply(400, {"ok": False, "error": "不支持的容器操作"})
                result = platform.runtime_status(action, backend if action == "start" else None)
                return self._reply(200 if result.get("ok") else 502, result)
            if u.path == "/api/v1/platform/tasks":
                from qq_integrations.tasks import Queue, TaskError
                task_id, action = body.get("task_id"), body.get("action")
                if (not isinstance(task_id, str) or not re.fullmatch(r"[a-f0-9]{32}", task_id)
                        or action not in ("approve", "cancel")):
                    return self._reply(400, {"ok": False, "error": "不支持的任务操作"})
                try:
                    task = Queue().moderate(task_id, action)
                except TaskError as error:
                    return self._reply(error.status, {"ok": False, "error": str(error)})
                return self._reply(200, {"ok": True, "task": task})
            if u.path == "/api/power/on":
                platform.set_power("start")
                return self._reply(200, {"ok": True, "started": True})
            if u.path == "/api/power/off":
                platform.set_power("stop")
                return self._reply(200, {"ok": True, "notes": []})
            if u.path == "/api/backend-switch":
                backend = body.get("backend")
                if os.environ.get("QQBOT_PROTOCOL_BACKEND") or backend not in ("mock", "external_ws"):
                    return self._reply(409, {"ok": False, "error": "请通过 Compose 配置协议后端。"})
                C.save_app_config({"protocol_backend": backend})
                platform.set_power("restart")
                return self._reply(200, {"ok": True, "backend": backend, "notes": []})
            if u.path in {"/api/snowluma/action", "/api/update/run", "/api/autostart",
                          "/api/switch-account", "/api/qq-version-lock", "/api/napcat-install",
                          "/api/napcat-runtime/install", "/api/llonebot-download",
                          "/api/llonebot-install-path"}:
                return self._reply(409, {"ok": False, "error": "请通过容器部署配置管理此操作。"})
            if u.path == "/api/sandbox/send" and S.protocol_backend(C.load_app_config()) != "mock":
                return self._reply(409, {"ok": False, "error": "沙盒试聊需要使用 MockOneBot 实例。"})
        if u.path == "/api/snowluma/action":
            cfg = C.load_app_config()
            act = str(body.get("action") or "write_compose").strip().lower()
            if act not in ("write_compose", "up", "stop", "restart", "logs"):
                return self._reply(400, {"ok": False, "error": "不支持的动作"})
            return self._reply(200, S.snowluma_docker_action(cfg, act))
        if u.path == "/api/sandbox/send":
            cfg = C.load_app_config()
            ct = "group" if body.get("chat_type") == "group" else "private"
            cid = str(body.get("chat_id") or "").strip() or ("999999" if ct == "group" else "10001")
            uid = str(body.get("user_id") or cfg.get("owner_qq") or "10001").strip()
            if not uid.isdigit():
                uid = "10001"
            if not cid.isdigit():
                cid = "999999" if ct == "group" else uid
            nick = str(body.get("nickname") or "测试用户").strip()[:24]
            text = str(body.get("text") or "").strip()[:1000]
            at_bot = bool(body.get("at_bot"))
            bot_qq = str(cfg.get("bot_qq") or "888888").strip()
            if not bot_qq.isdigit():
                bot_qq = "888888"
            if not cfg.get("owner_qq"):
                cfg["owner_qq"] = uid
                C.save_app_config(cfg)
            if ct == "private":
                pcfg = load_json_const(PRIVATE_CONFIG_PATH, {"enabled": False, "allow_all": True, "qq_whitelist": []})
                if not pcfg.get("enabled") or (not pcfg.get("allow_all") and uid not in (pcfg.get("qq_whitelist") or [])):
                    pcfg["enabled"] = True
                    wl = list(pcfg.get("qq_whitelist") or [])
                    if uid not in wl:
                        wl.append(uid)
                    pcfg["qq_whitelist"] = wl
                    write_const(PRIVATE_CONFIG_PATH, json.dumps(pcfg, ensure_ascii=False, indent=2))
            else:
                gwl = load_json_const(GROUPS_PATH, {"enabled": False, "allow_all": False, "groups": []})
                gs = [str(x) for x in (gwl.get("groups") or [])]
                if not gwl.get("enabled") or (not gwl.get("allow_all") and cid not in gs):
                    if cid not in gs:
                        gs.append(cid)
                    gwl["enabled"] = True
                    gwl["groups"] = gs
                    write_const(GROUPS_PATH, json.dumps(gwl, ensure_ascii=False, indent=2))
            segs = []
            if ct == "group" and at_bot:
                segs.append({"type": "at", "data": {"qq": bot_qq}})
                segs.append({"type": "text", "data": {"text": " " + text}})
            else:
                segs.append({"type": "text", "data": {"text": text}})
            ev = {
                "post_type": "message",
                "message_type": ct,
                "time": int(time.time()),
                "self_id": int(bot_qq),
                "message_id": "sbx_" + uuid.uuid4().hex[:8],
                "sender": {"user_id": int(uid), "nickname": nick, "card": nick},
                "message": segs,
                "raw_message": ("[CQ:at,qq=%s] %s" % (bot_qq, text)) if (ct == "group" and at_bot) else text,
            }
            if ct == "group":
                ev["group_id"] = int(cid)
            else:
                ev["user_id"] = int(uid)
            r = proxy_post("daemon", _daemon_port(), "/test/inject", {"event": ev},
                           token=read_const(TOKEN_PATH), timeout=8)
            return self._reply(200, r if isinstance(r, dict) else {"ok": False, "error": "daemon 未响应"})
        # ---- 框架管理（多协议后端）----
        if u.path == "/api/backend-switch":
            # 切换协议框架：停全部组件（两个协议端都停防残留）→ 改配置 →
            # 自动按新框架启动。用户数据/人设/记忆在 DATA_DIR 与框架无关。
            # cfg 在本函数后面别的路由分支才赋值——这里必须自己加载（此前漏了，
            # 三个框架管理接口一调用就 UnboundLocalError）
            cfg = C.load_app_config()
            pb = str(body.get("backend") or "").strip()
            if pb not in S.PROTOCOL_BACKENDS:
                return self._reply(400, {"ok": False, "error": "未知框架"})
            S.power_off(cfg, include_napcat=True)
            cfg["protocol_backend"] = pb
            C.save_app_config(cfg)
            notes = S.power_on(cfg)
            return self._reply(200, {"ok": True, "backend": pb, "notes": notes})
        # ---- 群管模块（daemon ctl 转发；机器人需为目标群管理员）----
        if u.path == "/api/gadmin-save":
            r = proxy_post("daemon", _daemon_port(), "/group-admin/save",
                           body, read_const(TOKEN_PATH), timeout=20)
            return self._reply(200, r if isinstance(r, dict) else {"ok": False})
        if u.path == "/api/notice-send":
            r = proxy_post("daemon", _daemon_port(), "/notice-send",
                           body, read_const(TOKEN_PATH), timeout=20)
            return self._reply(200, r if isinstance(r, dict) else {"ok": False})
        if u.path == "/api/gadmin-chat":
            # 自然语言群管开关设置（daemon /gadmin-chat）
            r = proxy_post("daemon", _daemon_port(), "/gadmin-chat",
                           body, read_const(TOKEN_PATH), timeout=15)
            return self._reply(200, r if isinstance(r, dict) else {"ok": False})
        if u.path == "/api/notice-get":
            r = proxy_post("daemon", _daemon_port(), "/notice-get",
                           body, read_const(TOKEN_PATH), timeout=20)
            return self._reply(200, r if isinstance(r, dict) else {"ok": False})
        if u.path == "/api/whole-ban":
            r = proxy_post("daemon", _daemon_port(), "/whole-ban",
                           body, read_const(TOKEN_PATH), timeout=20)
            return self._reply(200, r if isinstance(r, dict) else {"ok": False})
        if u.path == "/api/member-ban":
            r = proxy_post("daemon", _daemon_port(), "/member-ban",
                           body, read_const(TOKEN_PATH), timeout=20)
            return self._reply(200, r if isinstance(r, dict) else {"ok": False})
        # ---- MCP 服务桥（内置；来源=ZCode 已装服务 + 自定义 http）----
        if u.path == "/api/mcp/meta":
            import qq_mcp as _M
            cfg = _M.mcp_cfg()
            servers = []
            for s in _M.all_servers():
                spec = s["spec"]
                if s["type"] == "stdio":
                    detail = os.path.basename(str(spec.get("command") or ""))[:80]
                else:
                    detail = str(spec.get("url") or "")[:120]
                servers.append({
                    "name": s["name"], "source": s["source"], "type": s["type"],
                    "detail": detail,
                    "supported": s["type"] in ("stdio", "http", "sse"),
                    "on": _M.server_on(s["name"]) if s["type"] in ("stdio", "http", "sse") else False})
            zk_n = len([s for s in servers if s["source"] == "zcode"])
            return self._reply(200, {"ok": True, "enabled": bool(cfg.get("enabled")),
                                     "servers": servers,
                                     "doc_cap": _M.doc_cap_cfg(),
                                     "zcode_installed": bool(C.zcode_installed()),
                                     "zcode_config_found": os.path.isfile(_M.ZCODE_CONFIG),
                                     "zcode_mcp_count": zk_n})
        if u.path == "/api/mcp/toggle":
            import qq_mcp as _M
            cfg = _M.mcp_cfg()
            if body.get("global"):
                cfg["enabled"] = bool(body.get("on"))
            else:
                name = str(body.get("name") or "")[:48]
                if not any(s["name"] == name for s in _M.all_servers()):
                    return self._reply(200, {"ok": False, "error": "服务器不存在"})
                ent = dict(cfg["servers"].get(name) or {})
                ent["on"] = bool(body.get("on"))
                cfg["servers"][name] = ent
                if not ent["on"]:
                    _M.reset_client(name)   # 关闭即杀常驻子进程
            _M.save_mcp_cfg(cfg)
            return self._reply(200, {"ok": True})
        if u.path == "/api/mcp/settings":
            # MCP 桥杂项设置：doc_cap = 工具索引总长度上限（字符）
            import qq_mcp as _M
            cfg = _M.mcp_cfg()
            try:
                v = int(body.get("doc_cap"))
                cfg["doc_cap"] = max(500, min(20000, v))
            except (TypeError, ValueError):
                return self._reply(200, {"ok": False, "error": "上限需是 500-20000 的数字"})
            _M.save_mcp_cfg(cfg)
            return self._reply(200, {"ok": True, "doc_cap": cfg["doc_cap"]})
        if u.path == "/api/mcp/test":
            import qq_mcp as _M
            return self._reply(200, _M.test_server(str(body.get("name") or "")[:48]))
        if u.path == "/api/mcp/add-custom":
            # 表单模式：type/url/token/command/args + 高级字段（headers_lines
            # 每行 "Header: 值"、env_lines 每行 KEY=VALUE、timeout 秒、protocol）
            # JSON 模式：body.spec = 完整服务对象（ZCode 格式直接粘贴兼容：
            # {type,command,args,env,url,headers,timeout(ms 自动换算),protocol}）
            # stdio = 在本机运行用户指定的命令，UI 提示只添加信任来源。
            import re as _re
            import qq_mcp as _M

            def _norm_extras(ent):
                # timeout：秒；>1000 视为毫秒换算（ZCode 存 ms）；限 5-600
                if ent.get("timeout") is not None:
                    try:
                        t = float(ent["timeout"])
                        if t > 1000:
                            t /= 1000.0
                        t = max(5, min(600, int(t)))
                        ent["timeout"] = t
                    except (TypeError, ValueError):
                        ent.pop("timeout", None)
                # protocol：YYYY-MM-DD 形态才收（其余丢弃走默认）
                if not _re.fullmatch(r"\d{4}-\d{2}-\d{2}",
                                      str(ent.get("protocol") or "")):
                    ent.pop("protocol", None)
                return ent

            def _parse_lines_kv(txt, sep_re):
                d = {}
                for ln in str(txt or "").splitlines():
                    ln = ln.strip()
                    if not ln or ln.startswith("#"):
                        continue
                    m = _re.match(sep_re, ln)
                    if m:
                        d[m.group(1).strip()[:64]] = m.group(2).strip()[:300]
                return d

            def _build_ent(sp):
                """单个服务对象 → (ent, err)。type 缺省但有 url 按 http；
                streamable_http 等别名经 norm_type 归一。"""
                if not isinstance(sp, dict):
                    return None, "配置需要是对象"
                t = _M.norm_type(sp.get("type")) or (
                    "http" if str(sp.get("url") or "").strip() else "")
                if not t:
                    return None, ("不支持的传输类型 %r（支持 http（含 streamable_http）/ sse / stdio）"
                                  % str(sp.get("type") or "")[:40])
                ent = {"type": t}
                if t == "stdio":
                    cmd = str(sp.get("command") or "").strip()[:200]
                    if not cmd:
                        return None, "stdio 服务缺 command"
                    ent["command"] = cmd
                    a = sp.get("args")
                    if isinstance(a, list):
                        ent["args"] = [str(x)[:200] for x in a][:32]
                    elif isinstance(a, str) and a.strip():
                        ent["args"] = [p.strip('"') for p in _re.findall(
                            r'"[^"]*"|\S+', a.strip())][:32]
                    else:
                        ent["args"] = []
                    if isinstance(sp.get("env"), dict):
                        ent["env"] = {str(k)[:64]: str(v)[:300]
                                      for k, v in list(sp["env"].items())[:32]}
                else:
                    url = str(sp.get("url") or "").strip()[:300]
                    if not (url.startswith("http://") or url.startswith("https://")):
                        return None, "url 需以 http(s):// 开头"
                    ent["url"] = url
                    if isinstance(sp.get("headers"), dict):
                        ent["headers"] = {str(k)[:64]: str(v)[:300]
                                          for k, v in list(sp["headers"].items())[:24]}
                if sp.get("timeout") is not None:
                    ent["timeout"] = sp["timeout"]
                if sp.get("protocol"):
                    ent["protocol"] = sp["protocol"]
                return _norm_extras(ent), ""

            def _dup(nm):
                return any(s["name"] == nm for s in _M.all_servers())

            def _safe_name(k):
                """服务名必须 ASCII（进 [MCP] 动作行协议）；中文键名转安全名。"""
                s = "".join(ch for ch in str(k)
                            if ch.isascii() and (ch.isalnum() or ch in "-_.")) \
                    .strip("-_.")[:24]
                import hashlib as _hl
                base = s if _re.fullmatch(r"[A-Za-z0-9_\-.]{1,24}", s) \
                    else ("mcp" + _hl.md5(str(k).encode("utf-8")).hexdigest()[:6])
                nm, n = base, 2
                while _dup(nm):
                    nm = "%s-%d" % (base, n)
                    n += 1
                return nm

            cfg = _M.mcp_cfg()
            spec_obj = body.get("spec")
            inner = spec_obj.get("mcpServers") if isinstance(spec_obj, dict) else None
            if isinstance(inner, dict) and inner:
                # ---- mcpServers 包装（Claude Desktop 配置整段粘贴，可一次多个）----
                items = [(k, v) for k, v in inner.items()
                         if isinstance(v, dict)][:12]
                if not items:
                    return self._reply(200, {"ok": False,
                                             "error": "mcpServers 里没有有效的服务配置"})
                typed = str(body.get("name") or "").strip()[:32]
                added, skipped = [], []
                for k, v in items:
                    nm = typed if (len(items) == 1 and typed) else _safe_name(k)
                    if not _re.fullmatch(r"[A-Za-z0-9_\-.]{1,32}", nm):
                        skipped.append("%s：名称非法" % k); continue
                    if _dup(nm):
                        skipped.append("%s：与现有服务重名" % nm); continue
                    ent, err = _build_ent(v)
                    if err:
                        skipped.append("%s：%s" % (str(k)[:24], err)); continue
                    cfg["custom"][nm] = ent
                    added.append(nm)
                if not added:
                    return self._reply(200, {"ok": False,
                                             "error": ("；".join(skipped)[:300]
                                                       or "没有可添加的服务")})
                _M.save_mcp_cfg(cfg)
                return self._reply(200, {"ok": True, "added": added,
                                         "skipped": skipped[:6]})
            name = str(body.get("name") or "").strip()[:32]
            if not _re.fullmatch(r"[A-Za-z0-9_\-.]{1,32}", name):
                return self._reply(200, {"ok": False,
                                         "error": "名称仅限 1-32 位字母/数字/-_."})
            if _dup(name):
                return self._reply(200, {"ok": False, "error": "与现有服务重名"})
            if isinstance(spec_obj, dict):
                # ---- 单服务 JSON ----
                ent, err = _build_ent(spec_obj)
                if err:
                    return self._reply(200, {"ok": False, "error": err})
            else:
                # ---- 表单模式 ----
                stype = _M.norm_type(body.get("type") or "http")
                if not stype:
                    return self._reply(200, {"ok": False,
                                             "error": "类型仅支持 http（含 streamable_http）/ sse / stdio"})
                ent = {"type": stype}
                if stype == "stdio":
                    command = str(body.get("command") or "").strip()[:200]
                    if not command:
                        return self._reply(200, {"ok": False,
                                                 "error": "stdio 服务需要可执行文件路径"})
                    ent["command"] = command
                    ent["args"] = [p.strip('"') for p in _re.findall(
                        r'"[^"]*"|\S+', str(body.get("args") or "").strip()[:600])][:32]
                    env = _parse_lines_kv(body.get("env_lines"), r"([^=]+?)\s*=\s*(.*)")
                    if env:
                        ent["env"] = env
                else:
                    url = str(body.get("url") or "").strip()[:300]
                    if not (url.startswith("http://") or url.startswith("https://")):
                        return self._reply(200, {"ok": False,
                                                 "error": "url 需以 http(s):// 开头"})
                    ent["url"] = url
                    hdrs = _parse_lines_kv(body.get("headers_lines"),
                                           r"([^:]+?)\s*:\s*(.*)")
                    token = str(body.get("token") or "").strip()[:200]
                    if token:
                        hdrs["Authorization"] = "Bearer " + token
                    if hdrs:
                        ent["headers"] = hdrs
                if str(body.get("timeout") or "").strip():
                    ent["timeout"] = body.get("timeout")
                if body.get("protocol"):
                    ent["protocol"] = body.get("protocol")
                ent = _norm_extras(ent)
            cfg["custom"][name] = ent
            _M.save_mcp_cfg(cfg)
            return self._reply(200, {"ok": True})
        if u.path == "/api/mcp/del-custom":
            import qq_mcp as _M
            name = str(body.get("name") or "")[:48]
            cfg = _M.mcp_cfg()
            if name in (cfg.get("custom") or {}):
                cfg["custom"].pop(name, None)
                _M.reset_client(name)
                _M.save_mcp_cfg(cfg)
                return self._reply(200, {"ok": True})
            return self._reply(200, {"ok": False, "error": "只能删除自定义服务"})
        if u.path == "/api/ctx-log-clear":
            # 清空全部上下文日志（写空文件而非删目录——agent 侧还在追加写）
            import glob as _glob
            import pathlib as _pl
            ctx_dir = os.path.join(DATA_DIR, "logs", "context")
            n = 0
            for fp in _glob.glob(os.path.join(ctx_dir, "ctx_*.jsonl")):
                try:
                    _pl.Path(fp).write_text("", encoding="utf-8")
                    n += 1
                except OSError:
                    pass
            return self._reply(200, {"ok": True, "cleared": n})
        if u.path == "/api/ctx-log-toggle":
            data = load_json_const(REPLY_CONFIG_PATH, {})
            data["context_log_enabled"] = bool(body.get("on"))
            # write_const 只收字符串。这里曾直接传字典，保存一律 500，开关从没真正生效过
            write_const(REPLY_CONFIG_PATH, json.dumps(data, ensure_ascii=False, indent=2))
            return self._reply(200, {"ok": True,
                                     "enabled": data["context_log_enabled"]})
        if u.path == "/api/shutdown":
            self._reply(200, {"ok": True, "bye": True})
            threading.Thread(target=lambda: (time.sleep(0.2), os._exit(0)),
                             daemon=True).start()
            return
        if u.path == "/api/personas/import":
            import qq_persona_io as _PIO
            cnt, msg = _PIO.do_import(str(body.get("path") or ""))
            if not cnt:
                return self._reply(400, {"ok": False, "error": msg})
            return self._reply(200, {"ok": True, "count": cnt, "message": msg})
        if u.path == "/api/logs-export":
            # 导出诊断包：三源日志尾部 + 关键配置（脱敏）打包 zip；
            # 目录由前端先弹资源管理器目录选择框传入（未传则回落数据目录）
            import zipfile
            # 模型调用健康度快照（agent /admin/status 的 health）一并带走：
            # 排查「收到消息却不回」时先看机器人在不在抱怨调不到模型
            _mh = proxy_get("agent", _agent_port(), "/admin/status",
                            read_const(TOKEN_PATH), timeout=4)
            _mh = _mh.get("health") if isinstance(_mh, dict) else None
            ddir = pathlib.Path(C.DATA_DIR)
            logs_dir = pathlib.Path(C.logs_dir())
            out_dir = pathlib.Path(str(body.get("dir") or "").strip() or str(ddir))
            if not out_dir.is_dir():
                return self._reply(400, {"ok": False,
                                         "error": "导出目录不存在：%s" % out_dir})
            out = out_dir / ("qqbot-diag-%s.zip" % time.strftime("%Y%m%d-%H%M%S"))
            out.resolve().relative_to(out_dir.resolve())  # 目标必须落在所选目录内
            def _mask(text):
                # 掩码所有疑似密钥/令牌的长 token，以及配置里明确是凭据的字段
                text = re.sub(r"[A-Za-z0-9]{24,}",
                              lambda m: m.group(0)[:6] + "…MASKED", text)
                return re.sub(
                    r'("(?:update_token|api_key|token|key|zhipu_api_key)"\s*:\s*")[^"]{6,}"',
                    r'\1MASKED"', text)
            with zipfile.ZipFile(str(out), "w", zipfile.ZIP_DEFLATED) as z:
                for name in ("daemon.log", "agent.log", "ui.log"):
                    lp = logs_dir / name
                    if lp.is_file():
                        try:
                            tail = lp.read_text(encoding="utf-8",
                                                errors="replace").splitlines()[-800:]
                            z.writestr(name, _mask("\n".join(tail)))
                        except OSError:
                            pass
                cfgs = {"app_config.json": ddir / "app_config.json",
                        "reply_config.json": ddir / "reply_config.json",
                        "group_whitelist.json": ddir / "group_whitelist.json",
                        "model_chain.json": ddir / "model_chain.json",
                        "model_routes.json": ddir / "model_routes.json"}
                for name, p in cfgs.items():
                    if p.is_file():
                        try:
                            z.writestr("config-" + name, _mask(p.read_text(
                                encoding="utf-8", errors="replace")))
                        except OSError:
                            pass
                if _mh:
                    z.writestr("agent-health.json",
                               _mask(json.dumps(_mh, ensure_ascii=False, indent=2)))
                z.writestr("说明.txt",
                           "诊断包由 ZCode QQ机器人 导出（日志各取末800行；配置中密钥已掩码）。\n"
                           "agent-health.json=模型调用健康度快照（在不在抱怨调不到模型）。\n"
                           "时间：%s" % time.strftime("%Y-%m-%d %H:%M:%S"))
            try:
                if os.name == "nt":
                    os.startfile(str(out_dir))
            except Exception:
                pass
            return self._reply(200, {"ok": True, "path": str(out)})
        if u.path == "/api/devctrl-code":
            # 刷新 = 让 agent 立刻作废旧码并换新（代理请求）
            r = proxy_get("agent", _agent_port(), "/admin/devctrl-code?refresh=1",
                          read_const(TOKEN_PATH))
            if not r.get("ok"):
                return self._reply(200, {"ok": False, "code": "", "expires_in": 0,
                                         "error": r.get("error", "agent 未运行")})
            return self._reply(200, r)
        if u.path == "/api/backup-now":
            if C.PLATFORM_MODE:
                from qq_platform_data import snapshot
                cfg = C.load_app_config()
                root = pathlib.Path(cfg.get("backup_dir") or C.DATA_ROOT / "backups")
                name = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
                copied = snapshot(C.DATA_ROOT, root / name, C.backup_files_for(cfg))
                return self._reply(200, {"ok": True, "name": name, "count": len(copied)})
            import qq_bot_agent as _A
            _A._backup_data()
            return self._reply(200, {"ok": True})
        if u.path == "/api/qq-status":
            # 代理 daemon 的 QQ 在线状态设置（set_online_status NapCat 动作）
            kind = "away" if str(body.get("kind")) == "away" else "online"
            conn = http.client.HTTPConnection("127.0.0.1", _daemon_port(), timeout=12)
            try:
                payload = json.dumps({"kind": kind}).encode("utf-8")
                conn.request("POST", "/qq-status", body=payload, headers={
                    "Content-Type": "application/json",
                    "X-QQBot-Token": read_const(TOKEN_PATH)})
                r = json.loads(conn.getresponse().read().decode("utf-8"))
            finally:
                conn.close()
            return self._reply(200, r)
        if u.path == "/api/backup-restore":
            name = str(body.get("name") or "").strip()
            if not name or any(c in name for c in '\\/:*?"<>|') or name in (".", ".."):
                return self._reply(400, {"ok": False, "error": "备份名非法"})
            cfg = C.load_app_config()
            root = pathlib.Path(str(cfg.get("backup_dir") or "").strip()
                                or os.path.join(DATA_DIR, "backups"))
            src_dir = root / name
            if not src_dir.is_dir():
                return self._reply(400, {"ok": False, "error": "备份不存在: %s" % name})
            if C.PLATFORM_MODE:
                if src_dir.is_symlink():
                    return self._reply(400, {"ok": False, "error": "备份路径无效。"})
                from qq_platform_data import restore
                with platform.POWER_LOCK:
                    state = platform.status()
                    if not state["ok"] or state.get("desired_running"):
                        return self._reply(409, {"ok": False, "error": "请先停止当前机器人，再恢复数据。"})
                    try:
                        restored = restore(src_dir, C.DATA_ROOT, replace=True)
                    except (OSError, ValueError) as error:
                        return self._reply(400, {"ok": False, "error": str(error)})
                return self._reply(200, {"ok": True, "restored": restored, "missing": [], "overlay": []})
            restored, missing, overlay = [], [], []

            def _rm_restore_path(p):
                if p.is_dir() and not p.is_symlink():
                    shutil.rmtree(str(p), ignore_errors=True)
                else:
                    try:
                        p.unlink()
                    except OSError:
                        pass

            for rel in C.backup_files_for(cfg):
                src = src_dir / os.path.basename(rel)
                dst = pathlib.Path(os.path.join(DATA_DIR, rel))
                if src.is_dir():
                    # 目录恢复（gsv_voices/、plugins_data/ 等）：三步换名——
                    # 先把 src 拷到同级 <dst>.restore.tmp；成功后 dst→.bak、
                    # tmp→dst，全成才删 bak。任何一步失败都把原目录保持原样
                    # （旧写法先 rmtree 再 copytree，失败即两边全空——2026-11-25 改）
                    tmp = dst.with_name(dst.name + ".restore.tmp")
                    bak = dst.with_name(dst.name + ".restore.bak")
                    _rm_restore_path(tmp)
                    try:
                        shutil.copytree(str(src), str(tmp))
                    except OSError:
                        _rm_restore_path(tmp)  # 半截拷贝也清掉
                        missing.append(rel)
                        continue
                    swapped = True
                    if dst.exists() or dst.is_symlink():
                        try:
                            _rm_restore_path(bak)
                            os.replace(str(dst), str(bak))
                        except OSError:
                            swapped = False  # dst 被占用改不了名（Windows 常见）
                    if swapped:
                        try:
                            os.replace(str(tmp), str(dst))
                        except OSError:
                            try:
                                os.replace(str(bak), str(dst))
                            except OSError:
                                pass  # 换不回就留着 bak（原数据在里面），不删
                            _rm_restore_path(tmp)
                            missing.append(rel)
                            continue
                        _rm_restore_path(bak)
                        restored.append(rel)
                        continue
                    # dst 改名失败：退回覆盖式复制（不删多余文件），返回里标注 overlay
                    try:
                        shutil.copytree(str(src), str(dst), dirs_exist_ok=True)
                        restored.append(rel)
                        overlay.append(rel)
                    except OSError:
                        missing.append(rel)
                    _rm_restore_path(tmp)
                    continue
                if not src.is_file():
                    continue
                try:
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    text = src.read_text(encoding="utf-8")
                except (OSError, UnicodeDecodeError):
                    # 二进制/编码异常文件直接字节复制
                    try:
                        shutil.copyfile(str(src), str(dst))
                        restored.append(rel)
                    except OSError:
                        missing.append(rel)
                    continue
                tmp = dst.with_suffix(dst.suffix + ".restore.tmp")
                last = None
                for attempt in range(6):
                    try:
                        tmp.write_text(text, encoding="utf-8")
                        os.replace(str(tmp), str(dst))
                        last = None
                        break
                    except PermissionError as e:
                        last = e
                        time.sleep(0.08 * (attempt + 1))
                if last is not None:
                    try:
                        dst.write_text(text, encoding="utf-8")
                        tmp.unlink(missing_ok=True)
                    except OSError:
                        missing.append(rel)
                        continue
                restored.append(rel)
            return self._reply(200, {"ok": True, "restored": restored,
                                     "failed": missing, "overlay": overlay,
                                     "count": len(restored)})
        if u.path == "/api/config":
            cfg = load_json_const(MODEL_CHAIN_PATH, {})
            if "models" in body:
                models = body.get("models")
                def _entry_ok(x):
                    if isinstance(x, str):
                        return bool(x.strip())
                    return isinstance(x, dict) and bool(str(x.get("model", "")).strip())
                if not isinstance(models, list) or len(models) > 20 or \
                        not all(_entry_ok(m) for m in models):
                    return self._reply(400, {"ok": False, "error": "models 必须是数组(<=20)：模型名或{model,key}"})
                # 模型 ID 由供应商指定，需保留大小写。
                norm = []
                for m in models:
                    if isinstance(m, dict):
                        kid = str(m.get("key", "")).strip()[:40]
                        try:
                            ctx = int(m.get("ctx", 0))
                            ctx = max(4, min(128, ctx)) if ctx else 0
                        except (TypeError, ValueError):
                            ctx = 0
                        try:
                            mo = int(m.get("max_out", 0))
                            mo = max(256, min(32768, mo)) if mo else 0
                        except (TypeError, ValueError):
                            mo = 0
                        norm.append({"model": str(m["model"]).strip(),
                                     **({"key": kid} if kid else {}),
                                     **({"ctx": ctx} if ctx else {}),
                                     **({"max_out": mo} if mo else {})})
                    else:
                        norm.append(str(m).strip())
                cfg["models"] = norm
            if "vision_model" in body:
                vm = str(body.get("vision_model", "")).strip()
                if len(vm) > 60:
                    return self._reply(400, {"ok": False, "error": "视觉模型名过长"})
                cfg["vision_model"] = vm
            if "thinking" in body:
                th = body.get("thinking")
                if not isinstance(th, dict) or len(th) > 20:
                    return self._reply(400, {"ok": False, "error": "thinking 结构非法"})
                clean = {}
                for k, v in th.items():
                    if k == "_auto":
                        clean["_auto"] = bool(v)
                    elif k == "_default" and isinstance(v, dict):
                        clean["_default"] = {"enabled": bool(v.get("enabled", True)),
                                             "level": str(v.get("level", "high"))[:10]}
                    elif isinstance(k, str) and isinstance(v, dict):
                        clean[k] = {"enabled": bool(v.get("enabled", True)),
                                            "level": str(v.get("level", "high"))[:10]}
                cfg["thinking"] = clean
            write_const(MODEL_CHAIN_PATH, json.dumps(cfg, ensure_ascii=False, indent=2))
            return self._reply(200, {"ok": True})
        if u.path == "/api/model-routes":
            # 按用途选模型：空请求体＝读取；带 routes/budget＝校验并保存
            # （原子写 model_routes.json，机器人每次调用时自己读，无需重启）。
            entries = _model_chain_entries()
            if "routes" not in body and "budget" not in body:
                cur = _model_routes_read()
                return self._reply(200, {"ok": True, "routes": cur["routes"],
                                         "budget": cur["budget"], "entries": entries})
            routes_in = body.get("routes")
            budget_in = body.get("budget")
            if not isinstance(routes_in, dict):
                return self._reply(400, {"ok": False,
                                         "error": "routes 必须是一个对象：每个用途填空（跟随主链）或模型链里的一个条目"})
            if not isinstance(budget_in, dict):
                return self._reply(400, {"ok": False,
                                         "error": "budget 必须是一个对象：每个用途一项预算秒数（5–600）"})
            name_cn = {"reply": "回复", "gate": "该不该接话", "judge": "判定", "memo": "记忆"}
            for k in routes_in:
                if k not in MODEL_ROUTE_NAMES:
                    return self._reply(400, {"ok": False,
                                             "error": "「%s」不是有效的用途（只支持 reply/gate/judge/memo）" % k})
            for k in budget_in:
                if k not in MODEL_ROUTE_NAMES:
                    return self._reply(400, {"ok": False,
                                             "error": "「%s」不是有效的用途（只支持 reply/gate/judge/memo）" % k})
            chain_set = {(e["model"], e["key"]) for e in entries}
            norm_routes = {}
            for k in MODEL_ROUTE_NAMES:
                v = routes_in.get(k)
                if v is None:
                    norm_routes[k] = None
                elif isinstance(v, dict):
                    m = str(v.get("model", "")).strip()
                    kid = str(v.get("key", "")).strip()
                    if not m:
                        return self._reply(400, {"ok": False,
                                                 "error": "「%s」的模型名是空的：选模型链里的一个条目，或改回跟随主链" % name_cn[k]})
                    if (m, kid) not in chain_set:
                        return self._reply(400, {"ok": False,
                                                 "error": "「%s」选的模型不在模型链里：先到模型链添加它，再回来选" % name_cn[k]})
                    norm_routes[k] = {"model": m, **({"key": kid} if kid else {})}
                else:
                    return self._reply(400, {"ok": False,
                                             "error": "「%s」的值只能是空（跟随主链）或模型链里的一个条目" % name_cn[k]})
            norm_budget = {}
            for k in MODEL_ROUTE_NAMES:
                v = budget_in.get(k, MODEL_ROUTE_BUDGET_DEFAULTS[k])
                if isinstance(v, bool):
                    return self._reply(400, {"ok": False,
                                             "error": "「%s」的预算要是 5–600 的秒数" % name_cn[k]})
                try:
                    iv = int(v)
                except (TypeError, ValueError):
                    return self._reply(400, {"ok": False,
                                             "error": "「%s」的预算要是 5–600 的秒数" % name_cn[k]})
                if not (5 <= iv <= 600):
                    return self._reply(400, {"ok": False,
                                             "error": "「%s」的预算 %d 超出范围（5–600 秒）" % (name_cn[k], iv)})
                norm_budget[k] = iv
            write_const(MODEL_ROUTES_PATH, json.dumps(
                {"routes": norm_routes, "budget": norm_budget},
                ensure_ascii=False, indent=2))
            return self._reply(200, {"ok": True, "routes": norm_routes,
                                     "budget": norm_budget, "entries": entries})
        if u.path == "/api/groups":
            groups = body.get("groups")
            if not isinstance(groups, list) or len(groups) > 50 or \
                    not all(isinstance(g, str) and g.strip().isdigit() for g in groups):
                return self._reply(400, {"ok": False, "error": "groups 必须是群号字符串数组(<=50)"})
            cur = load_json_const(GROUPS_PATH, {})
            write_const(GROUPS_PATH, json.dumps(
                {"enabled": bool(body.get("enabled", cur.get("enabled", True))),
                 "allow_all": bool(body.get("allow_all", False)),
                 "groups": [g.strip() for g in groups]}, ensure_ascii=False, indent=2))
            return self._reply(200, {"ok": True})
        if u.path == "/api/group-modes":
            gid = str(body.get("chat_id", "")).strip()
            if not gid.isdigit() or len(gid) > 12:
                return self._reply(400, {"ok": False, "error": "群号非法"})
            data = load_json_const(GROUP_MODES_PATH, {})
            if not isinstance(data, dict):
                data = {}
            ov = body.get("override")
            if ov is None:
                data.pop(gid, None)
                write_const(GROUP_MODES_PATH, json.dumps(
                    data, ensure_ascii=False, indent=2))
                return self._reply(200, {"ok": True, "cleared": True})
            if not isinstance(ov, dict):
                return self._reply(400, {"ok": False, "error": "override 必须是对象或 null"})
            # 字段级 merge：前端可只传改动的字段，未传字段保留该群已保存的覆盖
            clean = dict(data.get(gid, {})) if isinstance(data.get(gid), dict) else {}
            if body.get("preserve_paused") and clean.get("paused") and "reply_mode" in ov:
                return self._reply(409, {"ok": False, "error": "该群已暂停回应，请刷新页面后再编辑"})
            inherit_reply = ov.get("inherit_reply", False)
            if not isinstance(inherit_reply, bool):
                return self._reply(400, {"ok": False, "error": "inherit_reply 必须是布尔值"})
            if inherit_reply:
                reply_fields = ("reply_mode", "keywords", "chat_probability", "chat_min_interval_sec")
                if any(key in ov for key in reply_fields):
                    return self._reply(400, {"ok": False, "error": "跟随全局时不能同时设置触发规则"})
                for key in reply_fields:
                    clean.pop(key, None)
            if "reply_mode" in ov:
                if ov["reply_mode"] not in ("standard", "keyword", "chat"):
                    return self._reply(400, {"ok": False, "error": "reply_mode 非法"})
                clean["reply_mode"] = ov["reply_mode"]
            if "keywords" in ov:
                kw = ov["keywords"]
                if not isinstance(kw, list) or len(kw) > 50 or \
                        not all(isinstance(k, str) and k.strip() for k in kw):
                    return self._reply(400, {"ok": False, "error": "keywords 非法"})
                clean["keywords"] = [k.strip() for k in kw][:50]
            if "chat_probability" in ov:
                try:
                    clean["chat_probability"] = min(1.0, max(
                        0.0, float(ov["chat_probability"])))
                except (TypeError, ValueError):
                    return self._reply(400, {"ok": False, "error": "chat_probability 非法"})
            if "chat_min_interval_sec" in ov:
                try:
                    clean["chat_min_interval_sec"] = max(0, min(
                        3600, int(ov["chat_min_interval_sec"])))
                except (TypeError, ValueError):
                    return self._reply(400, {"ok": False, "error": "interval 非法"})
            if "paused" in ov:
                clean["paused"] = bool(ov["paused"])
            if "proactive" in ov:
                # None=清除覆盖（跟随全局）；True/False=该群强制开/关主动发消息
                if ov["proactive"] is None:
                    clean.pop("proactive", None)
                    clean.pop("proactive_probability", None)
                    clean.pop("proactive_min_interval_sec", None)
                else:
                    clean["proactive"] = bool(ov["proactive"])
            if "proactive_probability" in ov:
                try:
                    clean["proactive_probability"] = min(1.0, max(0.0, float(ov["proactive_probability"])))
                except (TypeError, ValueError):
                    return self._reply(400, {"ok": False, "error": "概率非法"})
            if "proactive_min_interval_sec" in ov:
                try:
                    clean["proactive_min_interval_sec"] = max(300, min(86400, int(ov["proactive_min_interval_sec"])))
                except (TypeError, ValueError):
                    return self._reply(400, {"ok": False, "error": "间隔非法"})
            # 模式与暂停互斥（按本次请求判定）：请求设了模式即解除暂停，请求暂停即丢弃模式
            if "reply_mode" in ov:
                clean.pop("paused", None)
            if ov.get("paused"):
                clean.pop("reply_mode", None)
                clean.pop("proactive", None)
            if not clean:
                data.pop(gid, None)
            else:
                data[gid] = clean
            write_const(GROUP_MODES_PATH, json.dumps(
                data, ensure_ascii=False, indent=2))
            return self._reply(200, {"ok": True, "saved": clean})
        if u.path == "/api/private-config":
            # 合并式保存（曾整文件覆盖——typing 键被白名单保存抹掉的坑）
            cur = load_json_const(PRIVATE_CONFIG_PATH, {})
            wl = body.get("qq_whitelist")
            if "qq_whitelist" in body:
                if not isinstance(wl, list) or len(wl) > 100 or                     not all(isinstance(q, str) and q.strip().isdigit() for q in wl):
                    return self._reply(400, {"ok": False, "error": "qq_whitelist 必须是QQ号字符串数组(<=100)"})
                cur["qq_whitelist"] = [q.strip() for q in wl]
            if "enabled" in body:
                cur["enabled"] = bool(body.get("enabled"))
            if "allow_all" in body:
                cur["allow_all"] = bool(body.get("allow_all"))
            if "typing_enabled" in body:
                cur["typing_enabled"] = bool(body.get("typing_enabled"))
            if "typing_seconds" in body:
                try:
                    cur["typing_seconds"] = max(1, min(10, int(body.get("typing_seconds") or 2)))
                except (TypeError, ValueError):
                    cur["typing_seconds"] = 2
            write_const(PRIVATE_CONFIG_PATH, json.dumps(cur, ensure_ascii=False, indent=2))
            return self._reply(200, {"ok": True})
        if u.path == "/api/reply-config":
            data = load_json_const(REPLY_CONFIG_PATH, {})
            if "reaction_enabled" in body:
                data["reaction_enabled"] = bool(body["reaction_enabled"])
            if "reaction_emojis" in body:
                ems = body["reaction_emojis"]
                if isinstance(ems, list):
                    data["reaction_emojis"] = [str(e) for e in ems
                                               if str(e) in C.REACT_EMOJI_IDS][:len(C.REACT_EMOJI_IDS)]
            if "reply_mode" in body:
                if body["reply_mode"] not in ("standard", "keyword", "chat"):
                    return self._reply(400, {"ok": False, "error": "reply_mode 非法"})
                data["reply_mode"] = body["reply_mode"]
            if "keywords" in body:
                kw = body["keywords"]
                if not isinstance(kw, list) or len(kw) > 50 or \
                        not all(isinstance(k, str) and k.strip() and len(k) <= 30 for k in kw):
                    return self._reply(400, {"ok": False, "error": "keywords 必须是非空字符串数组(<=50)"})
                data["keywords"] = [k.strip() for k in kw]
            if "chat_probability" in body:
                try:
                    data["chat_probability"] = min(1.0, max(0.0, float(body["chat_probability"])))
                except (TypeError, ValueError):
                    return self._reply(400, {"ok": False, "error": "chat_probability 必须是数字"})
            if "sticker_rate_enabled" in body:
                data["sticker_rate_enabled"] = bool(body["sticker_rate_enabled"])
            if "sticker_rate_prob" in body:
                try:
                    data["sticker_rate_prob"] = min(1.0, max(0.0, float(body["sticker_rate_prob"])))
                except (TypeError, ValueError):
                    return self._reply(400, {"ok": False, "error": "sticker_rate_prob 必须是数字"})
            if "sticker_menu_cap" in body:
                try:
                    data["sticker_menu_cap"] = min(200, max(
                        0, int(body["sticker_menu_cap"])))
                except (TypeError, ValueError):
                    return self._reply(400, {"ok": False, "error": "sticker_menu_cap 必须是整数"})
            # 等到了就接上后续内容（2026-12-03）：开关存布尔；时长存整数
            # （坏值回 400），int() 后钳 10–600
            if "wait_follow_enabled" in body:
                data["wait_follow_enabled"] = bool(body["wait_follow_enabled"])
            if "wait_follow_window_sec" in body:
                try:
                    data["wait_follow_window_sec"] = min(600, max(
                        10, int(body["wait_follow_window_sec"])))
                except (TypeError, ValueError):
                    return self._reply(400, {"ok": False, "error": "wait_follow_window_sec 必须是整数"})
            if "chat_interesting" in body:
                data["chat_interesting"] = bool(body["chat_interesting"])
            if "vision_enabled" in body:
                data["vision_enabled"] = bool(body["vision_enabled"])
            if "vision_mode" in body:
                data["vision_mode"] = str(body["vision_mode"] or "all")[:8]
            if "vision_prob" in body:
                try:
                    data["vision_prob"] = min(1.0, max(0.0, float(body["vision_prob"])))
                except (TypeError, ValueError):
                    pass
            if "chat_max_len" in body:
                try:
                    data["chat_max_len"] = max(0, min(500, int(body["chat_max_len"])))
                except (TypeError, ValueError):
                    pass
            if "risk_limit_image_fetch" in body:
                data["risk_limit_image_fetch"] = bool(body["risk_limit_image_fetch"])
            # 取图限频上限：int() 后钳到范围，坏值 → 默认（0 = 该项不限）
            if "risk_limit_image_fetch_per_min" in body:
                try:
                    data["risk_limit_image_fetch_per_min"] = max(0, min(
                        1000, int(body["risk_limit_image_fetch_per_min"])))
                except (TypeError, ValueError):
                    data["risk_limit_image_fetch_per_min"] = 10
            if "risk_limit_image_fetch_per_day" in body:
                try:
                    data["risk_limit_image_fetch_per_day"] = max(0, min(
                        100000, int(body["risk_limit_image_fetch_per_day"])))
                except (TypeError, ValueError):
                    data["risk_limit_image_fetch_per_day"] = 150
            if "risk_proactive_downscale" in body:
                data["risk_proactive_downscale"] = bool(body["risk_proactive_downscale"])
            if "risk_human_pace" in body:
                data["risk_human_pace"] = bool(body["risk_human_pace"])
            if "web_search_enabled" in body:
                data["web_search_enabled"] = bool(body["web_search_enabled"])
            if "abuse_guard_enabled" in body:
                data["abuse_guard_enabled"] = bool(body["abuse_guard_enabled"])
            for _feat in ("task_bridge_enabled", "remote_control_enabled",
                          "draw_enabled", "daily_review_enabled"):
                if _feat in body:
                    data[_feat] = bool(body[_feat])
            if "chat_anti_interrupt" in body:
                data["chat_anti_interrupt"] = bool(body["chat_anti_interrupt"])
            if "chat_min_interval_sec" in body:
                try:
                    data["chat_min_interval_sec"] = max(0, min(3600, int(body["chat_min_interval_sec"])))
                except (TypeError, ValueError):
                    return self._reply(400, {"ok": False, "error": "chat_min_interval_sec 必须是整数"})
            if "econ_enabled" in body:
                data["econ_enabled"] = bool(body["econ_enabled"])
                if not data["econ_enabled"]:
                    data["econ_manual"] = False
            if "econ_manual" in body:
                data["econ_manual"] = bool(body["econ_manual"])
            for _ek in ("econ_start", "econ_end"):
                if _ek in body:
                    v = str(body[_ek]).strip()
                    if not re.match(r"^([01]?\d|2[0-3]):[0-5]\d$", v):
                        return self._reply(400, {"ok": False, "error": "%s 应为 HH:MM" % _ek})
                    data[_ek] = v
            if "econ_days" in body:
                days = body["econ_days"]
                if not isinstance(days, list) or len(days) > 7 or \
                        not all(isinstance(d, int) and 0 <= d <= 6 for d in days):
                    return self._reply(400, {"ok": False, "error": "econ_days 应为 0-6 的星期数组"})
                data["econ_days"] = sorted(set(days))
            # 新模型落库时清掉旧三态/仅工作日字段
            for _old in ("econ_workdays_only", "econ_mode_override"):
                data.pop(_old, None)
            if "token_limit_enabled" in body:
                data["token_limit_enabled"] = bool(body["token_limit_enabled"])
            if "token_limit_hours" in body:
                try:
                    data["token_limit_hours"] = max(1, min(24, int(body["token_limit_hours"])))
                except (TypeError, ValueError):
                    return self._reply(400, {"ok": False, "error": "窗口应为 1-24 小时"})
            if "token_limit_max" in body:
                try:
                    data["token_limit_max"] = max(1000, min(2000000000, int(body["token_limit_max"])))
                except (TypeError, ValueError):
                    return self._reply(400, {"ok": False, "error": "上限应为 tokens 整数（≥1000）"})
            if "proactive_groups_enabled" in body:
                data["proactive_groups_enabled"] = bool(body["proactive_groups_enabled"])
            if "lean_ctx_enabled" in body:
                data["lean_ctx_enabled"] = bool(body["lean_ctx_enabled"])
            if "dyn_ctx_enabled" in body:
                data["dyn_ctx_enabled"] = bool(body["dyn_ctx_enabled"])
            # 按话题挑记忆（WP-12）：只接受 recent / keyword 两个值，
            # 别的值按 recent 存
            if "memory_recall" in body:
                _mr = str(body["memory_recall"] or "")
                data["memory_recall"] = _mr if _mr in ("recent", "keyword") else "recent"
            # 对话架构 v2 的四个开关 + 识图模型 / 每日上限
            for _v2 in C.ARCH_V2_BOOL_KEYS:
                if _v2 in body:
                    data[_v2] = bool(body[_v2])
            # 风格选项：枚举值不合法的回到默认，整数带上限
            for _mk, _allowed in C.ARCH_V2_MODES.items():
                if _mk in body:
                    _mv = str(body[_mk] or "")
                    data[_mk] = _mv if _mv in _allowed else C.ARCH_V2_DEFAULTS[_mk]
            for _ik, (_lo, _hi) in C.ARCH_V2_RANGES.items():
                if _ik in body:
                    try:
                        data[_ik] = max(_lo, min(_hi, int(body[_ik])))
                    except (TypeError, ValueError):
                        return self._reply(400, {"ok": False, "error": "历史窗口应为整数"})
            if "vision_caption_model" in body:
                # 留空就是空：不指定识图模型，按模型链的顺序找能看图的模型。
                # 以前留空会被换成某个厂商的型号（2026-11-25 改）
                _vcm = re.sub(r"[\s\"'{}\\]", "", str(body["vision_caption_model"] or ""))[:60]
                data["vision_caption_model"] = _vcm
            if "vision_caption_daily_cap" in body:
                try:
                    data["vision_caption_daily_cap"] = max(0, min(
                        5000, int(body["vision_caption_daily_cap"])))
                except (TypeError, ValueError):
                    return self._reply(400, {"ok": False, "error": "每日识图上限应为 0-5000 的整数"})
            if "wait_gate_enabled" in body:
                data["wait_gate_enabled"] = bool(body["wait_gate_enabled"])
            if "burst_merge_enabled" in body:
                data["burst_merge_enabled"] = bool(body["burst_merge_enabled"])
            if "text_img_merge_enabled" in body:
                data["text_img_merge_enabled"] = bool(body["text_img_merge_enabled"])
            if "botloop_guard_enabled" in body:
                data["botloop_guard_enabled"] = bool(body["botloop_guard_enabled"])
            if "botloop_cooldown_min" in body:
                try:
                    data["botloop_cooldown_min"] = max(10, min(1440, int(body["botloop_cooldown_min"])))
                except (TypeError, ValueError):
                    pass
            if "botloop_quiet_mode" in body:
                data["botloop_quiet_mode"] = bool(body["botloop_quiet_mode"])
            if "botloop_quiet_minutes" in body:
                try:
                    data["botloop_quiet_minutes"] = max(1, min(120, int(body["botloop_quiet_minutes"])))
                except (TypeError, ValueError):
                    data["botloop_quiet_minutes"] = 15
            if "botloop_verdict_intent" in body:
                data["botloop_verdict_intent"] = bool(body["botloop_verdict_intent"])
            # 统一工具循环（WP-07 A2a）：逐键白名单登记（tool_loop_enabled 自 2026-12-03 起默认开，其余默认关）
            if "tool_loop_enabled" in body:
                data["tool_loop_enabled"] = bool(body["tool_loop_enabled"])
            if "tool_confirm_write" in body:
                data["tool_confirm_write"] = bool(body["tool_confirm_write"])
            # D 批两个工具开关：白名单登记，保存布尔值
            if "tool_web_fetch_enabled" in body:
                data["tool_web_fetch_enabled"] = bool(body["tool_web_fetch_enabled"])
            if "tool_cross_chat_search" in body:
                data["tool_cross_chat_search"] = bool(body["tool_cross_chat_search"])
            if "tool_group_files_enabled" in body:
                data["tool_group_files_enabled"] = bool(body["tool_group_files_enabled"])
            # 精简清单（lazydoc）：白名单登记，保存布尔值
            if "tool_doc_lazy" in body:
                data["tool_doc_lazy"] = bool(body["tool_doc_lazy"])
            # 主人自然语言指令（C2b）：白名单登记，保存布尔值
            if "owner_intent_enabled" in body:
                data["owner_intent_enabled"] = bool(body["owner_intent_enabled"])
            if "proactive_private_enabled" in body:
                data["proactive_private_enabled"] = bool(body["proactive_private_enabled"])
            for _nk in ("nudge_delay_min_sec", "nudge_delay_max_sec"):
                if _nk in body:
                    try:
                        data[_nk] = max(30, min(1800, int(body[_nk])))
                    except (TypeError, ValueError):
                        return self._reply(400, {"ok": False, "error": _nk + " 应为 30-1800 秒"})
            if "nudge_max_strikes" in body:
                try:
                    data["nudge_max_strikes"] = max(1, min(5, int(body["nudge_max_strikes"])))
                except (TypeError, ValueError):
                    return self._reply(400, {"ok": False, "error": "追问次数应为 1-5"})
            if "proactive_hourly_cap" in body:
                try:
                    data["proactive_hourly_cap"] = max(0, min(60, int(body["proactive_hourly_cap"])))
                except (TypeError, ValueError):
                    return self._reply(400, {"ok": False, "error": "总量上限应为 0-60 整数（0=不限）"})
            for _pk in ("env_pulse_enabled", "member_profiles_enabled",
                        "bili_scroll_enabled", "bili_share_enabled",
                        "nudge_enabled", "nudge_group_enabled"):
                if _pk in body:
                    data[_pk] = bool(body[_pk])
            if "bili_scroll_window_min" in body:
                try:
                    data["bili_scroll_window_min"] = max(30, min(1440, int(body["bili_scroll_window_min"])))
                except (TypeError, ValueError):
                    return self._reply(400, {"ok": False, "error": "周期应为 30-1440 分钟"})
            if "bili_scroll_keywords" in body:
                data["bili_scroll_keywords"] = str(body["bili_scroll_keywords"])[:120]
            for _pk in ("proactive_groups_probability", "proactive_private_probability"):
                if _pk in body:
                    try:
                        data[_pk] = min(1.0, max(0.0, float(body[_pk])))
                    except (TypeError, ValueError):
                        return self._reply(400, {"ok": False, "error": "概率应为 0-1 数字"})
            for _pk in ("proactive_groups_min_interval_sec", "proactive_private_min_interval_sec"):
                if _pk in body:
                    try:
                        data[_pk] = max(300, min(86400, int(body[_pk])))
                    except (TypeError, ValueError):
                        return self._reply(400, {"ok": False, "error": "间隔应为 300-86400 秒"})
            for _pk in ("proactive_groups_silent_start", "proactive_groups_silent_end",
                        "proactive_private_silent_start", "proactive_private_silent_end"):
                if _pk in body:
                    v = str(body[_pk]).strip()
                    if v and not re.match(r"^([01]?\d|2[0-3]):[0-5]\d$", v):
                        return self._reply(400, {"ok": False, "error": "%s 应为 HH:MM 或空" % _pk})
                    data[_pk] = v
            for _old in ("proactive_probability", "proactive_min_interval_sec"):
                data.pop(_old, None)
            write_const(REPLY_CONFIG_PATH, json.dumps(data, ensure_ascii=False, indent=2))
            return self._reply(200, {"ok": True})
        if u.path == "/api/personas/save":
            name = str(body.get("name", "")).strip()
            text = str(body.get("text", ""))[:20000]
            if not name or name.startswith("_") or len(name) > 40 or "\n" in name:
                return self._reply(400, {"ok": False, "error": "人设名非法（禁下划线开头，<=40字，不含换行）"})
            data = load_json_const(PERSONA_COLLECTION_PATH, {})
            data[name] = text
            write_const(PERSONA_COLLECTION_PATH, json.dumps(data, ensure_ascii=False, indent=2))
            return self._reply(200, {"ok": True})
        if u.path == "/api/persona-routes/save":
            routes = body.get("routes")
            if not isinstance(routes, list) or len(routes) > 100:
                return self._reply(400, {"ok": False, "error": "routes 应为 <=100 条的数组"})
            coll = load_json_const(PERSONA_COLLECTION_PATH, {})
            cleaned = []
            seen = set()
            for r in routes:
                if not isinstance(r, dict):
                    continue
                key = str(r.get("key", "")).strip()
                persona = str(r.get("persona", "")).strip()
                if key not in ("group:", "private:"):
                    m = re.match(r"^(group|private):(\d{5,12})$", key)
                    if not m:
                        return self._reply(400, {"ok": False,
                                                 "error": "路由 key 非法: %s" % key[:40]})
                if key.startswith("_") or persona.startswith("_"):
                    return self._reply(400, {"ok": False, "error": "键/人设名非法"})
                if persona not in coll:
                    return self._reply(400, {"ok": False,
                                             "error": "人设不存在: %s" % persona[:40]})
                if key in seen:
                    continue
                seen.add(key)
                cleaned.append({"key": key, "persona": persona})
            try:
                write_const(PERSONA_ROUTES_PATH, json.dumps(
                    {"routes": cleaned}, ensure_ascii=False, indent=2))
                return self._reply(200, {"ok": True, "count": len(cleaned)})
            except OSError as e:
                return self._reply(500, {"ok": False, "error": repr(e)})
        if u.path == "/api/personas/rename":
            import re as _re
            _bad_seg = _re.compile(r'[/:*?"<>|\x00]')
            name = str(body.get("name", "")).strip()
            new_name = str(body.get("new_name", "")).strip()
            bad = _bad_seg.search(new_name) if new_name else True
            if (not name or not new_name or bad or new_name.startswith("_")
                    or len(new_name) > 40 or "\n" in new_name):
                return self._reply(400, {"ok": False,
                                         "error": "新人设名非法（禁下划线开头/特殊字符，<=40字）"})
            data = load_json_const(PERSONA_COLLECTION_PATH, {})
            if name not in data or name.startswith("_"):
                return self._reply(400, {"ok": False, "error": "人设不存在"})
            if new_name in data:
                return self._reply(400, {"ok": False, "error": "已存在同名人设"})
            new_coll = {}
            for k, v in data.items():
                if k == name:
                    new_coll[new_name] = v
                elif k == "_active":
                    new_coll[k] = new_name if v == name else v
                else:
                    new_coll[k] = v
            write_const(PERSONA_COLLECTION_PATH,
                        json.dumps(new_coll, ensure_ascii=False, indent=2))
            moved = []
            ev = load_json_const(EVOLVED_PATH, {})
            if isinstance(ev, dict) and name in ev:
                new_ev = {}
                for k, v in ev.items():
                    new_ev[new_name if k == name else k] = v
                write_const(EVOLVED_PATH, json.dumps(new_ev, ensure_ascii=False, indent=2))
                moved.append("自进化风格")
            st = load_json_const(STICKERS_PATH, {})
            if isinstance(st, dict) and isinstance(st.get(name), dict):
                new_st = {}
                for k, v in st.items():
                    new_st[new_name if k == name else k] = v
                entry = new_st[new_name]
                for it in entry.get("items", []):
                    f = str(it.get("file", ""))
                    if f.startswith(name + "/"):
                        it["file"] = new_name + f[len(name):]
                old_dir = STICKERS_ROOT / name
                if old_dir.is_dir():
                    try:
                        os.rename(str(old_dir), str(STICKERS_ROOT / new_name))
                    except OSError:
                        pass
                write_const(STICKERS_PATH, json.dumps(new_st, ensure_ascii=False, indent=2))
                moved.append("专属表情库")
            # 分对象人设路由同步改名
            rd = load_json_const(PERSONA_ROUTES_PATH, {})
            rr = rd.get("routes") if isinstance(rd, dict) else []
            hit = False
            for r in (rr or []):
                if isinstance(r, dict) and r.get("persona") == name:
                    r["persona"] = new_name
                    hit = True
            if hit:
                write_const(PERSONA_ROUTES_PATH, json.dumps(
                    {"routes": rr}, ensure_ascii=False, indent=2))
                moved.append("分对象人设路由")
            return self._reply(200, {"ok": True, "renamed": new_name,
                                     "moved": moved})
        if u.path == "/api/personas/switch":
            name = str(body.get("name", "")).strip()
            data = load_json_const(PERSONA_COLLECTION_PATH, {})
            if not name or name not in data:
                return self._reply(400, {"ok": False, "error": "人设不存在"})
            data["_active"] = name
            write_const(PERSONA_COLLECTION_PATH, json.dumps(data, ensure_ascii=False, indent=2))
            return self._reply(200, {"ok": True, "active": name})
        if u.path == "/api/personas/delete":
            name = str(body.get("name", "")).strip()
            data = load_json_const(PERSONA_COLLECTION_PATH, {})
            if name.startswith("_"):
                return self._reply(400, {"ok": False, "error": "不能删除保留项"})
            if name not in data:
                return self._reply(400, {"ok": False, "error": "人设不存在"})
            if str(data.get("_active", "")) == name:
                return self._reply(400, {"ok": False, "error": "该人设正在使用，请先切换到其他设"})
            del data[name]
            write_const(PERSONA_COLLECTION_PATH, json.dumps(data, ensure_ascii=False, indent=2))
            # 分对象人设清理：删掉指向该人设的路由，防悬空（这些对象自动回落全局激活人设）
            try:
                rd = load_json_const(PERSONA_ROUTES_PATH, {})
                routes = rd.get("routes") if isinstance(rd, dict) else []
                kept = [r for r in (routes or [])
                        if not (isinstance(r, dict) and r.get("persona") == name)]
                if len(kept) != len(routes or []):
                    write_const(PERSONA_ROUTES_PATH, json.dumps(
                        {"routes": kept}, ensure_ascii=False, indent=2))
            except OSError:
                pass
            return self._reply(200, {"ok": True})
        if u.path == "/api/app-config":
            cfg_in = body
            cleaned = {}
            if "bot_qq" in cfg_in:
                v = str(cfg_in["bot_qq"]).strip()
                if v and not v.isdigit():
                    return self._reply(400, {"ok": False, "error": "机器人 QQ 必须是数字"})
                cleaned["bot_qq"] = v
            for k in ("bot_name_enabled", "owner_name_enabled"):
                if k in cfg_in:
                    cleaned[k] = bool(cfg_in[k])
            for k in ("bot_name_value", "owner_name_value"):
                if k in cfg_in:
                    cleaned[k] = str(cfg_in[k]).strip()[:12]
            if "owner_qq" in cfg_in:
                ov = str(cfg_in["owner_qq"]).strip()
                if ov and not ov.isdigit():
                    return self._reply(400, {"ok": False, "error": "主人 QQ 必须是数字"})
                cleaned["owner_qq"] = ov
            if "qqnt_dir" in cfg_in:
                cleaned["qqnt_dir"] = str(cfg_in["qqnt_dir"]).strip()
            if "protocol_backend" in cfg_in:
                pb = str(cfg_in["protocol_backend"]).strip()
                if pb not in S.PROTOCOL_BACKENDS:
                    return self._reply(400, {"ok": False, "error": "未知的协议框架"})
                cleaned["protocol_backend"] = pb
            if "onebot_ws_url" in cfg_in:
                owu = str(cfg_in["onebot_ws_url"]).strip()[:240]
                if owu and not owu.startswith(("ws://", "wss://")):
                    owu = "ws://" + owu
                cleaned["onebot_ws_url"] = owu
            if "onebot_media_mode" in cfg_in:
                mm = str(cfg_in["onebot_media_mode"]).strip().lower()
                if mm in ("auto", "base64", "file"):
                    cleaned["onebot_media_mode"] = mm
            if "snowluma_host" in cfg_in:
                sh = str(cfg_in["snowluma_host"]).strip()[:120]
                cleaned["snowluma_host"] = sh or "127.0.0.1"
            if "snowluma_vnc_passwd" in cfg_in:
                cleaned["snowluma_vnc_passwd"] = str(cfg_in["snowluma_vnc_passwd"]).strip()[:64]
            if "snowluma_image" in cfg_in:
                cleaned["snowluma_image"] = str(cfg_in["snowluma_image"]).strip()[:160] or "motricseven7/snowluma:latest"
            if "snowluma_container" in cfg_in:
                cleaned["snowluma_container"] = re.sub(r"[^A-Za-z0-9_.-]", "", str(cfg_in["snowluma_container"]).strip())[:64] or "agy-snowluma"
            if "snowluma_autostart_container" in cfg_in:
                cleaned["snowluma_autostart_container"] = bool(cfg_in["snowluma_autostart_container"])
            if "allow_local_api" in cfg_in:
                cleaned["allow_local_api"] = bool(cfg_in["allow_local_api"])
            if "image_provider" in cfg_in:
                ip = str(cfg_in["image_provider"]).strip().lower()
                if ip in ("auto", "aistudio", "gemini", "openai", "zhipu", "custom"):
                    cleaned["image_provider"] = ip
            if "image_model" in cfg_in:
                cleaned["image_model"] = str(cfg_in["image_model"]).strip()[:80]
            if "image_base_url" in cfg_in:
                cleaned["image_base_url"] = str(cfg_in["image_base_url"]).strip()[:240]
            if "search_provider" in cfg_in:
                sp = str(cfg_in["search_provider"]).strip().lower()
                if sp in ("auto", "aistudio", "gemini", "zhipu", "bing"):
                    cleaned["search_provider"] = sp
            if "llonebot_dir" in cfg_in:
                cleaned["llonebot_dir"] = str(cfg_in["llonebot_dir"]).strip()
            for k in ("napcat_ws_port", "llonebot_ws_port", "mock_ws_port",
                      "mock_api_port", "snowluma_ws_port", "snowluma_http_port",
                      "snowluma_webui_port", "snowluma_novnc_port",
                      "daemon_port", "agent_admin_port", "ui_port"):
                if k in cfg_in:
                    try:
                        port = int(cfg_in[k])
                        if not (1024 <= port <= 65535):
                            raise ValueError
                        cleaned[k] = port
                    except (TypeError, ValueError):
                        return self._reply(400, {"ok": False, "error": "%s 必须是 1024-65535" % k})
            if "device_ctrl_enabled" in cfg_in:
                cleaned["device_ctrl_enabled"] = bool(cfg_in["device_ctrl_enabled"])
            if "device_ctrl_2fa" in cfg_in:
                cleaned["device_ctrl_2fa"] = bool(cfg_in["device_ctrl_2fa"])
            if "owner_auth_code_enabled" in cfg_in:
                cleaned["owner_auth_code_enabled"] = bool(cfg_in["owner_auth_code_enabled"])
            # 自进化（WP-13）：反馈总开关＋生效封顶；顺带修复既有缺陷——
            # 「保留上限 / 注入条数」两个键此前不在白名单里，自进化卡上那两个
            # 输入框保存的值一直被静默丢弃（取整、钳范围、坏值回默认）
            if "evolve_feedback_enabled" in cfg_in:
                cleaned["evolve_feedback_enabled"] = bool(cfg_in["evolve_feedback_enabled"])
            if "evolved_max_notes" in cfg_in:
                try:
                    cleaned["evolved_max_notes"] = max(30, min(300, int(cfg_in["evolved_max_notes"])))
                except (TypeError, ValueError):
                    cleaned["evolved_max_notes"] = 30
            if "evolved_inject_notes" in cfg_in:
                try:
                    cleaned["evolved_inject_notes"] = max(4, min(40, int(cfg_in["evolved_inject_notes"])))
                except (TypeError, ValueError):
                    cleaned["evolved_inject_notes"] = 12
            if "evolved_active_max" in cfg_in:
                try:
                    cleaned["evolved_active_max"] = max(20, min(100, int(cfg_in["evolved_active_max"])))
                except (TypeError, ValueError):
                    cleaned["evolved_active_max"] = 20
            if "device_ctrl_protected_dirs" in cfg_in:
                dirs = cfg_in["device_ctrl_protected_dirs"]
                if not isinstance(dirs, list) or len(dirs) > 20:
                    return self._reply(400, {"ok": False, "error": "保护目录列表非法"})
                cleaned["device_ctrl_protected_dirs"] = [
                    str(x).strip()[:260] for x in dirs if str(x).strip()]
            if "timezone" in cfg_in:
                cleaned["timezone"] = str(cfg_in["timezone"]).strip()[:50]
            if "owner_bilibili_uid" in cfg_in:
                uid = str(cfg_in["owner_bilibili_uid"]).strip()
                cleaned["owner_bilibili_uid"] = uid if uid.isdigit() and len(uid) <= 12 else ""
            for k in ("review_time", "backup_time"):
                if k in cfg_in:
                    v = str(cfg_in[k]).strip()
                    cleaned[k] = v if len(v) == 5 and v[2] == ":" and v[:2].isdigit() and v[3:].isdigit() else ""
            for k in ("backup_enabled", "sched_pause_enabled", "watchdog_enabled",
                      "qq_version_lock", "qq_status_auto", "zcode_bridge_enabled",
                      "zcode_handoff_enabled", "zcode_return_enabled",
                      "zcode_notify_enabled", "zcode_reports_enabled",
                      "zcode_sticker_enabled", "zcode_watch_enabled",
                      "zcode_cron_enabled", "zcode_context_enabled",
                      "ui_allow_sandbox_cors",
                      "device_ctrl_actions", "device_ctrl_open_allow_exe"):
                if k in cfg_in:
                    cleaned[k] = bool(cfg_in[k])
            if "backup_dir" in cfg_in:
                cleaned["backup_dir"] = str(cfg_in["backup_dir"]).strip()[:260]
            if "logs_dir" in cfg_in:
                cleaned["logs_dir"] = str(cfg_in["logs_dir"]).strip()[:260]
            if "logs_autoclean_enabled" in cfg_in:
                cleaned["logs_autoclean_enabled"] = bool(cfg_in["logs_autoclean_enabled"])
            if "logs_keep_days" in cfg_in:
                try:
                    cleaned["logs_keep_days"] = max(1, min(365, int(cfg_in["logs_keep_days"])))
                except (TypeError, ValueError):
                    return self._reply(400, {"ok": False, "error": "日志保留天数应为 1-365 整数"})
            if "agent_workers" in cfg_in:
                try:
                    cleaned["agent_workers"] = max(1, min(8, int(cfg_in["agent_workers"])))
                except (TypeError, ValueError):
                    return self._reply(400, {"ok": False, "error": "并发会话数应为 1-8 整数"})
            if "api_proxy" in cfg_in:
                px = str(cfg_in["api_proxy"]).strip()[:120]
                if px and px == _mask_url_cred(
                        str(C.load_app_config().get("api_proxy") or "")):
                    pass  # 打码串原样提交 = 用户没改（页面已不回原值），保持原值不写
                elif px:
                    if "//" not in px:
                        px = "http://" + px
                    up = urllib.parse.urlsplit(px)
                    if up.scheme not in ("http", "https") or not up.hostname:
                        return self._reply(400, {"ok": False, "error": "代理格式应为 host:port 或 http://host:port"})
                    cleaned["api_proxy"] = px
                else:
                    cleaned["api_proxy"] = ""  # 留空 = 直连（清空，语义不变）
            for k in ("backup_keep_days", "backup_keep_copies"):
                if k in cfg_in:
                    try:
                        cleaned[k] = max(1, min(365, int(cfg_in[k])))
                    except (TypeError, ValueError):
                        pass
            if "backup_excluded" in cfg_in:
                valid = {g["group"] for g in C.BACKUP_GROUPS}
                cleaned["backup_excluded"] = [str(x) for x in
                                              (cfg_in["backup_excluded"] or [])
                                              if str(x) in valid][:len(valid)]
            if "update_check" in cfg_in:
                cleaned["update_check"] = bool(cfg_in["update_check"])
            if "update_repo" in cfg_in:
                rp = str(cfg_in["update_repo"]).strip()[:120]
                if rp and (rp.count("/") != 1 or any(c in rp for c in " \t\\?#")):
                    return self._reply(400, {"ok": False, "error": "更新源格式应为 owner/name"})
                cleaned["update_repo"] = rp or C.DEFAULT_UPDATE_REPO
            if "update_token" in cfg_in:
                tv = str(cfg_in["update_token"]).strip()
                if tv != "***":  # 占位符 = 用户没改（页面已不回原值），保持原值不写
                    if len(tv) > 300 or any(c.isspace() for c in tv):
                        return self._reply(400, {"ok": False, "error": "GitHub Token 格式异常"})
                    cleaned["update_token"] = tv
            if "update_skip_version" in cfg_in:
                cleaned["update_skip_version"] = str(
                    cfg_in["update_skip_version"]).strip()[:20]
            if "update_mirror" in cfg_in:
                mv = str(cfg_in["update_mirror"]).strip()[:160] or "auto"
                if mv not in ("auto", "off"):
                    if not mv.startswith("https://"):
                        return self._reply(400, {"ok": False,
                                                 "error": "加速镜像必须是 https:// 开头"})
                    if not mv.endswith("/"):
                        mv += "/"
                cleaned["update_mirror"] = mv
            if "user_blacklist" in cfg_in:
                bl = cfg_in["user_blacklist"]
                if not isinstance(bl, list) or len(bl) > 200:
                    return self._reply(400, {"ok": False, "error": "黑名单列表非法（最多 200 个）"})
                out_bl, seen = [], set()
                for x in bl:
                    v = str(x).strip()
                    if not v:
                        continue
                    if not v.isdigit() or not (5 <= len(v) <= 12):
                        return self._reply(400, {"ok": False, "error": "黑名单里的 %r 不是合法 QQ 号" % v[:14]})
                    if v not in seen:
                        seen.add(v)
                        out_bl.append(v)
                cleaned["user_blacklist"] = out_bl
            if "weather_city" in cfg_in:
                wc = re.sub(r"[\r\n\t]", "", str(cfg_in["weather_city"]).strip())[:30]
                cleaned["weather_city"] = wc
            for k in ("sched_pause_start", "sched_pause_end"):
                if k in cfg_in:
                    v = str(cfg_in[k]).strip()
                    cleaned[k] = v if len(v) == 5 and v[2] == ":" and v[:2].isdigit() and v[3:].isdigit() else ""
            if "watchdog_mode" in cfg_in:
                cleaned["watchdog_mode"] = "alert" if str(cfg_in["watchdog_mode"]) == "alert" else "auto"
            if "watchdog_interval" in cfg_in:
                try:
                    cleaned["watchdog_interval"] = max(60, min(600, int(cfg_in["watchdog_interval"])))
                except (TypeError, ValueError):
                    pass
            if "auto_power_on" in cfg_in:
                cleaned["auto_power_on"] = bool(cfg_in["auto_power_on"])
            if "close_action" in cfg_in:
                if cfg_in["close_action"] not in ("tray", "exit_app", "exit_all"):
                    return self._reply(400, {"ok": False, "error": "close_action 非法"})
                cleaned["close_action"] = cfg_in["close_action"]
            merged = C.save_app_config(cleaned)
            # 回包同样不回密钥原值（与 GET 同一套打码规则）
            pub = dict(merged)
            pub.pop("update_token", None)
            pub["update_token_set"] = _secret_set(merged.get("update_token"))
            pub["api_proxy"] = _mask_url_cred(merged.get("api_proxy"))
            return self._reply(200, {"ok": True, **pub})
        if u.path == "/api/apikey":
            key = str(body.get("key", "")).strip()
            if not key or len(key) > 200 or any(c.isspace() for c in key):
                return self._reply(400, {"ok": False, "error": "key 格式异常"})
            (pathlib.Path(API_KEY_PATH)).write_text(key, encoding="utf-8")
            return self._reply(200, {"ok": True})
        if u.path == "/api/autostart":
            enable = bool(body.get("enable"))
            ok, msg = S.set_autostart(enable)
            return self._reply(200 if ok else 400, {"ok": ok, "message": msg,
                                                    "enabled": enable})
        if u.path == "/api/switch-account":
            new_qq = str(body.get("qq") or "").strip()
            if not new_qq.isdigit() or not (5 <= len(new_qq) <= 12):
                return self._reply(400, {"ok": False, "error": "QQ 号格式不对"})
            with _boot_lock:
                if _boot_state["running"]:
                    return self._reply(200, {"ok": False, "started": False,
                                             "error": "有启动/切换任务正在进行，稍后再试"})
            cfg = C.load_app_config()
            old_qq = str(cfg.get("bot_qq") or "").strip()
            if new_qq == old_qq:
                return self._reply(200, {"ok": False,
                                         "error": "和当前登录的机器人 QQ 相同，无需切换"})
            C.save_app_config({"bot_qq": new_qq})
            with _boot_lock:
                _boot_state.update({"running": True, "done": False, "failed": False,
                                    "started_at": time.time(), "steps": [],
                                    "final": ""})

            def _run_switch():
                try:
                    def on_note(step):
                        with _boot_lock:
                            _boot_state["steps"].append(
                                {"ts": time.time(), **{k: step.get(k) for k in
                                 ("component", "ok", "message", "progress")}})
                    on_note({"component": "switch", "ok": None,
                             "message": "已保存新机器人 QQ %s，正在停止旧账号 %s…"
                                        % (new_qq, old_qq or "?")})
                    for note in S.power_off(cfg, include_napcat=True):
                        on_note({"component": "napcat", "ok": None,
                                 "message": "停止：%s" % note.get("message", "")})
                    time.sleep(2)
                    on_note({"component": "switch", "ok": None,
                             "message": "正在用新账号 %s 启动（本机登录过则快速登录，否则弹二维码扫码）…" % new_qq})
                    S.power_on(C.load_app_config(), on_note=on_note)
                    with _boot_lock:
                        _boot_state["done"] = True
                        hard_fail = [s for s in _boot_state["steps"]
                                     if s.get("ok") is False and not s.get("progress")]
                        _boot_state["failed"] = bool(hard_fail)
                        _boot_state["final"] = ("账号切换完成（存在失败项，看下方日志）"
                                                if hard_fail else
                                                "账号切换完成：现在登录的是 %s" % new_qq)
                    on_note({"component": "switch", "ok": True,
                             "message": "新账号登录后 NapCat 会更换登录密钥——"
                                        "本页「NapCat 登录密钥」卡片自动读取实时值，"
                                        "无需手动处理"})
                except Exception as e:
                    with _boot_lock:
                        _boot_state["done"] = True
                        _boot_state["failed"] = True
                        _boot_state["final"] = "切换异常：%r" % e
                finally:
                    with _boot_lock:
                        _boot_state["running"] = False

            threading.Thread(target=_run_switch, daemon=True).start()
            return self._reply(200, {"ok": True, "started": True, "qq": new_qq})
        if u.path == "/api/power/on":
            with _boot_lock:
                if _boot_state["running"]:
                    return self._reply(200, {"ok": True, "started": False,
                                             "note": "启动任务已在进行中，见状态页启动日志"})
            cfg = C.load_app_config()
            components = S.worker_components(cfg)
            errors = S.startup_port_errors(cfg, components)
            if errors:
                return self._reply(409, {"ok": False, "error": "；".join(message for _, message in errors)})
            daemon = proxy_get("daemon", _daemon_port(), "/status", read_const(TOKEN_PATH))
            if daemon.get("ws_connected") and all(S.service_pid(kind, cfg) for kind in components):
                return self._reply(200, {"ok": True, "started": False,
                                         "note": "机器人已在运行，无需重复启动"})
            with _boot_lock:
                _boot_state.update({"running": True, "done": False, "failed": False,
                                    "started_at": time.time(), "steps": [],
                                    "final": ""})
                state = dict(_boot_state)

            def _run():
                try:
                    def on_note(step):
                        with _boot_lock:
                            _boot_state["steps"].append(
                                {"ts": time.time(), **{k: step.get(k) for k in
                                 ("component", "ok", "message", "progress")}})
                    S.power_on(C.load_app_config(), on_note=on_note)
                    with _boot_lock:
                        _boot_state["done"] = True
                        hard_fail = [s for s in _boot_state["steps"]
                                     if s.get("ok") is False and not s.get("progress")]
                        _boot_state["failed"] = bool(hard_fail)
                        if hard_fail:
                            # 结论直接携带失败原因（取前两条，去重），不再只说「存在失败项」
                            seen, msgs = set(), []
                            for s in hard_fail:
                                m = str(s.get("message") or "").strip()
                                if m and m not in seen:
                                    seen.add(m)
                                    msgs.append(m)
                            summary = "；".join(m[:90] for m in msgs[:2])
                            if len(msgs) > 2:
                                summary += "（共 %d 项，详见下方日志）" % len(msgs)
                            _boot_state["final"] = "启动失败：" + summary
                        else:
                            _boot_state["final"] = "启动完成"
                        _boot_state_persist()
                except Exception as e:
                    with _boot_lock:
                        _boot_state["done"] = True
                        _boot_state["failed"] = True
                        _boot_state["final"] = "启动异常：%r" % e
                        _boot_state_persist()
                finally:
                    with _boot_lock:
                        _boot_state["running"] = False

            threading.Thread(target=_run, daemon=True).start()
            return self._reply(200, {"ok": True, "started": True})
        if u.path == "/api/power/off":
            cfg = C.load_app_config()
            notes = S.power_off(cfg, include_napcat=bool(body.get("include_napcat")))
            with _boot_lock:
                _boot_state["steps"].append({
                    "ts": time.time(), "component": "power", "ok": True,
                    "message": "手动停止：" + "；".join(
                        "%s %s" % (n.get("component", "?"), n.get("message", ""))
                        for n in notes)[:160]})
                _boot_state.update({"running": False, "done": True, "failed": False,
                                    "final": "已手动停止"})
            return self._reply(200, {"ok": True, "notes": notes})
        if u.path == "/api/stickers/upload":
            import base64
            import uuid as _uuid
            pool = str(body.get("pool", "_global")).strip()
            if pool != "_global" and not _sticker_pool_ok(pool):
                return self._reply(400, {"ok": False,
                                         "error": "库名非法：不能用 / \\ : * ? \" < > | 和 .."})
            filename = str(body.get("filename", "img.jpg"))
            ext = os.path.splitext(filename)[1].lower()
            if ext not in (".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"):
                return self._reply(400, {"ok": False, "error": "仅支持图片格式"})
            try:
                raw = base64.b64decode(str(body.get("data_b64", "")), validate=False)
            except (ValueError, TypeError):
                return self._reply(400, {"ok": False, "error": "数据解码失败"})
            if not raw or len(raw) > 8 * 1024 * 1024:
                return self._reply(400, {"ok": False, "error": "图片为空或超过 8MB"})
            subdir = pathlib.Path(STICKERS_ROOT) if pool == "_global" \
                else pathlib.Path(STICKERS_ROOT) / pool
            subdir.mkdir(parents=True, exist_ok=True)
            name = "st_%s%s" % (_uuid.uuid4().hex[:12], ext)
            (subdir / name).write_bytes(raw)
            data = load_json_const(STICKERS_PATH, {})
            if not isinstance(data, dict):
                data = {}
            entry = data.get(pool)
            if not isinstance(entry, dict):
                entry = {"next_id": 1, "items": []}
                data[pool] = entry
            sid = int(entry.get("next_id", 1))
            entry["next_id"] = sid + 1
            entry["items"].append({
                "id": sid,
                "file": (name if pool == "_global" else pool + "/" + name),
                "pool": "" if pool == "_global" else pool,
                "tags": [t.strip() for t in str(body.get("tags", "")).split(",") if t.strip()][:10],
                "desc": str(body.get("desc", ""))[:100], "uses": 0,
                "added": int(time.time())})
            write_const(STICKERS_PATH, json.dumps(data, ensure_ascii=False, indent=2))
            return self._reply(200, {"ok": True, "id": sid})
        if u.path == "/api/stickers/fav-toggle":
            data = load_json_const(STICKERS_PATH, {})
            if not isinstance(data, dict):
                data = {}
            settings = data.get("_settings")
            if not isinstance(settings, dict):
                settings = {}
                data["_settings"] = settings
            settings["fav_enabled"] = bool(body.get("enabled", True))
            write_const(STICKERS_PATH, json.dumps(data, ensure_ascii=False, indent=2))
            return self._reply(200, {"ok": True,
                                     "fav_enabled": settings["fav_enabled"]})
        if u.path == "/api/stickers/sync-qq":
            # 池名来自请求体（远端只回图片 URL，文件名自生成），与 upload 同一把尺
            pool = str(body.get("pool", "_global")).strip() or "_global"
            if pool != "_global" and not _sticker_pool_ok(pool):
                return self._reply(400, {"ok": False,
                                         "error": "库名非法：不能用 / \\ : * ? \" < > | 和 .."})
            try:
                count = max(1, min(int(body.get("count", 100)), 300))
            except (TypeError, ValueError):
                count = 100
            try:
                added, failed, total = sync_qq_favorite_stickers(pool, count)
                return self._reply(200, {"ok": True, "added": added,
                                         "failed": failed, "fetched": total})
            except Exception as e:
                return self._reply(400, {"ok": False, "error": repr(e)})
        if u.path == "/api/stickers-sync":
            # 同步当前表情库到指定表情库（合并：已有的跳过，不删不覆盖）
            try:
                copied, skipped, missing = stickers_sync_pools(
                    body.get("from"), body.get("to"))
            except ValueError as e:
                return self._reply(400, {"ok": False, "error": str(e)})
            except Exception as e:
                return self._reply(400, {"ok": False, "error": repr(e)})
            return self._reply(200, {"ok": True, "copied": copied,
                                     "skipped": skipped, "missing": missing})
        if u.path == "/api/stickers/update":
            pool = str(body.get("pool", "_global")).strip() or "_global"
            sid = body.get("id")
            data = load_json_const(STICKERS_PATH, {})
            entry = data.get(pool) if isinstance(data, dict) else None
            if not isinstance(entry, dict):
                return self._reply(400, {"ok": False, "error": "库不存在"})
            for it in entry.get("items", []):
                if it.get("id") == sid:
                    if "desc" in body:
                        it["desc"] = str(body.get("desc", ""))[:200]
                    if "tags" in body:
                        tg = body.get("tags")
                        if isinstance(tg, list):
                            it["tags"] = [str(t).strip() for t in tg if str(t).strip()][:15]
                    write_const(STICKERS_PATH, json.dumps(data, ensure_ascii=False, indent=2))
                    return self._reply(200, {"ok": True})
            return self._reply(400, {"ok": False, "error": "条目不存在"})
        if u.path == "/api/stickers/delete":
            pool = str(body.get("pool", "_global")).strip() or "_global"
            sid = body.get("id")
            data = load_json_const(STICKERS_PATH, {})
            entry = data.get(pool) if isinstance(data, dict) else None
            if not isinstance(entry, dict):
                return self._reply(400, {"ok": False, "error": "库不存在"})
            for i, it in enumerate(entry.get("items", [])):
                if it.get("id") == sid:
                    entry["items"].pop(i)
                    try:
                        (pathlib.Path(STICKERS_ROOT) / str(it.get("file", "x"))).unlink()
                    except OSError:
                        pass
                    write_const(STICKERS_PATH, json.dumps(data, ensure_ascii=False, indent=2))
                    return self._reply(200, {"ok": True})
            return self._reply(400, {"ok": False, "error": "条目不存在"})
        if u.path == "/api/personas/global":
            data = load_json_const(PERSONA_COLLECTION_PATH, {})
            data["_global"] = str(body.get("text", ""))[:20000]
            write_const(PERSONA_COLLECTION_PATH, json.dumps(data, ensure_ascii=False, indent=2))
            return self._reply(200, {"ok": True})
        if u.path == "/api/cache/clean":
            # 缓存清理（回收站）；keys 由 UI 二次确认后传入
            keys = body.get("keys") or []
            if not isinstance(keys, list) or len(keys) > 10:
                return self._reply(400, {"ok": False, "error": "参数非法"})
            return self._reply(200, S.cache_clean(keys))
        if u.path == "/api/voice/config":
            # 保存语音回复配置（reply_config.voice）
            import qq_tts as _T
            v = body.get("voice")
            if not isinstance(v, dict):
                return self._reply(400, {"ok": False, "error": "参数非法"})
            _cur = _T.voice_cfg()
            # 密钥不回传页面后，表单拿不到原值：空串 / 占位符 "***" / 没带键
            # 都表示保持原值（不覆盖）；只有显式填了新值才写。
            # 显式清除走 <键名>_clear=1（如 zhipu_key_clear）：写成空串退回
            # 「复用主 Key」；清除标志只作用于本次保存，不落盘
            _keys_in = {}
            for _k in ("zhipu_key", "sf_key", "custom_key"):
                if v.get(_k + "_clear"):
                    _keys_in[_k] = ""
                    continue
                _sv = str(v.get(_k) or "")
                _keys_in[_k] = _sv[:128] if (_sv.strip() and _sv.strip() != "***") \
                    else str(_cur.get(_k) or "")[:128]
            _cb_cur = str(_cur.get("custom_base") or "")
            _cb_in = str(v.get("custom_base") or "")[:200]
            if _cb_in == _mask_url_cred(_cb_cur):
                _cb_in = _cb_cur[:200]  # 提交打码串 = 用户没改，保持原值（空串=清空，语义不变）
            clean = {
                "enabled": bool(v.get("enabled")),
                "provider": str(v.get("provider") or "aistudio")[:16],
                "mode": str(v.get("mode") or "keyword")[:12],
                "group_enabled": bool(v.get("group_enabled")),
                "private_enabled": bool(v.get("private_enabled", True)),
                "with_text": bool(v.get("with_text")),
                "keywords": [str(x).strip()[:20] for x in (v.get("keywords") or [])
                             if str(x).strip()][:8],
                "prob": min(1.0, max(0.0, float(v.get("prob") or 0))),
                "aistudio_voice": str(v.get("aistudio_voice") or _cur.get("aistudio_voice") or "Kore")[:48],
                "aistudio_model": str(v.get("aistudio_model") or _cur.get("aistudio_model") or "gemini-3.8-flash-tts")[:64],
                "aistudio_style": str(v.get("aistudio_style") if "aistudio_style" in v else (_cur.get("aistudio_style") or ""))[:80],
                "openai_voice": str(v.get("openai_voice") or _cur.get("openai_voice") or "nova")[:48],
                "openai_model": str(v.get("openai_model") or _cur.get("openai_model") or "tts-1")[:64],
                "edge_voice": str(v.get("edge_voice") or "zh-CN-XiaoxiaoNeural")[:48],
                "zhipu_voice": str(v.get("zhipu_voice") or "")[:48],
                "zhipu_speaker_id": str(v.get("zhipu_speaker_id") or "")[:64],
                "zhipu_key": _keys_in["zhipu_key"],
                "sf_key": _keys_in["sf_key"],
                "sf_model": str(v.get("sf_model") or "FunAudioLLM/cosyvoice2-0.5B")[:64],
                "sf_voice": str(v.get("sf_voice") or "anna")[:64],
                "custom_base": _cb_in,
                "custom_key": _keys_in["custom_key"],
                "custom_model": str(v.get("custom_model") or "tts-1")[:64],
                "custom_voice": str(v.get("custom_voice") or "alloy")[:64],
                # GPT-SoVITS 本地引擎
                "gsv_dir": str(v.get("gsv_dir") or "")[:200],
                "gsv_port": str(v.get("gsv_port") or "")[:8],
                "gsv_voice_id": str(v.get("gsv_voice_id") or "")[:24],
                "gsv_ref_wav": str(v.get("gsv_ref_wav") or "")[:300],
                "gsv_prompt_text": str(v.get("gsv_prompt_text") or "")[:300],
                "gsv_prompt_lang": str(v.get("gsv_prompt_lang") or "zh")[:8],
                "gsv_autostart": bool(v.get("gsv_autostart")),
                "gsv_ft_model": str(v.get("gsv_ft_model") or "")[:16],
                # 合成优化（引擎参数；均 clamp 到安全范围）
                "gsv_batch_size": max(1, min(16, (lambda x: int(x) if str(x or "").strip().isdigit() else 1)(v.get("gsv_batch_size")))),
                "gsv_split": (str(v.get("gsv_split") or "cut0") if str(v.get("gsv_split") or "") in ("cut0", "cut4", "cut5") else "cut0"),
                "gsv_keepalive": bool(v.get("gsv_keepalive", True)),
                "gsv_speed": 1.0,  # 下方统一 clamp（float 解析放 dict 外更清晰）
                # 智谱克隆音色列表（name + speaker_id）
                "zhipu_saved_voices": [
                    {"name": str(x.get("name") or "")[:40],
                     "speaker_id": str(x.get("speaker_id") or "")[:64]}
                    for x in (v.get("zhipu_saved_voices") or [])[:12]
                    if isinstance(x, dict) and str(x.get("speaker_id") or "").strip()][:12],
            }
            # 表单只采自己页面的字段：POST 未携带的既有键原样保留
            # （gsv_autostart / zhipu_saved_voices 由专用端点维护——曾因整体
            # 替换被「保存设置」抹回 False/空，自启动失效、克隆音色列表清空）
            try:
                clean["gsv_speed"] = min(2.5, max(0.5, float(clean.get("gsv_speed") or _cur.get("gsv_speed") or 1.0)))
            except (TypeError, ValueError):
                clean["gsv_speed"] = 1.0
            for _k, _val in _cur.items():
                if _k not in clean:
                    clean[_k] = _val
            if "gsv_autostart" not in v:
                clean["gsv_autostart"] = bool(_cur.get("gsv_autostart"))
            if "zhipu_saved_voices" not in v:
                clean["zhipu_saved_voices"] = _cur.get("zhipu_saved_voices") or []
            _T.save_voice_cfg(clean)
            return self._reply(200, {"ok": True,
                                     "config": _voice_cfg_public(_T.voice_cfg())})
        if u.path == "/api/voice/preview":
            # 试听：用当前表单配置合成一句，返回 data URI（<audio> 直接播）
            import base64
            import qq_tts as _T
            v = body.get("voice") or {}
            if not isinstance(v, dict):
                return self._reply(400, {"ok": False, "error": "参数非法"})
            text = str(body.get("text") or "你好呀，这是语音试听。")[:120]
            cfg = dict(_T.voice_cfg())
            cfg.update({k: v[k] for k in (
                "provider", "edge_voice", "zhipu_voice", "zhipu_speaker_id",
                "zhipu_key", "sf_key", "sf_model", "sf_voice",
                "custom_base", "custom_key", "custom_model", "custom_voice",
                "gsv_voice_id", "gsv_ref_wav", "gsv_prompt_text",
                "gsv_prompt_lang", "gsv_port", "gsv_dir") if k in v})
            # 试听显式指定了克隆音色/手动 ref → 挂起微调模型优先级
            # （否则 gsv_tts 的 ft 优先会压过所点 ref，放出微调模型的声音——
            # 预览必须「点谁听谁」；不带音色键的试听保持真实生效配置）
            if "gsv_voice_id" in v or "gsv_ref_wav" in v:
                cfg["gsv_ft_model"] = ""
            # 微调模型试听：gsv_ft_ref = 模型 id → 用该模型自带 ref.wav 作参考
            ft_ref = str(v.get("gsv_ft_ref") or "").strip()
            if ft_ref:
                import qq_gsv_ft as _F
                idx = _F.load_index().get(ft_ref)
                if not idx:
                    return self._reply(200, {"ok": False, "error": "微调模型不存在"})
                if not str(_T.voice_cfg().get("gsv_ft_model") or "") == ft_ref:
                    return self._reply(200, {"ok": False,
                        "error": "该模型未启用（引擎加载的才能合成）——先点「启用」"})
                ref = str(idx.get("ref") or "")
                if not ref or not os.path.isfile(ref):
                    return self._reply(200, {"ok": False, "error": "该模型没有参考音频"})
                cfg["gsv_ref_wav"] = ref
                cfg["gsv_voice_id"] = ""
                cfg["gsv_prompt_text"] = str(idx.get("prompt_text") or "")
                cfg["gsv_prompt_lang"] = str(idx.get("prompt_lang") or "zh")
            try:
                p = _T.synthesize(text, cfg)
                import pathlib as _pl
                data = _pl.Path(p).read_bytes()
                try:
                    p.unlink()
                except OSError:
                    pass
                # 检测格式返回正确 MIME（WAV vs MP3）
                is_wav = data[:4] == b"RIFF"
                mime = "audio/wav" if is_wav else "audio/mpeg"
                return self._reply(200, {"ok": True, "size": len(data),
                    "audio": "data:%s;base64," % mime + base64.b64encode(data).decode()})
            except Exception as e:
                return self._reply(200, {"ok": False, "error": str(e)[:300]})
        if u.path == "/api/voice/gsv/env":
            import qq_tts as _T
            return self._reply(200, {"ok": True, **_T.gsv_env_check()})
        if u.path == "/api/voice/gsv/ft-list":
            import qq_gsv_ft as _F
            import qq_tts as _T
            return self._reply(200, {"ok": True,
                                     **_F.ft_model_list(_T.voice_cfg()),
                                     **_F.ft_health_check(_T.voice_cfg())})
        if u.path == "/api/voice/gsv/ft-import":
            # 导入微调模型（src_dir 由前端 /api/pick-dir 选出，模型复制进
            # 引擎 ft_models 受控子树；ref 可显式指定或自动挑 3-10s 一条）
            import qq_gsv_ft as _F
            import qq_tts as _T
            r = _F.ft_model_import(
                _T.voice_cfg(),
                str(body.get("name") or ""),
                str(body.get("src_dir") or ""),
                ref_wav=str(body.get("ref_wav") or "") or None,
                prompt_text=str(body.get("prompt_text") or ""),
                prompt_lang=str(body.get("prompt_lang") or "zh"))
            return self._reply(200, r)
        if u.path == "/api/voice/gsv/ft-use":
            import qq_gsv_ft as _F
            import qq_tts as _T
            r = _F.ft_model_use(_T.voice_cfg(), str(body.get("id") or ""))
            return self._reply(200, r)
        if u.path == "/api/voice/gsv/ft-del":
            import qq_gsv_ft as _F
            import qq_tts as _T
            r = _F.ft_model_del(_T.voice_cfg(), str(body.get("id") or ""))
            return self._reply(200, r)
        if u.path == "/api/voice/gsv/start":
            import qq_tts as _T
            return self._reply(200, _T.gsv_start(_T.voice_cfg()))
        if u.path == "/api/voice/gsv/stop":
            import qq_tts as _T
            return self._reply(200, _T.gsv_stop())
        if u.path == "/api/voice/gsv/voice-save":
            # 本地音色库：保存（页面已截好 16k WAV，base64 传来）
            import base64 as _b64
            import qq_tts as _T
            raw = str(body.get("audio") or "")
            if not raw or len(raw) > 20 * 1024 * 1024:
                return self._reply(200, {"ok": False, "error": "音频为空或过大"})
            try:
                wav = _b64.b64decode(raw.split(",", 1)[-1])
            except Exception:
                return self._reply(200, {"ok": False, "error": "音频解码失败"})
            try:
                vid = _T.gsv_voice_save(
                    str(body.get("name") or ""), wav,
                    str(body.get("prompt_text") or "")[:300],
                    str(body.get("prompt_lang") or "zh")[:8])
            except Exception as e:
                return self._reply(200, {"ok": False, "error": str(e)[:300]})
            return self._reply(200, {"ok": True, "voice_id": vid})
        if u.path == "/api/voice/gsv/voice-delete":
            import qq_tts as _T
            ok = _T.gsv_voice_delete(str(body.get("id") or ""))
            if ok:
                return self._reply(200, {"ok": True})
            return self._reply(200, {"ok": False, "error": "音色不存在"})
        if u.path == "/api/voice/gsv/voice-use":
            # 启用一个本地音色（写 voice cfg 的 gsv_voice_id）
            import qq_tts as _T
            vid = str(body.get("id") or "").strip()
            v = _T.gsv_voice_get(vid) if vid else None
            if not v:
                return self._reply(200, {"ok": False, "error": "音色不存在"})
            cfg = dict(_T.voice_cfg())
            cfg["gsv_voice_id"] = vid
            _T.save_voice_cfg(cfg)
            return self._reply(200, {"ok": True, "name": v.get("name")})
        if u.path == "/api/voice/gsv/autostart":
            import qq_tts as _T
            cfg = dict(_T.voice_cfg())
            cfg["gsv_autostart"] = bool(body.get("on"))
            _T.save_voice_cfg(cfg)
            return self._reply(200, {"ok": True, "gsv_autostart": bool(cfg["gsv_autostart"])})
        if u.path == "/api/voice/gsv/preview":
            # 克隆试听：用页面截好的临时参考音频合成（不进音色库，满意再保存）
            import base64 as _b64
            import qq_tts as _T
            raw = str(body.get("audio") or "")
            if not raw or len(raw) > 20 * 1024 * 1024:
                return self._reply(200, {"ok": False, "error": "音频为空或过大"})
            try:
                wav = _b64.b64decode(raw.split(",", 1)[-1])
            except Exception:
                return self._reply(200, {"ok": False, "error": "音频解码失败"})
            try:
                data = _T.gsv_preview_bytes(
                    str(body.get("text") or "你好呀，我是你的语音小助手，听听这个声音怎么样？"),
                    wav,
                    str(body.get("prompt_text") or "")[:300],
                    str(body.get("prompt_lang") or "zh")[:8],
                    _T.voice_cfg())
            except Exception as e:
                return self._reply(200, {"ok": False, "error": str(e)[:300]})
            return self._reply(200, {"ok": True, "size": len(data),
                "audio": "data:audio/wav;base64," + _b64.b64encode(data).decode()})
        if u.path == "/api/voice/clone":
            # 克隆：设置页在浏览器里截好 3-30 秒 WAV（base64）传上来，
            # 上传智谱 → /voice/clone → 返回 speaker_id。统一克隆流程
            # （上传→克隆→试听→命名保存）里名字留到「保存」步再起——
            # voice_name 缺省时平台会用默认名，本地列表不入列（等 zvoice-save）
            import base64 as _b64
            import qq_tts as _T
            v = body.get("voice") if isinstance(body.get("voice"), dict) else {}
            name = str(body.get("voice_name") or "").strip()[:40] or "我的克隆音色"
            raw = str(body.get("audio") or "")
            if not raw or len(raw) > 20 * 1024 * 1024:
                return self._reply(200, {"ok": False, "error": "音频为空或过大（上限约 15MB）"})
            try:
                wav = _b64.b64decode(raw.split(",", 1)[-1])
            except Exception:
                return self._reply(200, {"ok": False, "error": "音频数据解码失败"})
            cfg = dict(_T.voice_cfg())
            if v.get("zhipu_key"):
                cfg["zhipu_key"] = str(v["zhipu_key"])[:128]
            try:
                vid, ofid, used = _T.clone_zhipu_voice(
                    _T.zhipu_keys(cfg), wav, name,
                    str(body.get("sample_text") or "")[:300],
                    str(body.get("preview_text") or "")[:120])
            except Exception as e:
                return self._reply(200, {"ok": False, "error": str(e)[:300]})
            # 仅当调用方显式传了名字（旧流程兼容）才自动入列；新流程由
            # 「保存到音色列表」走 zvoice-save，列表条目用用户起的名字
            if str(body.get("voice_name") or "").strip():
                try:
                    cfg2 = dict(_T.voice_cfg())
                    lst = [x for x in (cfg2.get("zhipu_saved_voices") or [])
                           if str(x.get("speaker_id")) != vid]
                    lst.insert(0, {"name": used, "speaker_id": vid})
                    cfg2["zhipu_saved_voices"] = lst[:12]
                    _T.save_voice_cfg(cfg2)
                except Exception:
                    pass
            return self._reply(200, {"ok": True, "voice_id": vid,
                                     "voice_name_used": used,
                                     "output_file_id": ofid})
        if u.path == "/api/client-error":
            # 页面 JS 错误/闪屏卡住上报：只落服务日志（stdout→日志文件），
            # 让「卡加载/白屏」类问题有第一现场，不再靠猜
            print("[CLIENT_ERR] %s %s" % (str(body.get("kind") or "?")[:30],
                                          str(body.get("detail") or "")[:400]),
                  flush=True)
            return self._reply(200, {"ok": True})
        if u.path == "/api/voice/zvoice-save":
            # 保存克隆音色到列表（统一克隆流程第 ④ 步：试听满意后命名保存）
            import qq_tts as _T
            sid = str(body.get("speaker_id") or "").strip()[:64]
            name = str(body.get("name") or "").strip()[:40]
            if not sid:
                return self._reply(200, {"ok": False, "error": "缺少 speaker_id（先完成克隆）"})
            if not name:
                return self._reply(200, {"ok": False, "error": "先给这个音色起个名字"})
            cfg = dict(_T.voice_cfg())
            lst = [x for x in (cfg.get("zhipu_saved_voices") or [])
                   if str(x.get("speaker_id")) != sid]
            lst.insert(0, {"name": name, "speaker_id": sid})
            cfg["zhipu_saved_voices"] = lst[:12]
            _T.save_voice_cfg(cfg)
            return self._reply(200, {"ok": True, "name": name})
        if u.path == "/api/voice/zvoice-del":
            # 删除智谱克隆音色列表条目（仅本地记录，不动平台侧音色）
            import qq_tts as _T
            sid = str(body.get("speaker_id") or "").strip()
            cfg = dict(_T.voice_cfg())
            lst = [x for x in (cfg.get("zhipu_saved_voices") or [])
                   if str(x.get("speaker_id")) != sid]
            cfg["zhipu_saved_voices"] = lst
            _T.save_voice_cfg(cfg)
            return self._reply(200, {"ok": True})
        if u.path == "/api/voice/voices":
            # 复刻音色列表（管理/删除用）
            import qq_tts as _T
            cfg = dict(_T.voice_cfg())
            try:
                voices = _T.list_zhipu_voices(_T.zhipu_key(cfg))
            except Exception as e:
                return self._reply(200, {"ok": False, "error": str(e)[:300]})
            return self._reply(200, {"ok": True, "voices": voices,
                "current": str(_T.voice_cfg().get("zhipu_speaker_id") or "")})
        if u.path == "/api/voice/voice-delete":
            # 删除复刻音色（danger：前端已二次确认）；删的是当前使用的则顺手清空配置
            import qq_tts as _T
            vid = str(body.get("voice_id") or "").strip()
            if not vid:
                return self._reply(200, {"ok": False, "error": "缺少音色 ID"})
            cfg = dict(_T.voice_cfg())
            try:
                did, _ts = _T.delete_zhipu_voice(_T.zhipu_key(cfg), vid)
            except Exception as e:
                return self._reply(200, {"ok": False, "error": str(e)[:300]})
            if str(cfg.get("zhipu_speaker_id") or "").strip() == did:
                cfg["zhipu_speaker_id"] = ""
                _T.save_voice_cfg(cfg)
            return self._reply(200, {"ok": True, "voice": did,
                "cleared_current": True})
        if u.path == "/api/lark/config":
            # 保存飞书配置（app_secret 单独保存，不回显）
            import qq_lark as _L
            v = body.get("config")
            if not isinstance(v, dict):
                return self._reply(400, {"ok": False, "error": "参数非法"})
            old = _L.cfg()
            clean = {
                "enabled": bool(v.get("enabled")),
                "app_id": str(v.get("app_id") or "").strip()[:64],
                "bridges": [],
            }
            for b in (v.get("bridges") or [])[:10]:
                if not isinstance(b, dict):
                    continue
                qq_g = str(b.get("qq_group") or "").strip()[:24]
                lk = str(b.get("lark_chat_id") or "").strip()[:64]
                if qq_g and lk:
                    clean["bridges"].append({
                        "qq_group": qq_g, "lark_chat_id": lk,
                        "to_lark": bool(b.get("to_lark", True)),
                        "to_qq": bool(b.get("to_qq", False)),
                    })
            secret = str(v.get("app_secret") or "").strip()[:128]
            clean["app_secret"] = secret if secret else str(old.get("app_secret") or "")
            _L.save_cfg(clean)
            _L._TOKEN["value"] = ""
            return self._reply(200, {"ok": True})
        if u.path == "/api/lark/test":
            # 向指定飞书群发测试消息（验证配置）
            import qq_lark as _L
            try:
                _L.send_text(str(body.get("chat_id") or ""), "✅ ZCode QQ机器人·飞书互通测试成功")
                return self._reply(200, {"ok": True})
            except Exception as e:
                return self._reply(200, {"ok": False, "error": str(e)[:200]})
        if u.path == "/api/pause":
            paused = bool(body.get("paused"))
            # 来源由调用方自报（ui=状态页按钮 / remote=主人遥控指令）。暂停后机器人
            # 一言不发，查「谁暂停的」全靠这行日志；对端地址用来区分浏览器和 agent 内部调用
            _src = str(body.get("src") or "unknown")[:20]
            _peer = "%s:%s" % self.client_address[:2]
            _svc_out("UI_PAUSE paused=%s src=%s from=%s" % (paused, _src, _peer))
            cfg = load_json_const(MODEL_CHAIN_PATH, {})
            cfg["paused"] = paused
            write_const(MODEL_CHAIN_PATH, json.dumps(cfg, ensure_ascii=False, indent=2))
            try:
                conn = http.client.HTTPConnection("127.0.0.1", _agent_port(), timeout=5)
                payload = json.dumps({"paused": paused, "src": _src}).encode("utf-8")
                conn.request("POST", "/admin/pause", body=payload,
                             headers={"Content-Type": "application/json",
                                      "X-QQBot-Token": read_const(TOKEN_PATH)})
                conn.getresponse().read()
                conn.close()
            except OSError:
                pass
            return self._reply(200, {"ok": True, "paused": paused})
        if u.path == "/api/napcat-token-sync":
            ok, msg = S.snowluma_sync_ws_token(C.load_app_config())
            return self._reply(200, {"ok": bool(ok), "msg": msg})
        if u.path == "/api/pin-model":
            # 转发 agent /admin/pin-model（立即使用/取消锁定），原样回传其响应
            try:
                conn = http.client.HTTPConnection("127.0.0.1", _agent_port(), timeout=5)
                payload = json.dumps(body).encode("utf-8")
                conn.request("POST", "/admin/pin-model", body=payload,
                             headers={"Content-Type": "application/json",
                                      "X-QQBot-Token": read_const(TOKEN_PATH)})
                r = json.loads(conn.getresponse().read().decode("utf-8"))
                conn.close()
                return self._reply(200, r)
            except (OSError, ValueError) as e:
                return self._reply(200, {"ok": False,
                                         "error": "agent 不可达（未运行？）%r" % e})
        if u.path == "/api/evolved/toggle":
            name = str(body.get("name", "")).strip()
            data = load_json_const(EVOLVED_PATH, {})
            if not isinstance(data, dict):
                data = {}
            entry = data.get(name)
            if not isinstance(entry, dict):
                entry = {"enabled": True, "notes": []}
                data[name] = entry
            entry["enabled"] = bool(body.get("enabled", True))
            write_const(EVOLVED_PATH, json.dumps(data, ensure_ascii=False, indent=2))
            return self._reply(200, {"ok": True})
        if u.path == "/api/evolved/clear":
            name = str(body.get("name", "")).strip()
            data = load_json_const(EVOLVED_PATH, {})
            if isinstance(data, dict) and isinstance(data.get(name), dict):
                data[name]["notes"] = []
                write_const(EVOLVED_PATH, json.dumps(data, ensure_ascii=False, indent=2))
            return self._reply(200, {"ok": True})
        if u.path == "/api/file":
            kind = body.get("_kind") or urllib.parse.parse_qs(u.query).get("kind", [""])[0]
            text = str(body.get("text", ""))[:20000]
            if kind == "persona":
                # 单文件人设是早期遗留路径（原代码引用的 PERSONA_PATH 已不存在，
                # 运行到这里必然 NameError）。人设走人设集合接口保存
                return self._reply(400, {"ok": False,
                                         "error": "人设请在「人设与风格」页保存"})
            elif kind == "style":
                # 0.5.10：风格卡按人设存储（target=人设名或 _global_）
                import qq_style_store as _SS
                _SS.set_style(str(body.get("target") or "_global_"), text)
            else:
                return self._reply(400, {"ok": False, "error": "kind 必须是 persona|style"})
            return self._reply(200, {"ok": True})
        if u.path == "/api/style/targets":
            # 风格目标列表 + 各目标当前文本（风格卡页用）
            # has_own = 有风格内容（专属风格卡 **或** 自进化观察）——用户视角
            # 这页统称"风格"，有 30 条自进化却无 ✓ 会被理解为"没风格"
            import qq_style_store as _SS
            coll = _SS._load_coll()
            ev_data = load_json_const(EVOLVED_PATH, {})
            targets = []
            for t, label in _SS.style_targets(coll):
                if t == "_global_":
                    txt = _SS.global_style()
                    has_ev = any(
                        isinstance(v, dict) and v.get("notes")
                        for v in (ev_data.values() if isinstance(ev_data, dict) else []))
                    ev_n = sum(len(v.get("notes") or []) for v in
                               (ev_data.values() if isinstance(ev_data, dict) else [])
                               if isinstance(v, dict))
                else:
                    v = _SS.persona_style(t)
                    txt = v if v is not None else ""
                    entry = ev_data.get(t) if isinstance(ev_data, dict) else None
                    has_ev = bool(isinstance(entry, dict) and entry.get("notes"))
                    ev_n = len(entry.get("notes") or []) if isinstance(entry, dict) else 0
                targets.append({"id": t, "label": label,
                                "has_own": bool(str(txt or "").strip()) or has_ev,
                                "has_card": bool(str(txt or "").strip()),
                                "evolved": has_ev, "ev_count": ev_n})
            return self._reply(200, {"ok": True, "targets": targets,
                                     "active": str(coll.get("_active", "") or "")})
        if u.path == "/api/style/read":
            import qq_style_store as _SS
            t = str(body.get("target") or "_global_")
            if t == "_global_":
                txt = _SS.global_style()
            else:
                v = _SS.persona_style(t)
                txt = v if v is not None else ""
            return self._reply(200, {"ok": True, "text": str(txt or "")})
        if u.path == "/api/style/dup-old":
            # 把旧全局风格文件初始化到某目标（老用户首次分目标保存的引导）
            import qq_style_store as _SS
            t = str(body.get("target") or "").strip()
            if not t:
                return self._reply(400, {"ok": False, "error": "缺少 target"})
            _SS.duplicate_style(t)
            return self._reply(200, {"ok": True})
        if u.path == "/api/personas/dup":
            # 创建人设副本（含其 per-persona 风格）——污染可快速切回
            import qq_style_store as _SS
            ok2, err = _SS.duplicate_persona(str(body.get("name") or ""),
                                             str(body.get("new_name") or ""))
            if not ok2:
                return self._reply(400, {"ok": False, "error": err})
            return self._reply(200, {"ok": True})
        if u.path in ("/api/keys/add", "/api/keys/del", "/api/keys/rename",
                      "/api/keys/primary"):
            data = load_json_const(KEYS_PATH, {})
            keys = data.get("keys") if isinstance(data.get("keys"), list) else []
            primary = str(data.get("primary", "")).strip()
            if u.path == "/api/keys/add":
                key = str(body.get("key", "")).strip()
                label = str(body.get("label", "")).strip()[:24]
                provider = str(body.get("provider") or "aistudio").strip().lower()
                base_url = str(body.get("base_url") or "").strip()[:300]
                if provider not in C.API_PROVIDERS and provider != "custom":
                    return self._reply(400, {"ok": False, "error": "供应商非法"})
                if provider == "custom" or base_url:
                    if provider == "custom" and not base_url:
                        return self._reply(400, {"ok": False, "error": "自定义供应商需填 Base URL（http/https）"})
                    u2 = urllib.parse.urlsplit(base_url)
                    if u2.scheme not in ("http", "https") or not u2.hostname:
                        return self._reply(400, {"ok": False, "error": "Base URL 需以 http:// 或 https:// 开头"})
                    if not C.safe_api_host(u2.hostname):
                        return self._reply(400, {"ok": False, "error": "Base URL 主机被拒绝（若连接本机/局域网网关请在设置中开启「允许本地/内网 API 地址」）"})
                if len(key) < 3 or len(key) > 300 or any(c.isspace() for c in key):
                    return self._reply(400, {"ok": False, "error": "Key 格式非法（3-300字符，无空白；本地无鉴权网关可填 ollama）"})
                if len(keys) >= 20:
                    return self._reply(400, {"ok": False, "error": "Key 最多 20 个"})
                nid = "k%d" % (max([int(e["id"][1:]) for e in keys
                                    if isinstance(e, dict) and str(e.get("id", "")).startswith("k")
                                    and str(e["id"])[1:].isdigit()] or [0]) + 1)
                ent = {"id": nid, "label": label or ("Key " + nid[1:]), "key": key,
                       "provider": provider}
                if base_url:
                    ent["base_url"] = base_url
                keys.append(ent)
                if not primary:
                    primary = nid  # 第一个 Key 自动成为主 Key
            elif u.path == "/api/keys/primary":
                kid = str(body.get("id", "")).strip()
                if not any(isinstance(e, dict) and e.get("id") == kid for e in keys):
                    return self._reply(400, {"ok": False, "error": "Key 不存在"})
                primary = kid
            else:
                kid = str(body.get("id", "")).strip()
                hit = [e for e in keys if isinstance(e, dict) and e.get("id") == kid]
                if not hit:
                    return self._reply(400, {"ok": False, "error": "Key 不存在"})
                if u.path == "/api/keys/del":
                    keys.remove(hit[0])
                    if primary == kid:
                        primary = keys[0]["id"] if keys and isinstance(keys[0], dict) else ""
                else:
                    nl = str(body.get("label", "")).strip()[:24]
                    if nl:
                        hit[0]["label"] = nl
                    if "provider" in body:
                        prov = str(body.get("provider") or "aistudio").strip().lower()
                        if prov not in C.API_PROVIDERS and prov != "custom":
                            return self._reply(400, {"ok": False, "error": "供应商非法"})
                        b = str(body.get("base_url") or "").strip()[:300]
                        if prov == "custom" and not b:
                            return self._reply(400, {"ok": False, "error": "自定义供应商需填 Base URL"})
                        if b:
                            u3 = urllib.parse.urlsplit(b)
                            if u3.scheme not in ("http", "https") or not u3.hostname \
                                    or not C.safe_api_host(u3.hostname):
                                return self._reply(400, {"ok": False, "error": "Base URL 非法或主机被拒绝"})
                            hit[0]["base_url"] = b
                        else:
                            hit[0].pop("base_url", None)
                        hit[0]["provider"] = prov
            write_const(KEYS_PATH, json.dumps(
                {"keys": keys, "primary": primary}, ensure_ascii=False, indent=2))
            return self._reply(200, {"ok": True})
        if u.path == "/api/plugins/call":
            # 插件自定义端点统一入口：转发到 agent 进程里插件注册的
            # api.route() 处理器——第三方插件的能力闭环（UI 纯代理）
            name = str(body.get("name") or "").strip()
            method = str(body.get("method") or "").strip()
            if not name or not method:
                return self._reply(400, {"ok": False, "error": "缺少 name/method"})
            args = body.get("args") if isinstance(body.get("args"), dict) else {}
            res = proxy_post("agent", _agent_port(), "/admin/plugin-call",
                             {"name": name, "method": method, "args": args},
                             token=read_const(TOKEN_PATH), timeout=60)
            return self._reply(200, res)
        if u.path == "/api/devctrl-flow":
            import qq_bot_agent as _A
            patch = {}
            if body.get("reset"):
                patch = dict(_A._DEFAULT_FLOW)
            else:
                if "trigger_mode" in body:
                    if body["trigger_mode"] not in ("auto", "keyword"):
                        return self._reply(400, {"ok": False, "error": "trigger_mode 非法"})
                    patch["trigger_mode"] = body["trigger_mode"]
                if "use_custom_text" in body:
                    patch["use_custom_text"] = bool(body["use_custom_text"])
                if "keywords" in body:
                    kw = body["keywords"]
                    if isinstance(kw, str):
                        kw = [x.strip() for x in kw.replace("，", ",").split(",") if x.strip()]
                    if not isinstance(kw, list) or len(kw) > 20:
                        return self._reply(400, {"ok": False, "error": "关键词列表非法"})
                    patch["keywords"] = [str(x).strip()[:20] for x in kw if str(x).strip()]
                for f in ("ask_text", "ok_text", "fail_text", "expired_text", "done_text"):
                    if f in body:
                        v = str(body[f])
                        if len(v) > 1000:
                            return self._reply(400, {"ok": False, "error": "%s 过长（<=1000字）" % f})
                        patch[f] = v
                if "auth_window_sec" in body:
                    try:
                        patch["auth_window_sec"] = max(60, min(86400, int(body["auth_window_sec"])))
                    except (TypeError, ValueError):
                        return self._reply(400, {"ok": False, "error": "授权窗口应为 1-1440 分钟（60-86400 秒）"})
            saved = _A.save_devctrl_flow(patch)
            return self._reply(200, {"ok": True, "flow": saved})
        if u.path == "/api/memory/clear":
            # 清空也走 qq_memory（WP-11）：与 agent 写入同一把模块锁 + 原子重写
            qq_memory.rewrite(MEMORY_STREAM_PATH, [])
            return self._reply(200, {"ok": True})
        if u.path == "/api/plugins/market-install":
            name = str(body.get("name", "")).strip()
            if not name:
                return self._reply(400, {"ok": False, "error": "缺少插件名"})

            def _job(tid):
                import qq_plugins as _qp

                def _prog(phase, pct, msg):
                    task_update(tid, phase=phase, pct=pct, msg=msg)
                return _qp.market_install(name, progress=_prog)
            return self._reply(200, {"ok": True,
                                     "task": task_start("安装插件", _job)})
        if u.path == "/api/plugins/install":
            # 文件对话框选 zip → 安全解压校验 → 装到用户插件目录（同名=更新覆盖）
            zipf = body.get("zip") if isinstance(body, dict) else None
            if not zipf:
                import threading as _th
                boxz = {}

                def _pick():
                    try:
                        import tkinter as tk
                        from tkinter import filedialog
                        root = tk.Tk()
                        root.withdraw()
                        root.attributes("-topmost", True)
                        f = filedialog.askopenfilename(
                            title="选择插件 zip 包",
                            filetypes=[("zip 压缩包", "*.zip")])
                        root.destroy()
                        boxz["f"] = f or ""
                    except Exception:
                        boxz["f"] = ""
                _t0 = _th.Thread(target=_pick, daemon=True)
                _t0.start()
                _t0.join(timeout=180)
                zipf = boxz.get("f", "")
                if not zipf:
                    return self._reply(200, {"ok": False, "error": "未选择文件"})
            try:
                import qq_plugins as _qp
                res = _qp.install_from_zip(zipf)
                if res.get("ok"):
                    return self._reply(200, res)
                return self._reply(400, res)
            except Exception as e:
                return self._reply(500, {"ok": False, "error": repr(e)})
        if u.path == "/api/plugins/uninstall":
            name = str(body.get("name", "")).strip()
            try:
                import qq_plugins as _qp
                res = _qp.uninstall(name)
                return self._reply(200 if res.get("ok") else 400, res)
            except Exception as e:
                return self._reply(500, {"ok": False, "error": repr(e)})
        if u.path == "/api/chatimport/qqcli-export":
            # 用本机 qq-cli 技能导出指定会话并入库（job 化，前端轮询进度）
            import qq_chatimport as _CI
            chat = str(body.get("chat") or "")

            def _job(tid):
                def _prog(phase, pct, msg):
                    task_update(tid, phase=phase, pct=pct, msg=msg)
                return _CI.qq_cli_export(chat, on_progress=_prog)
            return self._reply(200, {"ok": True,
                                     "task": task_start("QQ 导出「%s」" % chat[:16], _job)})
        if u.path == "/api/chatimport/wxcli-export":
            # 用本机 wechat-cli 技能导出指定会话并入库（job 化）
            import qq_chatimport as _CI
            chat = str(body.get("chat") or "")

            def _job(tid):
                def _prog(phase, pct, msg):
                    task_update(tid, phase=phase, pct=pct, msg=msg)
                return _CI.wx_cli_export(chat, on_progress=_prog)
            return self._reply(200, {"ok": True,
                                     "task": task_start("微信导出「%s」" % chat[:16], _job)})
        if u.path == "/api/chatimport/store":
            # 解析并落隔离库（DATA_DIR/chat_import/<source>/<会话>/）
            import qq_chatimport as _CI
            src = str(body.get("source") or "qq")
            session = str(body.get("session") or "").strip()
            fpath = str(body.get("path") or "")
            if not session:
                session = pathlib.Path(fpath).stem if fpath else ""
            if not session:
                return self._reply(400, {"ok": False, "error": "缺少会话名"})
            try:
                r = _CI.store(src, session, fpath)
            except ValueError as e:
                # store() 对非法来源 / 越出数据目录的落盘路径抛 ValueError，
                # 不接住就是 500（2026-11-25 补）
                return self._reply(400, {"ok": False, "error": str(e)[:200]})
            if r.get("ok"):
                r["sessions"] = _CI.sessions(src)
            return self._reply(200 if r.get("ok") else 400, r)
        if u.path == "/api/chatimport/delete":
            import qq_chatimport as _CI
            r = _CI.delete(str(body.get("source") or "qq"),
                           str(body.get("session") or ""))
            if r.get("ok"):
                r["sessions"] = _CI.sessions(str(body.get("source") or "qq"))
            return self._reply(200 if r.get("ok") else 400, r)
        if u.path == "/api/chatimport/learn":
            # 代理 agent 学习（LLM 消化隔离库采样 → 人设草稿）
            try:
                conn = http.client.HTTPConnection(
                    "127.0.0.1", _agent_port(), timeout=180)
                conn.request("POST", "/admin/chatimport-learn",
                             json.dumps({"source": str(body.get("source") or "qq"),
                                         "session": str(body.get("session") or ""),
                                         "who": str(body.get("who") or "")}).encode("utf-8"),
                             {"Content-Type": "application/json",
                              "X-QQBot-Token": read_const(TOKEN_PATH)})
                raw = conn.getresponse().read().decode("utf-8", "replace")
                conn.close()
                return self._reply(200, json.loads(raw))
            except Exception as e:
                return self._reply(500, {"ok": False, "error": repr(e)})
        if u.path == "/api/bili/login-start":
            try:
                import qq_bilibili as _qb
                return self._reply(200, _qb.login_start())
            except Exception as e:
                return self._reply(500, {"ok": False, "error": repr(e)})
        if u.path == "/api/bili/login-poll":
            try:
                import qq_bilibili as _qb
                return self._reply(200, _qb.login_poll(str(body.get("key", ""))))
            except Exception as e:
                return self._reply(500, {"ok": False, "error": repr(e)})
        if u.path == "/api/bili/logout":
            try:
                p = pathlib.Path(os.path.join(C.DATA_DIR, "bilibili_cookies.json"))
                if p.exists():
                    p.unlink()
                return self._reply(200, {"ok": True})
            except OSError as e:
                return self._reply(500, {"ok": False, "error": repr(e)})
        if u.path == "/api/bili/run":
            try:
                conn = http.client.HTTPConnection("127.0.0.1", _agent_port(), timeout=8)
                conn.request("POST", "/admin/bili-run", body=b"{}",
                             headers={"Content-Type": "application/json",
                                      "X-QQBot-Token": read_const(TOKEN_PATH)})
                r = conn.getresponse().read().decode("utf-8", "replace")
                conn.close()
                return self._reply(200, json.loads(r))
            except Exception as e:
                return self._reply(500, {"ok": False, "error": repr(e)})
        if u.path in ("/api/plugins/toggle", "/api/plugins/setting"):
            import qq_plugins as _qp
            name = str(body.get("name", "")).strip()
            if not name or name not in _qp.PluginHost().scan():
                return self._reply(400, {"ok": False, "error": "插件不存在"})
            st = _qp.PluginHost()._state()
            data = dict(st) if isinstance(st, dict) else {}
            if u.path == "/api/plugins/toggle":
                en = data.setdefault("enabled", {})
                if not isinstance(en, dict):
                    en = {}
                    data["enabled"] = en
                en[name] = bool(body.get("enabled"))
            else:
                sets = data.setdefault("settings", {})
                if not isinstance(sets, dict):
                    sets = {}
                    data["settings"] = sets
                vals = sets.setdefault(name, {})
                if not isinstance(vals, dict):
                    vals = {}
                    sets[name] = vals
                vals[str(body.get("key", ""))[:40]] = body.get("value")
            try:
                write_const(_qp.STATE_PATH, json.dumps(data, ensure_ascii=False, indent=2))
                return self._reply(200, {"ok": True})
            except OSError as e:
                return self._reply(500, {"ok": False, "error": repr(e)})
        if u.path == "/api/member-profiles/save":
            qq = str(body.get("qq", "")).strip()
            name = str(body.get("name", "")).strip()[:40]
            note = str(body.get("note", "")).strip()[:300]
            if not qq.isdigit() or len(qq) < 5 or len(qq) > 12:
                return self._reply(400, {"ok": False, "error": "QQ 号需为 5-12 位数字"})
            try:
                d = load_json_const(MEMBER_PROFILES_PATH, {})
                members = d.get("members") if isinstance(d.get("members"), dict) else {}
                old = members.get(qq) or {}
                members[qq] = {"name": name or str(old.get("name") or ""),
                               "note": note, "groups": old.get("groups") or [],
                               "updated": int(time.time())}
                _mp_write(members)
                return self._reply(200, {"ok": True})
            except OSError as e:
                return self._reply(500, {"ok": False, "error": repr(e)})
        if u.path == "/api/member-profiles/del":
            qq = str(body.get("qq", "")).strip()
            try:
                d = load_json_const(MEMBER_PROFILES_PATH, {})
                members = d.get("members") if isinstance(d.get("members"), dict) else {}
                if qq in members:
                    members.pop(qq)
                    _mp_write(members)
                return self._reply(200, {"ok": True})
            except OSError as e:
                return self._reply(500, {"ok": False, "error": repr(e)})
        if u.path in ("/api/memory/update", "/api/memory/delete",
                      "/api/memory/add"):
            def _lines():
                try:
                    with open(MEMORY_STREAM_PATH, "r", encoding="utf-8") as f:
                        return f.readlines()
                except OSError:
                    return []

            def _flush(lines):
                # 写入收口 qq_memory（WP-11）：原子重写 + 与 agent 同一把模块锁
                # （旧实现自写 tmp+replace，不与 agent 互斥，并发下会丢行）
                qq_memory.rewrite_lines(MEMORY_STREAM_PATH, lines)

            try:
                if u.path == "/api/memory/update":
                    idx = int(body.get("idx", -1))
                    text = str(body.get("text", "")).strip()
                    if idx < 0 or not text or len(text) > 300:
                        return self._reply(400, {"ok": False,
                                                 "error": "idx/text 非法（1-300字）"})
                    lines = _lines()
                    if idx >= len(lines):
                        return self._reply(400, {"ok": False, "error": "记忆行不存在"})
                    rec = json.loads(lines[idx])
                    rec["text"] = text
                    # 类型/对象可选一并修改（校验同新增）
                    if "scope" in body or "id" in body:
                        scope = body.get("scope", rec.get("scope"))
                        cid = str(body.get("id", rec.get("id", ""))).strip()
                        if scope not in ("group", "contact") or \
                                not cid.isdigit() or len(cid) > 12:
                            return self._reply(400, {"ok": False,
                                                     "error": "scope/id 非法"})
                        rec["scope"] = scope
                        rec["id"] = cid
                    lines[idx] = json.dumps(rec, ensure_ascii=False) + "\n"
                    _flush(lines)
                elif u.path == "/api/memory/delete":
                    idx = int(body.get("idx", -1))
                    lines = _lines()
                    if idx < 0 or idx >= len(lines):
                        return self._reply(400, {"ok": False, "error": "记忆行不存在"})
                    del lines[idx]
                    _flush(lines)
                else:  # add
                    scope = body.get("scope")
                    cid = str(body.get("id", "")).strip()
                    text = str(body.get("text", "")).strip()
                    if scope not in ("group", "contact") or \
                            not cid.isdigit() or len(cid) > 12 or \
                            not text or len(text) > 300:
                        return self._reply(400, {"ok": False,
                                                 "error": "scope/id/text 非法（1-300字）"})
                    # 走 qq_memory：原子追加（不再整文件重写），新条目带全字段
                    qq_memory.append(MEMORY_STREAM_PATH,
                                     qq_memory.make_record(scope, cid, text))
                return self._reply(200, {"ok": True})
            except (ValueError, OSError) as e:
                return self._reply(400, {"ok": False, "error": repr(e)})
        return self._reply(404, {"ok": False, "error": "not found"})


def _watch_parent(ppid):
    """父进程（桌面窗口）消失时自动结束控制台，避免无窗口/无托盘的残留进程。

    只对「由 qq_app 启动并传入 --parent-pid」生效；浏览器/命令行单独启动不受影响。
    """
    if os.name != "nt" or not ppid:
        return
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        h = k32.OpenProcess(0x00100000, False, int(ppid))  # SYNCHRONIZE
        if not h:
            os._exit(0)  # 父进程已退出
        try:
            k32.WaitForSingleObject(h, 0xFFFFFFFF)
        finally:
            k32.CloseHandle(h)
    except Exception:
        return
    os._exit(0)


# ---------------------------------------------------------------------------
# 长任务进度系统：导出/插件安装等耗时操作 job 化，前端轮询 /api/task/status
# ---------------------------------------------------------------------------
_TASKS = {}
_TASKS_LOCK = threading.Lock()


def task_start(label, fn):
    """后台跑 fn(tid)；fn 内用 task_update(tid, phase/pct/msg) 汇报进度，
    返回值作为最终 result（dict）。返回 task_id。"""
    tid = uuid.uuid4().hex[:12]
    with _TASKS_LOCK:
        _TASKS[tid] = {"label": str(label)[:60], "phase": "starting", "pct": 0,
                       "msg": "", "done": False, "ok": None, "result": None,
                       "ts": time.time()}
        if len(_TASKS) > 40:      # 只留最近 40 个任务记录
            for k in sorted(_TASKS, key=lambda x: _TASKS[x]["ts"])[:-40]:
                _TASKS.pop(k, None)

    def _run():
        try:
            res = fn(tid) or {}
            with _TASKS_LOCK:
                _TASKS[tid].update(done=True, ok=bool(res.get("ok", True)),
                                   result=res, phase="done", pct=100)
        except Exception as e:
            with _TASKS_LOCK:
                _TASKS[tid].update(done=True, ok=False,
                                   result={"ok": False, "error": str(e)[:300]},
                                   phase="error")
    threading.Thread(target=_run, daemon=True).start()
    return tid


def task_update(tid, phase=None, pct=None, msg=None):
    with _TASKS_LOCK:
        t = _TASKS.get(tid)
        if not t:
            return
        if phase is not None:
            t["phase"] = str(phase)[:40]
        if pct is not None:
            t["pct"] = max(0, min(100, int(pct)))
        if msg is not None:
            t["msg"] = str(msg)[:160]


def main():
    if sys.stdout and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="qq-bot admin UI")
    ap.add_argument("--port", type=int, default=DEFAULT_UI_PORT)
    ap.add_argument("--bind", default="127.0.0.1")
    ap.add_argument("--daemon-port", type=int, default=DEFAULT_DAEMON_PORT)
    ap.add_argument("--agent-port", type=int, default=DEFAULT_AGENT_PORT)
    ap.add_argument("--parent-pid", type=int, default=0,
                    help="父进程 PID；父进程退出时本进程自动退出（桌面应用用）")
    args = ap.parse_args()
    if args.bind != "127.0.0.1" and not C.PLATFORM_MODE:
        ap.error("--bind requires platform mode")
    PORTS["daemon"] = args.daemon_port
    PORTS["agent"] = args.agent_port

    class UiServer(ThreadingHTTPServer):
        daemon_threads = True
        # Windows 上 SO_REUSEADDR 是「强占」语义：两个进程（如升级残留的旧版
        # UI 孤儿 + 新版 UI）可同时 bind 同一端口，请求被随机路由到其中一个
        # ——页面从新进程加载、保存 POST 却打到旧进程，前端必现「网络错误」。
        # 独占绑定：第二个实例启动即失败，冲突在日志里立刻可见。
        allow_reuse_address = (os.name != "nt")

        def server_bind(self):
            if os.name == "nt":
                self.socket.setsockopt(socket.SOL_SOCKET,
                                       socket.SO_EXCLUSIVEADDRUSE, 1)
            super().server_bind()

    try:
        srv = UiServer((args.bind, args.port), UiHandler)
    except OSError as e:
        print(json.dumps({"admin_ui_ready": False,
                          "error": "管理台端口 %d 无法绑定：%s" % (args.port, e)},
                         ensure_ascii=False), flush=True)
        sys.exit(1)
    ui_token()  # 启动即生成令牌文件（不等首个请求；配合 qq_app 的 ensure_ui_token）
    if args.parent_pid:
        threading.Thread(target=_watch_parent, args=(args.parent_pid,),
                         daemon=True).start()
    if not C.PLATFORM_MODE:
        threading.Thread(target=_watchdog_loop, daemon=True).start()
    threading.Thread(target=_gsv_autostart, daemon=True).start()
    print(json.dumps({"admin_ui_ready": True, "url": "http://127.0.0.1:%d" % args.port,
                      "watchdog": not C.PLATFORM_MODE}, ensure_ascii=False), flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
