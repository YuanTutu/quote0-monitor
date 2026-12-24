"""quote0-monitor — ChatGPT(Codex) + GLM + Google Antigravity 用量本地推送器（Quote/0 墨水屏）。

合并 quote0-burnout、quote0-glm 与 Google Antigravity CLI 官方配额抓取为一台 Windows
电脑上的常驻小程序：机器开着 = 你在消耗额度 = 数据需要新鲜；关机后无消耗也无需刷新。

- 抓取：ChatGPT 走本机 ~/.codex/auth.json 的 token（只读，不刷新不消耗
  refresh token，与本机 codex CLI 互不干扰）；GLM 走开放平台 API Key；
  Antigravity 走谷歌官方 CLI（`agy usage --json`，免填密钥，共用系统登录态）。
- 渲染：直接复用现成 1-bit 像素渲染器，三张独立卡片视觉统一。
- 推送：分别固定到三张循环卡片，ditherType=NONE，推送后立即刷新。
- 三个 provider 都可以在 config.json（enable_gpt / enable_glm / enable_agy）或界面
  复选框里单独开关。

用法：
  python monitor.py                     # 打开预览窗口，后台自动刷新推送
  python monitor.py --silent            # 启动即隐藏到托盘（开机自启用的是这个）
  python monitor.py --once              # 抓一次、推一次、打印结果即退出（自检用）
  python monitor.py --install-autostart # 安装开机自启（本用户，托盘静默模式）
  python monitor.py --uninstall-autostart

窗口关闭（X / 隐藏到托盘）= 缩到右下角托盘继续后台刷新；
真正的退出在托盘图标的右键菜单里。依赖 pip install pystray（未装时关窗即退出）。
"""

from __future__ import annotations

import argparse
import base64
import importlib.util
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import requests

__version__ = "1.11.0"

# 打包成 exe（PyInstaller --onefile）后，__file__ 指向临时解压目录且每次
# 变化——配置/日志/预览必须落在 exe 自己的目录；渲染器则从打包内部加载。
_FROZEN = getattr(sys, "frozen", False)
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w", encoding="utf-8")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w", encoding="utf-8")
HERE = Path(sys.executable).resolve().parent if _FROZEN else Path(__file__).resolve().parent
CONFIG_PATH = HERE / "config.json"
API_BASE = "https://dot.mindreset.tech"
LOCK_PORT = 47631          # 单实例锁：防止“开机自启的静默实例”与手动窗口双开
INTERVAL_CHOICES = [1, 2, 3, 5, 10, 15, 30, 60]

CONFIG_TEMPLATE = {
    # 凭证字段留空：首次运行会自动弹出配置窗口引导填写（模板不再放
    # 长得像密钥的占位串）；字段含义见程序内「使用说明」与 README
    "interval_minutes": 5,
    "enable_gpt": True,
    "enable_glm": True,
    "enable_agy": True,
    "quote0_api_key": "",
    "quote0_device_id": "",
    "card_gpt": "",
    "card_glm": "",
    "card_agy": "",
    "glm_api_key": "",
    "glm_plan": "cn",
}

PROVIDER_SLOTS = (
    ("card_gpt", "enable_gpt", "ChatGPT"),
    ("card_glm", "enable_glm", "GLM"),
    ("card_agy", "enable_agy", "Antigravity"),
)
PROVIDER_NAMES = {"gpt": "ChatGPT", "glm": "GLM", "agy": "Antigravity"}

# 模块级后台 CLI 下载状态：关掉配置窗再重开仍能无缝重连进度条
_AGY_DL = {
    "lock": threading.Lock(),
    "running": False,
    "done": 0,
    "total": 0,
    "error": "",
    "finished": False,
}


# ── 配置与模块装载 ────────────────────────────────────────────────────────────

def _detect_initial_providers() -> dict[str, bool]:
    """全新电脑首次运行按本机已有环境智能预选数据源，避免未装的 CLI 一上来就报错。"""
    has_codex = (Path.home() / ".codex" / "auth.json").is_file()
    local_appdata = Path(os.environ.get("LOCALAPPDATA", "") or (Path.home() / "AppData" / "Local"))
    has_agy = bool(
        shutil.which("agy")
        or (local_appdata / "agy" / "bin" / "agy.exe").is_file()
        or (Path.home() / ".gemini" / "antigravity").is_dir()
    )
    if not has_codex and not has_agy:
        return {"enable_gpt": False, "enable_glm": True, "enable_agy": False}
    return {"enable_gpt": has_codex, "enable_glm": False, "enable_agy": has_agy}


def probe_codex_env(cfg: dict) -> dict:
    """探测本机 ChatGPT (Codex) 登录凭证与 CLI 状态。"""
    if str(cfg.get("codex_access_token", "")).strip():
        return {"state": "ready", "bin": None, "text": "✓ 已配置 codex_access_token 覆盖凭证"}
    auth_p = Path.home() / ".codex" / "auth.json"
    if auth_p.is_file():
        try:
            auth = json.loads(auth_p.read_text(encoding="utf-8"))
            tok = ((auth.get("tokens") or {}).get("access_token") or "").strip()
            if tok:
                return {"state": "ready", "bin": None, "text": f"✓ 已检测到本机 Codex 登录凭证（{auth_p}）"}
        except Exception:
            pass
    codex_bin = shutil.which("codex")
    if codex_bin:
        return {"state": "no_auth", "bin": codex_bin, "text": "⚠ 已检测到 Codex CLI，但尚未登录（无 ~/.codex/auth.json）"}
    return {"state": "no_cli", "bin": None, "text": "⚠ 本机未安装/未登录 Codex CLI（若这台电脑不用 Codex，取消勾选 ChatGPT 即可）"}


def start_codex_login(codex_bin: str, timeout: int = 180) -> tuple[bool, str]:
    """弹出可见终端运行 `codex login`，完成后复查 ~/.codex/auth.json。"""
    try:
        args = (["cmd.exe", "/c", codex_bin, "login"]
                if os.name == "nt" and codex_bin.lower().endswith((".cmd", ".bat"))
                else [codex_bin, "login"])
        flags = getattr(subprocess, "CREATE_NEW_CONSOLE", 0) if os.name == "nt" else 0
        subprocess.run(args, timeout=timeout, shell=False, creationflags=flags)
        if probe_codex_env({})["state"] == "ready":
            return True, "Codex 登录成功，已检测到 ~/.codex/auth.json。"
        return False, "未检测到有效登录凭证，请确认已在弹出的终端窗口完成登录。"
    except subprocess.TimeoutExpired:
        return False, "Codex 登录等待超时，请重试。"
    except Exception as e:
        return False, f"启动 Codex 登录失败（{type(e).__name__}）：{e}"


def load_config() -> dict:
    if not CONFIG_PATH.exists():
        # 首次运行：生成模板并按本机已检测到的环境智能预选数据源
        initial_cfg = dict(CONFIG_TEMPLATE)
        initial_cfg.update(_detect_initial_providers())
        save_config(initial_cfg)
    cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    cfg.setdefault("enable_gpt", True)
    cfg.setdefault("enable_glm", True)
    cfg.setdefault("enable_agy", True)
    cfg.setdefault("card_agy", "")
    # 被复用的模块在 import 时读环境变量，先垫好
    os.environ["GLM_API_KEY"] = cfg.get("glm_api_key", "")
    os.environ["GLM_PLAN"] = cfg.get("glm_plan", "cn")
    if cfg.get("glm_org"):
        os.environ["GLM_ORG"] = cfg["glm_org"]
    if cfg.get("glm_project"):
        os.environ["GLM_PROJECT"] = cfg["glm_project"]
    if cfg.get("agy_bin"):
        os.environ["AGY_BIN"] = cfg["agy_bin"]
    # 可选：ChatGPT 账号覆盖。不填则用本机 codex 登录（~/.codex/auth.json），
    # 换账号时要么在新账号下 codex login，要么把 token 填到这里。
    if cfg.get("codex_access_token"):
        os.environ["CODEX_ACCESS_TOKEN"] = cfg["codex_access_token"]
        if cfg.get("codex_account_id"):
            os.environ["CODEX_ACCOUNT_ID"] = cfg["codex_account_id"]
    return cfg


def save_config(cfg: dict):
    CONFIG_PATH.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")


def _import_from(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod          # dataclass 解析注解时要求模块已在注册表
    spec.loader.exec_module(mod)
    return mod


def _default_module_dirs() -> tuple[Path, Path, Path]:
    """渲染器/provider 的内置位置：源码模式用项目内 bundle/，
    exe 模式用打包时带入的 bundle/——同一棵树，一套逻辑。"""
    base = Path(sys._MEIPASS if _FROZEN else HERE) / "bundle"
    return base / "burnout", base / "glm", base / "agy"


def load_modules(cfg: dict):
    default_burnout, default_glm, default_agy = _default_module_dirs()
    burnout_dir = Path(cfg["burnout_dir"]) if cfg.get("burnout_dir") else default_burnout
    glm_dir = Path(cfg["glm_dir"]) if cfg.get("glm_dir") else default_glm
    agy_dir = Path(cfg["agy_dir"]) if cfg.get("agy_dir") else default_agy
    if not (burnout_dir / "render.py").exists():
        burnout_dir = default_burnout     # 配置里的旧兄弟目录路径已随合并失效 → 回退
    if not (glm_dir / "render.py").exists():
        glm_dir = default_glm
    if not (agy_dir / "render.py").exists():
        agy_dir = default_agy
    if (not (burnout_dir / "render.py").exists()
            or not (glm_dir / "render.py").exists()
            or not (agy_dir / "render.py").exists()):
        sys.exit(f"找不到渲染器 bundle：{default_burnout} / {default_glm} / {default_agy}")
    sys.path.insert(0, str(burnout_dir))
    from providers import codex as codex_provider
    return {
        "codex": codex_provider,
        "render_gpt": _import_from(burnout_dir / "render.py", "burnout_render"),
        "glm": _import_from(glm_dir / "glm.py", "glm_provider"),
        "render_glm": _import_from(glm_dir / "render.py", "glm_render"),
        "agy": _import_from(agy_dir / "agy.py", "agy_provider"),
        "render_agy": _import_from(agy_dir / "render.py", "agy_render"),
    }


# ── 抓取 / 渲染 / 推送 ───────────────────────────────────────────────────────

class Dashboard:
    def __init__(self, cfg: dict, mods: dict):
        self.cfg = cfg
        self.mods = mods
        self.tmp = HERE / "tmp"
        self.tmp.mkdir(exist_ok=True)
        # 断网停更支持：每侧保留最后一次成功快照（落盘，重启不丢），
        # 连续失败进入指数退避（5→10→20→40→60 分钟封顶，可配置）
        self.last_good = self._load_last_good()
        self.stale = {k: {"fails": 0, "next_try": 0.0, "pushed": False}
                      for k in ("gpt", "glm", "agy")}
        self.force_next = False

    @property
    def dev(self) -> str:
        return str(self.cfg.get("quote0_device_id", "")).strip()

    @property
    def key(self) -> str:
        return str(self.cfg.get("quote0_api_key", "")).strip()

    LAST_GOOD_PATH = "last_good.json"

    def _load_last_good(self) -> dict:
        try:
            return json.loads((self.tmp / self.LAST_GOOD_PATH).read_text(encoding="utf-8"))
        except Exception:
            return {}

    def _save_last_good(self):
        try:
            (self.tmp / self.LAST_GOOD_PATH).write_text(
                json.dumps(self.last_good), encoding="utf-8")
        except Exception:
            pass

    def _interval_secs(self) -> int:
        return max(30, int(self.cfg.get("interval_minutes", 5) * 60))

    def _backoff_secs(self, key: str) -> int:
        """fails=1 时退避 0（下个常规周期照常再试，即序列里的"5 分钟"档）；
        此后 10→20→40→80…分钟，封顶 stale_max_backoff_minutes（默认 60）。"""
        fails = self.stale[key]["fails"]
        if fails < 2:
            return 0
        cap = int(self.cfg.get("stale_max_backoff_minutes", 60)) * 60
        return min(self._interval_secs() * 2 ** (fails - 1), cap)

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self.key}"}

    # (显示名, 结果键, 抓取, 渲染, 卡片key字段, 预览文件名) —— 只含已启用的
    def tasks(self) -> list[tuple]:
        tasks = []
        if self.cfg.get("enable_gpt", True):
            tasks.append(("ChatGPT", "gpt", self.fetch_gpt, self.render_gpt,
                          "card_gpt", "preview_gpt.png"))
        if self.cfg.get("enable_glm", True):
            tasks.append(("GLM", "glm", self.fetch_glm, self.render_glm,
                          "card_glm", "preview_glm.png"))
        if self.cfg.get("enable_agy", True):
            tasks.append(("Antigravity", "agy", self.fetch_agy, self.render_agy,
                          "card_agy", "preview_agy.png"))
        return tasks

    def fetch_gpt(self) -> dict:
        raw = self.mods["codex"].get_usage()
        resets = self.mods["codex"].get_codex_reset_credits()
        return self.mods["codex"].build_codex_snapshot(
            raw, reset_credits=resets if resets.get("ok") else None)

    def fetch_glm(self) -> dict:
        sn = self.mods["glm"].build_snapshot(self.mods["glm"].get_usage())
        if sn.get("ok"):
            cards = self.fetch_glm_reset_cards()
            if cards is not None:
                sn["reset_cards"] = cards
        return sn

    def fetch_agy(self) -> dict:
        return self.mods["agy"].build_snapshot(self.mods["agy"].get_usage())

    def fetch_glm_reset_cards(self) -> dict | None:
        """GLM 重置卡可用张数（只读 list 接口；失败返回 None 不影响主流程）。"""
        r = requests.get(
            "https://open.bigmodel.cn/api/biz/customer-package-reset/list",
            params={"targetType": "PERSONAL"},
            headers={"Accept": "application/json",
                     "Authorization": os.environ.get("GLM_API_KEY", "")},
            timeout=15)
        body = r.json()
        if not body.get("success"):
            return None
        data = body.get("data") or {}
        return {
            "five_hour": sum(1 for c in data.get("fiveHourResets") or [] if c.get("available")),
            "week": sum(1 for c in data.get("weekResets") or [] if c.get("available")),
        }

    def render_gpt(self, sn: dict, ts: str) -> bytes:
        snap = {"layout": "auto", "updated_at": ts, "codex": sn,
                "claude": {"ok": False}, "agy": {"ok": False},
                "deepseek": {"ok": False}, "opencode": {"ok": False},
                "_cached": bool(sn.get("_cached"))}
        return self.mods["render_gpt"].render_image(snap)

    def render_glm(self, sn: dict, ts: str) -> bytes:
        return self.mods["render_glm"].render_image(
            {"glm": sn, "updated_at": ts, "_cached": bool(sn.get("_cached"))})

    def render_agy(self, sn: dict, ts: str) -> bytes:
        return self.mods["render_agy"].render_image(
            {"agy": sn, "updated_at": ts, "_cached": bool(sn.get("_cached"))})

    def push_card(self, png: bytes, task_key: str) -> dict:
        """推图；遇 429 限频（双卡同秒碰撞或服务端瞬时限流，实测持续数分钟
        后自行恢复）按服务端提示等 2 秒重试，并降级 refreshNow=false——
        只入队不等即刷，设备休眠/离线时照样接受，下次内容切换时显示。"""
        def _post(refresh_now: bool):
            return requests.post(
                f"{API_BASE}/api/authV2/open/device/{self.dev}/image",
                headers=self._headers(),
                json={
                    "taskType": "loop",
                    "taskKey": task_key,
                    "refreshNow": refresh_now,   # 循环卡片推送后立即刷新
                    "image": base64.b64encode(png).decode(),
                    "ditherType": "NONE",        # 图已是纯 1-bit，关服务端抖动防重影
                    "border": 0,
                }, timeout=20)

        r = _post(True)
        if r.status_code == 429:
            time.sleep(2)
            r = _post(False)                 # 降级：只入队，放弃即刷要求
        try:
            body = r.json()
        except ValueError:
            body = {"_raw": r.text[:120]}
        return {"ok": r.ok, "status": r.status_code,
                "message": body.get("message", "") if isinstance(body, dict) else str(body)}

    # 网络抖动重试：chatgpt.com 从本机时通时断，一次超时不代表本轮作废。
    # 认证类失败（no auth / 401 / 403 / no key）重试无意义，立即放弃。
    RETRY_DELAYS = (10, 25)          # 首次失败后隔 10s、25s 各再试一次（共 3 次）
    AUTH_MARKS = ("auth", "401", "403", "no key", "no cli")

    @classmethod
    def _auth_failure(cls, status: str) -> bool:
        low = status.lower()
        return any(k in low for k in cls.AUTH_MARKS)

    @classmethod
    def _err_kind(cls, status: str) -> str:
        low = status.lower()
        if "no cli" in low:
            return "nocli"
        if cls._auth_failure(low):
            return "auth"
        return "net"

    def _fetch_with_retry(self, name: str, fetch, log):
        sn = {"ok": False}
        for attempt, delay in enumerate((0, *self.RETRY_DELAYS)):
            if delay:
                time.sleep(delay)
            try:
                sn = fetch()
            except Exception as e:
                sn = {"ok": False, "raw_status": type(e).__name__}
            if sn.get("ok"):
                if attempt:
                    log(f"{name}: 第 {attempt + 1} 次尝试成功")
                return sn
            status = str(sn.get("raw_status") or sn.get("status") or "?")
            if attempt < len(self.RETRY_DELAYS) and not self._auth_failure(status):
                log(f"{name}: 第 {attempt + 1} 次失败（{status}），{self.RETRY_DELAYS[attempt]}s 后重试")
            else:
                break
        return sn

    # 一次完整周期：抓取（快速重试）→ 成功则推送最新；持续失败进入停更态——
    # 屏上保留最后一次成功的数字（时间冻结 + NET ERR 徽标），指数退避重试。
    def cycle(self, log) -> dict:
        ts = datetime.now().strftime("%H:%M")
        if not self.key.startswith("dot_app_") or len(self.dev) < 6:
            if self.force_next:
                log("等待完成初始配置（请在「配置」窗口选择数据源并填写推送密钥）")
            self.force_next = False
            return {"ts": ts, "unconfigured": True}
        result = {"ts": ts}
        forced = self.force_next
        pushed_any = False
        for name, key, fetch, render, key_field, png_name in self.tasks():
            st = self.stale[key]
            try:
                if st["fails"] and not forced and time.time() < st["next_try"]:
                    continue          # 退避冷却中：不抓不推（停更帧已推过一次）
                sn = self._fetch_with_retry(name, fetch, log)
                status = str(sn.get("raw_status") or sn.get("status") or "?")
                card_key = str(self.cfg.get(key_field, "")).strip()
                if sn.get("ok"):
                    st.update(fails=0, next_try=0.0, pushed=False)
                    self.last_good[key] = {"sn": sn, "ts": ts}
                    self._save_last_good()
                    png = render(sn, ts)
                    (self.tmp / png_name).write_bytes(png)
                    if _card_unfilled(card_key):
                        log(f"{ts} {name}: 已生成预览（未绑定卡片，请在「配置」中获取绑定）  "
                            f"{self._summary(name, sn)}")
                        result[key] = {"ok": True, "pushed": False, "unmapped_card": True,
                                       "sn": sn, "ts": ts}
                        continue
                    if pushed_any:
                        time.sleep(1.5)  # 多卡推送拉开 1.5s，避开设备秒级限频
                    push = self.push_card(png, card_key)
                    if push["ok"]:
                        pushed_any = True
                        log(f"{ts} {name}: 已推送  {self._summary(name, sn)}")
                        result[key] = {"ok": True, "pushed": True, "sn": sn, "ts": ts}
                    else:
                        log(f"{ts} {name}: 推送失败 HTTP {push['status']} {push['message']}")
                        result[key] = {"ok": True, "pushed": False, "sn": sn, "ts": ts}
                else:
                    st["fails"] += 1
                    st["next_try"] = time.time() + self._backoff_secs(key)
                    err_kind = self._err_kind(status)
                    badge = ("NO CLI" if err_kind == "nocli"
                             else "AUTH ERR" if err_kind == "auth"
                             else "NET ERR")
                    lg = self.last_good.get(key)
                    if lg and not st["pushed"]:
                        cached_sn = dict(lg["sn"])
                        cached_sn["_cached"] = True
                        cached_sn["err_kind"] = err_kind
                        png = render(cached_sn, lg["ts"])
                        (self.tmp / png_name).write_bytes(png)
                        if _card_unfilled(card_key):
                            log(f"{ts} {name}: 抓取失败（{status}），本地预览保留 {lg['ts']} "
                                f"的数据并标记 {badge}（未绑定卡片，跳过推送）")
                            result[key] = {"ok": False, "stale": True, "unmapped_card": True,
                                           "err_kind": err_kind, "sn": cached_sn, "ts": lg["ts"]}
                            continue
                        if pushed_any:
                            time.sleep(1.5)
                        if self.push_card(png, card_key)["ok"]:
                            pushed_any = True
                            st["pushed"] = True
                            log(f"{ts} {name}: 抓取失败（{status}），屏上保留 {lg['ts']} "
                                f"的数据并标记 {badge}，稍后自动重试")
                            result[key] = {"ok": False, "stale": True, "err_kind": err_kind,
                                           "sn": cached_sn, "ts": lg["ts"]}
                    else:
                        if not lg:
                            png = render(sn, ts)
                            (self.tmp / png_name).write_bytes(png)
                        wait = int((st['next_try'] - time.time()) / 60)
                        log(f"{ts} {name}: 拉取失败（{status}），"
                            + (f"停更帧保持，" if st["pushed"] else "无历史快照，保留屏上旧图，")
                            + f"下次尝试约 {max(wait, 0)} 分钟后")
                        result[key] = {"ok": False,
                                       "stale": bool(st["pushed"]),
                                       "err_kind": err_kind,
                                       "sn": (lg or {}).get("sn", {}),
                                       "ts": (lg or {}).get("ts", "?")}
            except Exception as e:
                log(f"{ts} {name}: 异常 {type(e).__name__}: {e}")
        self.force_next = False
        return result

    @staticmethod
    def _summary(name: str, sn: dict) -> str:
        bits = []
        if name == "Antigravity" and sn.get("rows"):
            for r in sn["rows"][:3]:
                u = r.get("used_percent")
                if u is not None:
                    bits.append(f"{r.get('label', '?')} 余 {max(0, 100 - int(u))}%")
        else:
            if sn.get("short_used_percent") is not None:
                bits.append(f"5h 余 {100 - sn['short_used_percent']}%")
            if sn.get("long_used_percent") is not None:
                bits.append(f"Wk 余 {100 - sn['long_used_percent']}%")
        if name == "GLM":
            mcp = sn.get("mcp")
            if mcp and mcp.get("remaining") is not None:
                bits.append(f"MCP {mcp['remaining']}")
        elif name == "Antigravity":
            if sn.get("credits") is not None:
                bits.append(f"CR {sn['credits']}")
        return "  ".join(bits)


# ── 后台循环 ─────────────────────────────────────────────────────────────────

class Engine:
    def __init__(self, dash: Dashboard, interval_min: float, log):
        self.dash = dash
        self.interval = max(30, int(interval_min * 60))
        self.log = log
        self.auto = True
        self._wake = threading.Event()
        self.lock = threading.Lock()
        self.last = None
        self.thread = threading.Thread(target=self._run, daemon=True)

    def start(self):
        self.thread.start()

    def refresh_now(self):
        self.dash.force_next = True      # 手动刷新无视退避冷却立即重试
        self._wake.set()

    def set_interval(self, minutes: int):
        with self.lock:
            self.interval = max(30, int(minutes * 60))
        self._wake.set()      # 让循环立刻按新间隔重新等待

    def _run(self):
        while True:
            with self.lock:
                running = self.auto
            if running:
                try:
                    self.last = self.dash.cycle(self.log)
                except Exception as e:
                    self.log(f"cycle 异常: {e}")
                if hasattr(self, "on_cycle"):
                    self.on_cycle(self.last)
            self._wake.wait(self.interval)
            self._wake.clear()


# ── 使用说明 ─────────────────────────────────────────────────────────────────

HELP_TEXT = """【配置步骤】（推荐：首次运行会自动弹出「配置」窗口，按需勾选并填好即可）

① 选择要推送的数据源（用哪几家勾哪几家）
   首次启动会按本机已检测到的环境智能预选，也可随时在「配置」窗口
   顶部或主界面复选框中调整。

② Dot 推送密钥  quote0_api_key
   手机 Dot. App → More → API Key → Create API Key
   （或网页 dot.mindreset.tech/panel → API Keys 页创建）
   密钥只显示一次，注意保存；以 dot_app_ 开头

③ 设备序列号  quote0_device_id
   Dot. App 的设备设置页可查（一串大写字母 + 数字）

④ 循环卡片  card_gpt / card_glm / card_agy
   Dot. App → Content Studio → 启用几个数据源就在设备播放列表里添加
   几张「Image API」卡片（避免互相覆盖）
   然后点「获取卡片并自动填入」即可——卡片 key 在 App 界面看不到，
   程序会通过官方接口查询并自动填入。

⑤ 各数据源授权（仅已勾选项需要）
   - GLM：纯 API 调用，填智谱开放平台 open.bigmodel.cn 的 API Key
   - ChatGPT：只读本机 ~/.codex/auth.json（未登录/约 10 天闲置过期时，
     在「配置」窗口点登录或终端跑一次 `codex` 即恢复；不想装 Codex 可取消勾选
     或临时填 codex_access_token 字段）
   - Google Antigravity：免填密钥！在「配置」窗口点「一键后台下载安装」
     官方 CLI（约 318 MB，装于用户目录、免管理员、SHA-512 校验、支持断点续传）。
     若本机已登录桌面版会自动免登就绪；否则点「打开窗口登录 Google」完成授权。

【常见问题】
   401 / 身份验证失败   → key 填错，或复制时带了引号
   NO CLI / AUTH ERR   → 打开「配置」窗口安装官方 CLI 或重新登录
   推送 404            → 卡片 key 不对，或播放列表里没加 Image API 卡片
   屏上时间戳一直不变   → 刷新间隔未到；点「立即刷新」试试
   改了 config.json    → 托盘图标右键退出程序，再重新打开

【运行方式】
   双击 = 预览窗口；窗口的关闭按钮 = 最小化到托盘继续后台刷新
   托盘图标右键 = 显示窗口 / 立即刷新 / 开机自启 / 退出（真正退出只在这里）
   开机自启：直接在「配置」窗口、主界面底部或托盘右键菜单勾选「开机自启」即可
   （免命令行；命令行 --install-autostart / --uninstall-autostart 仍兼容保留）
"""


def probe_device(api_key: str, dev: str) -> tuple[bool, str, dict | None]:
    """「测试并保存」用的连通性探测：验证 Dot 密钥+设备号并顺带取卡片。

    返回 (是否成功, 给用户看的结果消息, loop/fixed 卡片 key 表)。"""
    for tt in ("loop", "fixed"):
        try:
            r = requests.get(
                f"{API_BASE}/api/authV2/open/device/{dev}/{tt}/list",
                headers={"Authorization": f"Bearer {api_key}"}, timeout=15)
        except requests.RequestException as e:
            return False, f"网络错误（{type(e).__name__}），检查网络后重试", None
        if r.status_code in (401, 403):
            return False, "密钥无效（401/403）：quote0_api_key 不对或已作废", None
        if r.status_code == 404:
            return False, "设备未找到（404）：quote0_device_id 不对", None
        if not r.ok:
            return False, f"服务异常 HTTP {r.status_code}，稍后再试", None
        try:
            body = r.json()
        except ValueError:
            return False, "服务返回异常数据，稍后再试", None
        if not isinstance(body, list):
            continue
        keys = [c.get("key") for c in body
                if isinstance(c, dict) and c.get("type") == "IMAGE_API"]
        if tt == "loop" and keys:      # 拿到循环卡片即可判定成功
            return True, "", {"loop": keys, "fixed": []}
    # loop 空/失败但接口都通——再补一次 fixed 的真实结果
    try:
        r = requests.get(
            f"{API_BASE}/api/authV2/open/device/{dev}/fixed/list",
            headers={"Authorization": f"Bearer {api_key}"}, timeout=15)
        fixed = [c.get("key") for c in r.json()
                 if isinstance(c, dict) and c.get("type") == "IMAGE_API"] if r.ok else []
    except Exception:
        fixed = []
    return True, "连接成功（循环列表暂无 Image API 卡片，去 App 添加两张后再来获取）", {"loop": [], "fixed": fixed}


def _fetch_image_cards(api_key: str, dev: str) -> dict[str, list[str]]:
    """loop/fixed 两个列表里的 IMAGE_API 卡片 key，失败返回空 dict。"""
    out = {}
    for tt in ("loop", "fixed"):
        try:
            r = requests.get(
                f"{API_BASE}/api/authV2/open/device/{dev}/{tt}/list",
                headers={"Authorization": f"Bearer {api_key}"}, timeout=15)
            out[tt] = [c.get("key") for c in r.json()
                       if isinstance(c, dict) and c.get("type") == "IMAGE_API"]
        except Exception:
            out[tt] = []
    return out


def _card_unfilled(val: str) -> bool:
    """卡片字段还是占位符/空 = 未配置（真实 taskKey 是纯 ASCII 短串）。"""
    return (not val) or ("填" in val) or ("taskKey" in val) or (not val.isascii())


def auto_fill_cards(cfg: dict) -> str:
    """密钥+设备号已填而存在未填卡片时：非破坏性地查接口补齐空位并写回 config.json。

    规则：
    - 保留已存在的合法卡片绑定（绝不覆盖用户已绑好的 card_gpt / card_glm 等）；
    - 未使用的卡片优先分给已启用但未绑卡的数据源，其次给未启用空位；
    - 仅当设备总共只有 1 张卡且全部槽位为空时，才允许共享同一张卡并提醒。"""
    key, dev = cfg.get("quote0_api_key", ""), cfg.get("quote0_device_id", "")
    if not key.startswith("dot_app_") or len(dev) < 6:
        return ("自动填入跳过：quote0_api_key / quote0_device_id 还不是有效值，"
                "填好这两个后再试。")
    cards = _fetch_image_cards(key, dev)
    keys = (cards.get("loop") or []) + (cards.get("fixed") or [])
    if not keys:
        return ("自动填入失败：设备上没有 Image API 卡片。\n"
                "请先在 Dot. App 的 Content Studio 里添加（建议按启用的数据源数量添加）。")

    used = set()
    for field, _flag, _label in PROVIDER_SLOTS:
        cur = str(cfg.get(field, "")).strip()
        if not _card_unfilled(cur):
            used.add(cur)

    unused = [k for k in keys if k not in used]
    unfilled_enabled = [(f, fl, lb) for f, fl, lb in PROVIDER_SLOTS
                        if cfg.get(fl, True) and _card_unfilled(str(cfg.get(f, "")).strip())]
    unfilled_disabled = [(f, fl, lb) for f, fl, lb in PROVIDER_SLOTS
                         if (not cfg.get(fl, True)) and _card_unfilled(str(cfg.get(f, "")).strip())]

    assigned = []
    if len(keys) == 1 and not used:
        for field, _flag, _label in PROVIDER_SLOTS:
            if cfg.get(_flag, True):
                cfg[field] = keys[0]
                assigned.append(f"{field} = {keys[0]}")
        save_config(cfg)
        return ("注意：设备上只有 1 张 Image API 卡片，已把同一个 key 填入启用的槽位"
                f"（{keys[0]}）。仪表盘会轮流覆盖显示——建议补加卡片。")

    for field, _flag, _label in unfilled_enabled + unfilled_disabled:
        if not unused:
            break
        pick = unused.pop(0)
        cfg[field] = pick
        assigned.append(f"{field} = {pick}")

    if assigned:
        save_config(cfg)

    still_missing = [lb for f, fl, lb in PROVIDER_SLOTS
                     if cfg.get(fl, True) and _card_unfilled(str(cfg.get(f, "")).strip())]
    msg = []
    if assigned:
        msg.append("已自动补齐卡片并写入 config.json：")
        msg.extend(f"    {line}" for line in assigned)
    if still_missing:
        msg.append(f"提示：设备现有 {len(keys)} 张 Image API 卡片，"
                   f"{'、'.join(still_missing)} 尚未绑定；"
                   "请去 Dot. App 补加卡片后在「配置」窗口获取填入。")
    if unused:
        msg.append(f"（另有 {len(unused)} 张多余卡片未使用：{'、'.join(unused)}）")
    return "\n".join(msg) if msg else "所有卡片绑定已就绪。"


# ── 配置窗口 ─────────────────────────────────────────────────────────────────

def make_config_window(root, cfg: dict, log, mods: dict | None = None,
                       on_saved=None, on_autostart_toggle=None,
                       autostart_listeners: list | None = None):
    """配置窗口：按需选择数据源 + 推送密钥 + Codex/Antigravity 本机环境引导 + 卡片绑定。"""
    import tkinter as tk
    from tkinter import ttk

    win = tk.Toplevel(root)
    win.title("配置")
    win.resizable(True, True)
    win.grab_set()                      # 模态：配置期间不与主窗口交叉操作

    body = tk.Frame(win)
    body.pack(fill="both", expand=True, padx=14, pady=10)

    # ── 一、选择要推送的数据源（用哪几家勾哪几家） ──────────────────────
    tk.Label(body, text="一、选择要推送的数据源（用哪几家勾哪几家）",
             font=("Microsoft YaHei", 10, "bold")).pack(anchor="w")

    dlg_enable_vars = {
        flag: tk.BooleanVar(value=bool(cfg.get(flag, True)))
        for _, flag, _ in PROVIDER_SLOTS
    }
    toggle_row = tk.Frame(body)
    toggle_row.pack(fill="x", pady=(2, 4))
    for _cf, flag, label in PROVIDER_SLOTS:
        tk.Checkbutton(toggle_row, text=label, variable=dlg_enable_vars[flag]).pack(
            side="left", padx=(0, 14))
    tk.Label(toggle_row, text="（未勾选项跳过校验与推送）", fg="#888",
             font=("Microsoft YaHei", 8)).pack(side="left")

    # ── 二、推送与各数据源设置 ───────────────────────────────────────────
    tk.Label(body, text="\n二、推送与各数据源设置",
             font=("Microsoft YaHei", 10, "bold")).pack(anchor="w")

    def looks_real(v: str) -> bool:
        """真实值=纯 ASCII 且不含占位符字样；模板占位符留空让用户粘贴。"""
        return bool(v) and v.isascii() and "填" not in v and "taskKey" not in v

    def field_row(parent, label, initial, validate=None, secret=False):
        row = tk.Frame(parent)
        row.pack(fill="x", pady=3)
        lbl_w = tk.Label(row, text=label, width=18, anchor="w")
        lbl_w.pack(side="left")
        var = tk.StringVar(value=initial if looks_real(initial) else "")
        ent = tk.Entry(row, textvariable=var, width=44,
                       show="•" if secret else "")
        ent.pack(side="left", fill="x", expand=True)
        hint = tk.Label(row, text="", fg="#0a7d32", width=4)
        hint.pack(side="left")

        def check(*_):
            if validate:
                val = var.get().strip()
                if not val:
                    hint.config(text="", fg="#0a7d32")
                    return
                ok, _msg = validate(val)
                hint.config(text="✓" if ok else "✗",
                            fg="#0a7d32" if ok else "#c22")
        var.trace_add("write", check)
        check()
        return var, lbl_w

    def v_dot(v):   return (v.startswith("dot_app_") and len(v) > 12, "以 dot_app_ 开头")
    def v_dev(v):   return (len(v) >= 6 and v.isascii(), "设备序列号")
    def v_glm(v):   return (len(v) >= 20 and "填" not in v and v.isascii(), "智谱 API Key")

    var_key, _ = field_row(body, "Quote/0 推送密钥", cfg.get("quote0_api_key", ""), v_dot, secret=True)
    var_dev, _ = field_row(body, "设备序列号", cfg.get("quote0_device_id", ""), v_dev)
    var_glm, lbl_glm = field_row(body, "GLM 密钥", cfg.get("glm_api_key", ""), v_glm, secret=True)

    # ── ChatGPT (Codex) 本机凭证状态 ─────────────────────────────────────
    codex_box = tk.Frame(body)
    codex_box.pack(fill="x", pady=(6, 2))
    tk.Label(codex_box, text="ChatGPT (Codex) 本机环境：",
             font=("Microsoft YaHei", 9, "bold")).pack(anchor="w")
    codex_state_lbl = tk.Label(codex_box, text="正在检测本机 Codex 登录凭证…",
                               fg="#666", anchor="w", justify="left", wraplength=540)
    codex_state_lbl.pack(anchor="w")
    codex_btn_row = tk.Frame(codex_box)
    codex_btn_row.pack(fill="x", pady=(2, 1))
    btn_codex_login = tk.Button(codex_btn_row, text="打开终端登录 Codex")
    btn_codex_recheck = tk.Button(codex_btn_row, text="重新检测")
    codex_env_cache = {"state": "no_cli", "bin": None, "text": ""}

    def _render_codex_state():
        for b in (btn_codex_login, btn_codex_recheck):
            b.pack_forget()
        if not dlg_enable_vars["enable_gpt"].get():
            codex_state_lbl.config(text="（未勾选 ChatGPT，跳过本机 Codex 检测）", fg="#888")
            return
        st = codex_env_cache.get("state")
        txt = codex_env_cache.get("text") or ""
        if st == "ready":
            codex_state_lbl.config(text=txt, fg="#0a7d32")
            btn_codex_recheck.pack(side="left")
        elif st == "no_auth":
            codex_state_lbl.config(text=txt, fg="#b80")
            btn_codex_login.config(state="normal")
            btn_codex_login.pack(side="left")
            btn_codex_recheck.pack(side="left", padx=8)
        else:
            codex_state_lbl.config(text=txt, fg="#b80")
            btn_codex_recheck.pack(side="left")

    def _probe_codex():
        codex_env_cache.update(probe_codex_env(cfg))
        _render_codex_state()

    def do_codex_login():
        cbin = codex_env_cache.get("bin")
        if not cbin:
            return
        btn_codex_login.config(state="disabled")
        btn_codex_recheck.config(state="disabled")
        codex_state_lbl.config(text="已弹出终端窗口，请按提示完成 Codex 登录…", fg="#666")
        def run():
            ok, msg = start_codex_login(cbin)
            log(f"Codex 登录：{'成功' if ok else '未完成'} — {msg}")
            def done():
                if not win.winfo_exists():
                    return
                btn_codex_login.config(state="normal")
                btn_codex_recheck.config(state="normal")
                _probe_codex()
                if not ok:
                    codex_state_lbl.config(text=f"✗ {msg}", fg="#c22")
            if win.winfo_exists():
                win.after(0, done)
        threading.Thread(target=run, daemon=True).start()

    btn_codex_login.config(command=do_codex_login)
    btn_codex_recheck.config(command=_probe_codex)

    # ── Google Antigravity 环境（官方 CLI，免填密钥） ────────────────────
    agy_mod = (mods or {}).get("agy")
    agy_box = tk.Frame(body)
    agy_box.pack(fill="x", pady=(6, 2))
    tk.Label(agy_box, text="Google Antigravity 本机环境（官方 CLI，免填密钥）：",
             font=("Microsoft YaHei", 9, "bold")).pack(anchor="w")
    agy_state_lbl = tk.Label(agy_box, text="正在检测本机 Antigravity CLI 状态…",
                             fg="#666", anchor="w", justify="left", wraplength=540)
    agy_state_lbl.pack(anchor="w")

    agy_btn_row = tk.Frame(agy_box)
    agy_btn_row.pack(fill="x", pady=(2, 2))
    btn_agy_install = tk.Button(agy_btn_row, text="一键后台下载安装")
    btn_agy_login = tk.Button(agy_btn_row, text="打开窗口登录 Google")
    btn_agy_recheck = tk.Button(agy_btn_row, text="重新检测")

    agy_prog = ttk.Progressbar(agy_box, mode="determinate", maximum=100, length=420)
    agy_prog_lbl = tk.Label(agy_box, text="", fg="#555", anchor="w")
    agy_env_cache = {"state": "unknown", "version": ""}

    def _hide_agy_prog():
        agy_prog.pack_forget()
        agy_prog_lbl.pack_forget()

    def _show_agy_prog():
        if not agy_prog.winfo_ismapped():
            agy_prog.pack(fill="x", pady=(3, 1))
            agy_prog_lbl.pack(anchor="w")

    def _render_agy_state(env: dict):
        agy_env_cache.update(env)
        for b in (btn_agy_install, btn_agy_login, btn_agy_recheck):
            b.pack_forget()
        if not dlg_enable_vars["enable_agy"].get():
            agy_state_lbl.config(text="（未勾选 Antigravity，跳过本机 CLI 检测）", fg="#888")
            _hide_agy_prog()
            return
        state_name = env.get("state")
        if state_name == "ready":
            ver = env.get("version") or "已安装"
            agy_state_lbl.config(text=f"✓ Antigravity CLI 已就绪（{ver}）", fg="#0a7d32")
            btn_agy_recheck.pack(side="left")
            btn_agy_login.config(text="切换账号", state="normal")
            btn_agy_login.pack(side="left", padx=8)
            _hide_agy_prog()
        elif state_name == "no_auth":
            agy_state_lbl.config(text="⚠ CLI 已安装，需在弹出窗口/浏览器登录一次 Google 账号", fg="#b80")
            btn_agy_login.config(text="打开窗口登录 Google", state="normal")
            btn_agy_login.pack(side="left")
            btn_agy_recheck.pack(side="left", padx=8)
            _hide_agy_prog()
        else:
            agy_state_lbl.config(
                text="⚠ 未检测到官方 CLI 组件（约 318 MB，装于用户目录；若本机已登录桌面版，装完自动免登就绪）",
                fg="#b80")
            btn_agy_install.config(state="normal")
            btn_agy_install.pack(side="left")
            btn_agy_recheck.pack(side="left", padx=8)

    def _probe_agy_async(trigger_refresh_if_ready: bool = False):
        if not dlg_enable_vars["enable_agy"].get():
            _render_agy_state(agy_env_cache)
            return
        if agy_mod is None:
            agy_state_lbl.config(text="✗ Antigravity 模块未加载", fg="#c22")
            return
        with _AGY_DL["lock"]:
            downloading = _AGY_DL["running"]
        if downloading:
            _poll_agy_download()
            return
        agy_state_lbl.config(text="正在检测本机 Antigravity CLI 状态…", fg="#666")
        def run():
            env = agy_mod.probe_environment()
            def done():
                if not win.winfo_exists():
                    return
                _render_agy_state(env)
                if trigger_refresh_if_ready and env.get("state") == "ready" and on_saved:
                    on_saved()
            if win.winfo_exists():
                win.after(0, done)
        threading.Thread(target=run, daemon=True).start()

    def _poll_agy_download():
        if not win.winfo_exists():
            return
        with _AGY_DL["lock"]:
            running = _AGY_DL["running"]
            done_b = _AGY_DL["done"]
            total_b = _AGY_DL["total"]
            err = _AGY_DL["error"]
            finished = _AGY_DL["finished"]

        if running:
            btn_agy_install.config(state="disabled")
            btn_agy_recheck.config(state="disabled")
            if not btn_agy_install.winfo_ismapped():
                btn_agy_install.pack(side="left")
            agy_state_lbl.config(text="正在后台下载官方 Antigravity CLI（不影响其他卡片刷新）…", fg="#666")
            _show_agy_prog()
            if total_b > 0:
                pct = min(100.0, done_b * 100.0 / total_b)
                agy_prog["mode"] = "determinate"
                agy_prog["value"] = pct
                agy_prog_lbl.config(
                    text=f"正在下载官方 CLI: {done_b / (1024 * 1024):.1f} / {total_b / (1024 * 1024):.1f} MB ({pct:.0f}%)…",
                    fg="#555")
            else:
                agy_prog_lbl.config(
                    text=f"正在连接官方下载源… ({done_b / (1024 * 1024):.1f} MB)", fg="#555")
            win.after(250, _poll_agy_download)
            return

        btn_agy_install.config(state="normal")
        btn_agy_recheck.config(state="normal")
        if err:
            agy_prog["value"] = 0
            agy_prog_lbl.config(text=f"✗ 下载/校验失败：{err}", fg="#c22")
            _probe_agy_async()
        elif finished:
            agy_prog["value"] = 100
            agy_prog_lbl.config(text="✓ 官方 CLI 安装与 SHA-512 校验完成", fg="#0a7d32")
            _probe_agy_async(trigger_refresh_if_ready=True)

    def do_agy_install():
        if agy_mod is None:
            return
        with _AGY_DL["lock"]:
            if _AGY_DL["running"]:
                return
            _AGY_DL.update(running=True, done=0, total=0, error="", finished=False)
        log("开始后台下载官方 Antigravity CLI…")
        def progress_cb(done_b, total_b):
            with _AGY_DL["lock"]:
                _AGY_DL["done"] = done_b
                _AGY_DL["total"] = total_b
        def run():
            try:
                path = agy_mod.install_cli(progress_cb=progress_cb)
                with _AGY_DL["lock"]:
                    _AGY_DL.update(running=False, finished=True, error="")
                log(f"官方 Antigravity CLI 已安装：{path}")
            except Exception as e:
                with _AGY_DL["lock"]:
                    _AGY_DL.update(running=False, finished=False, error=str(e)[:160])
                log(f"Antigravity CLI 安装失败：{e}")
        threading.Thread(target=run, daemon=True).start()
        _poll_agy_download()

    def do_agy_login():
        if agy_mod is None:
            return
        btn_agy_login.config(state="disabled")
        btn_agy_recheck.config(state="disabled")
        agy_state_lbl.config(text="已弹出官方登录窗口，请在窗口/浏览器中完成 Google 授权…", fg="#666")
        def run():
            ok, msg = agy_mod.start_browser_login()
            log(f"Antigravity Google 登录：{'成功' if ok else '未完成'} — {msg}")
            def done():
                if not win.winfo_exists():
                    return
                btn_agy_login.config(state="normal")
                btn_agy_recheck.config(state="normal")
                if not ok:
                    agy_state_lbl.config(text=f"✗ {msg}", fg="#c22")
                _probe_agy_async(trigger_refresh_if_ready=ok)
            if win.winfo_exists():
                win.after(0, done)
        threading.Thread(target=run, daemon=True).start()

    btn_agy_install.config(command=do_agy_install)
    btn_agy_login.config(command=do_agy_login)
    btn_agy_recheck.config(command=lambda: _probe_agy_async(trigger_refresh_if_ready=True))

    def _on_toggle_change(*_):
        glm_on = bool(dlg_enable_vars["enable_glm"].get())
        lbl_glm.config(text="GLM 密钥" if glm_on else "GLM 密钥 (未启用)")
        _render_codex_state()
        if dlg_enable_vars["enable_agy"].get() and agy_env_cache.get("state") == "unknown":
            _probe_agy_async()
        else:
            _render_agy_state(agy_env_cache)

    for var in dlg_enable_vars.values():
        var.trace_add("write", _on_toggle_change)

    lbl_glm.config(text="GLM 密钥" if dlg_enable_vars["enable_glm"].get() else "GLM 密钥 (未启用)")
    _probe_codex()
    _probe_agy_async()

    # ── 三、卡片绑定（按勾选的数据源数量在 Dot. App 添加 Image API 卡片） ──
    tk.Label(body, text="\n三、卡片绑定（按上方勾选的数据源数量在 Dot. App 添加 Image API 卡片）",
             font=("Microsoft YaHei", 10, "bold")).pack(anchor="w")

    card_row = tk.Frame(body)
    card_row.pack(fill="x", pady=2)
    btn_fetch = tk.Button(card_row, text="获取卡片并自动填入")
    btn_fetch.pack(side="left")
    fetch_state = tk.Label(card_row, text="", fg="#666", wraplength=380, justify="left")
    fetch_state.pack(side="left", padx=8)

    card_vars = {}
    card_cbs = {}
    for field, _flag, label in PROVIDER_SLOTS:
        row = tk.Frame(body)
        row.pack(fill="x", pady=2)
        tk.Label(row, text=f"{label} 卡片", width=18, anchor="w").pack(side="left")
        v = tk.StringVar(value=cfg.get(field, ""))
        cb = ttk.Combobox(row, textvariable=v, width=40)
        cb.pack(side="left", fill="x", expand=True)
        card_vars[field] = v
        card_cbs[field] = cb

    result = tk.Label(body, text="", fg="#0a7d32", wraplength=540, justify="left")
    result.pack(anchor="w", pady=(6, 0))

    tk.Label(body, text="高级字段（Codex token / 团队版 org·project / agy_bin）仍需手动编辑"
                        " config.json，见「使用说明」",
             fg="#999", font=("Microsoft YaHei", 8)).pack(anchor="w", pady=(4, 0))

    def do_fetch():
        key, dev = var_key.get().strip(), var_dev.get().strip()
        if not key.startswith("dot_app_") or len(dev) < 6:
            fetch_state.config(text="✗ 请先正确填写上面两项", fg="#c22")
            return
        fetch_state.config(text="查询中…", fg="#666")
        btn_fetch.config(state="disabled")

        def run():
            ok, msg, cards = probe_device(key, dev)
            keys = ((cards or {}).get("loop") or []) + ((cards or {}).get("fixed") or [])
            def done():
                btn_fetch.config(state="normal")
                if not ok:
                    fetch_state.config(text="✗ " + msg, fg="#c22")
                    return
                values = keys or []
                for cb in card_cbs.values():
                    cb["values"] = values
                if not values:
                    fetch_state.config(text="⚠ 连接成功但没有 Image API 卡片，去 App 添加后再获取", fg="#b80")
                    return

                is_on = lambda fl: bool(dlg_enable_vars[fl].get())
                valid_set = set(values)
                kept = set()
                # 优先保留当前已勾选数据源的合法绑定（释放已取消勾选项占用的卡片）
                for field, fl, _lbl in PROVIDER_SLOTS:
                    if not is_on(fl):
                        continue
                    cur = card_vars[field].get().strip()
                    if cur in valid_set and cur not in kept:
                        kept.add(cur)
                    elif cur and cur not in valid_set:
                        card_vars[field].set("")

                unused = [k for k in values if k not in kept]
                for field, fl, _lbl in PROVIDER_SLOTS:
                    if is_on(fl) and not card_vars[field].get().strip():
                        if not unused:
                            break
                        card_vars[field].set(unused.pop(0))

                # 未勾选项若原本绑着未被占用的合法卡则保留，否则清空避免重复冲突
                for field, fl, _lbl in PROVIDER_SLOTS:
                    if is_on(fl):
                        continue
                    cur = card_vars[field].get().strip()
                    if cur in unused:
                        unused.remove(cur)
                    elif cur:
                        card_vars[field].set("")

                enabled_count = sum(1 for _, fl, _ in PROVIDER_SLOTS if is_on(fl))
                if len(values) < enabled_count:
                    fetch_state.config(
                        text=f"⚠ 找到 {len(values)} 张卡片，当前勾选了 {enabled_count} 个数据源；"
                             "请去 Dot. App 补加 Image API 卡片",
                        fg="#b80")
                else:
                    fetch_state.config(
                        text=f"✓ 找到 {len(values)} 张卡片，已优先分配给勾选项（可下拉调整）",
                        fg="#0a7d32")
            if win.winfo_exists():
                win.after(0, done)
        threading.Thread(target=run, daemon=True).start()

    btn_fetch.config(command=do_fetch)

    def do_save():
        if not any(v.get() for v in dlg_enable_vars.values()):
            result.config(text="✗ 请至少勾选一个要推送的数据源", fg="#c22")
            return
        key, dev, glm = var_key.get().strip(), var_dev.get().strip(), var_glm.get().strip()
        if not (v_dot(key)[0] and v_dev(dev)[0]):
            result.config(text="✗ 推送密钥或设备序列号格式不对，请按提示修正", fg="#c22")
            return
        glm_on = bool(dlg_enable_vars["enable_glm"].get())
        if (glm_on or glm) and not v_glm(glm)[0]:
            result.config(text="✗ GLM 已勾选，请填写真实 GLM 密钥（或取消上方 GLM 勾选）", fg="#c22")
            return
        result.config(text="测试中…", fg="#666")

        def run():
            ok, msg, _cards = probe_device(key, dev)
            def done():
                if not ok:
                    result.config(text="✗ " + msg, fg="#c22")
                    return
                for _cf, fl, _lb in PROVIDER_SLOTS:
                    cfg[fl] = bool(dlg_enable_vars[fl].get())
                cfg["quote0_api_key"], cfg["quote0_device_id"] = key, dev
                cfg["glm_api_key"] = glm
                os.environ["GLM_API_KEY"] = glm
                if mods and "glm" in mods:
                    mods["glm"].GLM_API_KEY = glm
                for field, _flag, _lbl in PROVIDER_SLOTS:
                    cfg[field] = card_vars[field].get().strip()
                save_config(cfg)          # 即存即生效：推送每轮都读当前配置
                log("配置已保存（配置窗口）")
                missing = [lb for f, fl, lb in PROVIDER_SLOTS
                           if cfg.get(fl, True) and _card_unfilled(str(cfg.get(f, "")).strip())]
                bits = ["✓ 连接成功，配置已保存并立即生效"]
                if missing:
                    bits.append(f"（{'、'.join(missing)} 尚未绑卡：点「获取卡片并自动填入」）")
                result.config(text="  ".join(bits), fg="#0a7d32")
                if on_saved:
                    on_saved()
            if win.winfo_exists():
                win.after(0, done)
        threading.Thread(target=run, daemon=True).start()

    # ── 四、系统运行设置 ──────────────────────────────────────────────────
    tk.Label(body, text="\n四、系统运行设置",
             font=("Microsoft YaHei", 10, "bold")).pack(anchor="w")

    auto_row = tk.Frame(body)
    auto_row.pack(fill="x", pady=2)
    dlg_auto_var = tk.BooleanVar(value=is_autostart_enabled())
    chk_auto = tk.Checkbutton(
        auto_row,
        text="开机自动启动（登录 Windows 后静默驻留右下角托盘后台刷新）",
        variable=dlg_auto_var,
    )
    chk_auto.pack(side="left")
    auto_hint = tk.Label(
        auto_row,
        text="✓ 已开启" if dlg_auto_var.get() else "未开启",
        fg="#0a7d32" if dlg_auto_var.get() else "#888",
    )
    auto_hint.pack(side="left", padx=8)

    def _sync_dlg_auto(enabled: bool):
        if not win.winfo_exists():
            return
        dlg_auto_var.set(bool(enabled))
        chk_auto.config(state="normal")
        auto_hint.config(
            text="✓ 已开启" if enabled else "未开启",
            fg="#0a7d32" if enabled else "#888",
        )

    if autostart_listeners is not None:
        autostart_listeners.append(_sync_dlg_auto)

        def _cleanup_auto_listener(evt=None):
            if evt is None or evt.widget is win:
                if _sync_dlg_auto in autostart_listeners:
                    autostart_listeners.remove(_sync_dlg_auto)

        win.bind("<Destroy>", _cleanup_auto_listener, add="+")

    def do_toggle_auto():
        want = bool(dlg_auto_var.get())
        chk_auto.config(state="disabled")
        auto_hint.config(text="设置中…", fg="#666")
        if on_autostart_toggle is not None:
            on_autostart_toggle(want, lambda _ok, actual, _msg: _sync_dlg_auto(actual))
            return

        def run():
            ok, msg = set_autostart(want)
            actual = is_autostart_enabled()
            log(msg)
            def done():
                _sync_dlg_auto(actual)
                if not ok:
                    auto_hint.config(text="✗ 设置失败", fg="#c22")
            if win.winfo_exists():
                win.after(0, done)
        threading.Thread(target=run, daemon=True).start()

    chk_auto.config(command=do_toggle_auto)

    btns = tk.Frame(body)
    btns.pack(fill="x", pady=(10, 0))
    tk.Button(btns, text="测试并保存", command=do_save).pack(side="left")
    tk.Button(btns, text="关闭", command=win.destroy).pack(side="left", padx=8)

    return win


# ── Tkinter 预览窗口 ─────────────────────────────────────────────────────────

def _fmt(name: str, entry: dict | None) -> str:
    if not entry:
        return "拉取失败/未配置"
    head = None
    if entry.get("stale"):
        ek = entry.get("err_kind")
        why = "缺少 CLI 组件" if ek == "nocli" else ("密钥/登录失效" if ek == "auth" else "网络错误")
        head = f"⚠ {why}，显示 {entry.get('ts', '?')} 的快照"
    elif not entry.get("ok"):
        return "拉取失败/未配置"
    sn = entry.get("sn") or {}
    lines = []
    if name == "Antigravity" and sn.get("rows"):
        for r in sn["rows"][:3]:
            u = r.get("used_percent")
            if u is not None:
                lines.append(f"{r.get('label', '?'):4s} 已用 {u}%   重置 {r.get('reset', '?')}")
    else:
        if sn.get("short_used_percent") is not None:
            lines.append(f"{sn.get('short_label', '5h'):4s} 已用 {sn['short_used_percent']}%   重置 {sn.get('short_reset', '?')}")
        if sn.get("long_used_percent") is not None:
            lines.append(f"{sn.get('long_label', 'Wk'):4s} 已用 {sn['long_used_percent']}%   重置 {sn.get('long_reset', '?')}")
    if name == "ChatGPT":
        lines.append(f"重置额度包 {sn.get('resets_available')}")
    elif name == "GLM":
        mcp = sn.get("mcp")
        if mcp:
            lines.append(f"MCP 剩余 {mcp.get('remaining')}/{mcp.get('total')}  重置 {mcp.get('reset')}")
    elif name == "Antigravity":
        if sn.get("credits") is not None:
            lines.append(f"AI 积分剩余 {sn['credits']}")
    if entry.get("unmapped_card"):
        lines.append("（未绑定卡片，仅本地预览）")
    return (head + "\n" if head else "") + "\n".join(lines)


def run_ui(dash: Dashboard, cfg: dict, start_hidden: bool = False,
           auto_open_config: bool = False):
    import tkinter as tk
    from tkinter import messagebox, ttk
    from PIL import Image, ImageTk

    SCALE = 1.2
    IMG_W, IMG_H = int(296 * SCALE), int(152 * SCALE)   # 预览图固定像素位
    root = tk.Tk()
    root.title(f"Quote/0 用量监控 v{__version__}")
    log_file = dash.tmp / "monitor.log"

    log_lines: list[str] = []
    state = {
        "photo": {},
        "panels": {},
        "check_vars": {},
        "autostart_var": tk.BooleanVar(value=is_autostart_enabled()),
        "autostart_busy": False,
        "autostart_listeners": [],
    }

    def _flush_log_ui():
        if "text" in state and state["text"].winfo_exists():
            t = state["text"]
            t.config(state="normal")
            t.delete("1.0", "end")
            t.insert("1.0", "\n".join(log_lines[-12:]))
            t.config(state="disabled")

    def log(msg: str):
        stamp = datetime.now().strftime("%H:%M:%S")
        line = f"[{stamp}] {msg}"
        log_lines.append(line)
        del log_lines[:-200]
        with open(log_file, "a", encoding="utf-8") as f:   # 托盘模式下也留痕
            f.write(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}\n")
        if threading.current_thread() is threading.main_thread():
            _flush_log_ui()
        else:
            try:
                root.after(0, _flush_log_ui)
            except Exception:
                pass

    # 密钥/设备号已填而有启用的卡片未填 → 非破坏性自动查接口补卡
    if any(cfg.get(fl, True) and _card_unfilled(str(cfg.get(f, "")).strip())
           for f, fl, _ in PROVIDER_SLOTS):
        log(auto_fill_cards(cfg))

    engine = Engine(dash, cfg.get("interval_minutes", 5), log)

    state["top"] = tk.Frame(root)
    state["top"].pack(padx=10, pady=8)

    def build_panels():
        for w in state["top"].winfo_children():
            w.destroy()
        state["panels"].clear()
        tasks = dash.tasks()
        if not tasks:
            tk.Label(state["top"], text="所有 provider 都被关闭了", fg="#a00").pack(padx=20, pady=20)
            return
        use_two_rows = (len(tasks) == 3 and root.winfo_screenwidth() < 1180)
        for col, (name, key, _fetch, _render, _kf, png_name) in enumerate(tasks):
            panel = tk.LabelFrame(state["top"], text=name)
            if use_two_rows:
                panel.grid(row=col // 2, column=col % 2, padx=8, pady=4, sticky="n")
            else:
                panel.grid(row=0, column=col, padx=8, sticky="n")
            img_label = tk.Label(panel)
            img_label.pack(padx=6, pady=6)
            info = tk.Label(panel, text="等待首次刷新…", justify="left",
                            font=("Consolas", 10), anchor="w",
                            wraplength=IMG_W - 12)   # 限宽：面板宽=图片宽，永不水平裁切
            info.pack(fill="x", padx=6, pady=(0, 6))
            state["panels"][key] = (img_label, info, png_name)
            png = dash.tmp / png_name
            if png.exists():
                _show_image(state["panels"][key][0], png)
            else:
                _placeholder(img_label)

    def _show_image(label, png: Path):
        img = Image.open(png)
        img = img.resize((IMG_W, IMG_H), Image.NEAREST)
        photo = ImageTk.PhotoImage(img)
        state["photo"][png.name] = photo          # 保持引用防 GC
        label.config(image=photo)

    def _placeholder(label):
        """未收到图时占住固定像素位——窗口尺寸从第一刻起就稳定，不再裁切。"""
        blank = tk.PhotoImage(width=IMG_W, height=IMG_H)
        state["photo"][f"blank_{id(label)}"] = blank
        label.config(image=blank)

    def fit_window():
        """按当前内容需求定窗口尺寸并锁定拖拽。Tk 只在首次映射时自动定
        尺寸，之后子控件变宽（预览图 355px、info 文本）不会带动窗口——
        右侧面板被裁掉（用户此前需手动拖宽）。显式 fit 根治；info 用
        wraplength 限宽保证宽度恒定，高度随停更横幅等增行自动调整。"""
        root.update_idletasks()
        need = (root.winfo_reqwidth(), root.winfo_reqheight())
        if (root.winfo_width(), root.winfo_height()) != need:
            root.geometry(f"{need[0]}x{need[1]}")
        root.resizable(False, False)

    def on_cycle(result):
        if not root.winfo_exists():
            return
        for key, (img_label, info, png_name) in list(state["panels"].items()):
            png = dash.tmp / png_name
            if png.exists():
                _show_image(img_label, png)
            info.config(text=_fmt(PROVIDER_NAMES.get(key, key),
                                  (result or {}).get(key)))
        if root.winfo_ismapped():
            fit_window()

    def on_cycle_threadsafe(result):
        try:
            root.after(0, lambda r=result: on_cycle(r))
        except Exception:
            pass

    engine.on_cycle = on_cycle_threadsafe

    text = tk.Text(root, height=8, width=86, font=("Consolas", 9),
                   state="disabled", bg="#f4f4f4")
    text.pack(padx=10, pady=4, fill="x")
    state["text"] = text

    bar = tk.Frame(root)
    bar.pack(pady=6, fill="x", padx=10)

    def tick():
        if root.winfo_exists():
            state["status"].config(
                text=f"自动刷新: {'开' if engine.auto else '停'}   间隔 {engine.interval // 60} 分钟")
            root.after(1000, tick)

    def show_help():
        win = tk.Toplevel(root)
        win.title("使用说明 — 配置指引")
        win.geometry("620x540")
        frame = tk.Frame(win)
        frame.pack(fill="both", expand=True, padx=8, pady=8)
        txt = tk.Text(frame, wrap="word", font=("Microsoft YaHei", 10),
                      padx=12, pady=10)
        sb = tk.Scrollbar(frame, command=txt.yview)
        txt.config(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        txt.pack(side="left", fill="both", expand=True)
        txt.insert("1.0", HELP_TEXT)
        txt.config(state="disabled")
        tk.Button(win, text="关闭", command=win.destroy).pack(pady=(0, 8))

    def apply_autostart_async(want: bool, done_cb=None):
        if state["autostart_busy"]:
            actual = is_autostart_enabled()
            state["autostart_var"].set(actual)
            if done_cb:
                done_cb(False, actual, "正在处理上一次切换，请稍候")
            return
        state["autostart_busy"] = True

        def run():
            ok, msg = set_autostart(want)

            def done():
                state["autostart_busy"] = False
                actual = is_autostart_enabled()
                state["autostart_var"].set(actual)
                if tray["icon"] is not None:
                    try:
                        tray["icon"].update_menu()
                    except Exception:
                        pass
                for fn in list(state["autostart_listeners"]):
                    try:
                        fn(actual)
                    except Exception:
                        if fn in state["autostart_listeners"]:
                            state["autostart_listeners"].remove(fn)
                log(msg)
                if done_cb:
                    done_cb(ok, actual, msg)
                if not ok:
                    messagebox.showerror("开机自启设置失败", msg)

            try:
                root.after(0, done)
            except Exception:
                state["autostart_busy"] = False

        threading.Thread(target=run, daemon=True).start()

    def _on_config_saved():
        for _cf, fl, _lb in PROVIDER_SLOTS:
            if fl in state["check_vars"]:
                state["check_vars"][fl].set(bool(cfg.get(fl, True)))
        build_panels()
        fit_window()
        engine.refresh_now()

    def show_config():
        make_config_window(
            root,
            cfg,
            log,
            mods=dash.mods,
            on_saved=_on_config_saved,
            on_autostart_toggle=apply_autostart_async,
            autostart_listeners=state["autostart_listeners"],
        )

    tk.Button(bar, text="立即刷新", command=engine.refresh_now).pack(side="left", padx=3)
    tk.Button(bar, text="暂停/继续",
              command=lambda: (setattr(engine, "auto", not engine.auto),
                               log(f"自动刷新已{'开启' if engine.auto else '暂停'}"))
              ).pack(side="left", padx=3)

    def on_interval(_evt=None):
        m = int(interval_var.get())
        engine.set_interval(m)
        cfg["interval_minutes"] = m
        save_config(cfg)
        log(f"刷新间隔已设为 {m} 分钟（已写入 config.json）")

    ttk.Label(bar, text="  间隔(分钟):").pack(side="left")
    interval_var = tk.StringVar(value=str(cfg.get("interval_minutes", 5)))
    cb = ttk.Combobox(bar, textvariable=interval_var, width=4, state="readonly",
                      values=[str(m) for m in INTERVAL_CHOICES])
    cb.pack(side="left", padx=2)
    cb.bind("<<ComboboxSelected>>", on_interval)

    def provider_toggle(field: str, name: str):
        def _toggle():
            cfg[field] = bool(state["check_vars"][field].get())
            save_config(cfg)
            build_panels()
            fit_window()
            log(f"{name} 已{'启用' if cfg[field] else '停用'}（已写入 config.json）")
        return _toggle

    for idx, (_card_f, flag, label) in enumerate(PROVIDER_SLOTS):
        var = tk.BooleanVar(value=bool(cfg.get(flag, True)))
        state["check_vars"][flag] = var
        tk.Checkbutton(bar, text=label, variable=var,
                       command=provider_toggle(flag, label)).pack(
            side="left", padx=(14 if idx == 0 else 2, 2))

    tk.Label(bar, text="|", fg="#bbb").pack(side="left", padx=(8, 4))
    tk.Checkbutton(
        bar,
        text="开机自启",
        variable=state["autostart_var"],
        command=lambda: apply_autostart_async(bool(state["autostart_var"].get())),
    ).pack(side="left", padx=2)

    tk.Button(bar, text="使用说明", command=show_help).pack(side="right", padx=3)
    tk.Button(bar, text="配置", command=show_config).pack(side="right", padx=3)

    state["status"] = tk.Label(bar, text="")
    state["status"].pack(side="right", padx=6)

    # ── 托盘：关窗=隐藏；真正的退出只在托盘菜单里 ────────────────────────
    tray = {"icon": None}

    def _make_icon_image():
        from PIL import Image as PILImage, ImageDraw
        img = PILImage.new("L", (64, 64), 255)
        d = ImageDraw.Draw(img)
        d.rectangle([3, 3, 60, 60], outline=0, width=4)      # 屏幕外框
        d.rectangle([14, 26, 49, 49], fill=0)                 # 进度条
        d.rectangle([14, 12, 33, 20], fill=0)                 # 标题条
        return img.convert("RGBA")

    def show_window():
        root.deiconify()
        root.lift()
        root.update_idletasks()
        fit_window()      # 隐藏期间内容可能增行（停更横幅等），显示时立即校正

    def hide_window():
        root.withdraw()
        log("窗口已隐藏到托盘，后台继续刷新（托盘图标右键可退出）")
        if tray["icon"] is not None:
            try:
                tray["icon"].notify("Quote/0 监控仍在后台运行", "已最小化到托盘")
            except Exception:
                pass

    def real_quit():
        log("退出")
        if tray["icon"] is not None:
            try:
                tray["icon"].stop()
            except Exception:
                pass
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", hide_window)
    tk.Button(bar, text="隐藏到托盘", command=hide_window).pack(side="right", padx=3)
    tk.Button(bar, text="退出", command=real_quit).pack(side="right", padx=3)

    try:
        from pystray import Icon, Menu, MenuItem
        tray["icon"] = Icon(
            "quote0-monitor", _make_icon_image(), "Quote/0 用量监控",
            menu=Menu(
                MenuItem("显示窗口", lambda *_: root.after(0, show_window), default=True),
                MenuItem("立即刷新", lambda *_: root.after(0, engine.refresh_now)),
                MenuItem(
                    "开机自启",
                    lambda *_: root.after(0, lambda: apply_autostart_async(not is_autostart_enabled())),
                    checked=lambda *_: is_autostart_enabled(),
                ),
                Menu.SEPARATOR,
                MenuItem("退出", lambda *_: root.after(0, real_quit)),
            ))
        threading.Thread(target=tray["icon"].run, daemon=True).start()
    except Exception as e:      # 无 pystray 时退回旧行为：关窗即退出
        tray["icon"] = None
        root.protocol("WM_DELETE_WINDOW", real_quit)
        log(f"托盘不可用（{e}），关闭窗口将直接退出")

    if start_hidden:
        root.withdraw()

    build_panels()
    fit_window()
    engine.start()
    threading.Thread(target=repair_autostart_if_moved, args=(log,), daemon=True).start()
    tick()
    if auto_open_config:
        log("检测到首次运行（配置还是模板）——已打开配置窗口，填好并「测试并保存」即可开始")
        root.after(400, show_config)
    root.mainloop()


# ── 开机自启（当前用户启动文件夹的快捷方式，静默模式） ────────────────────────

def autostart_shortcut() -> Path:
    appdata = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    startup = Path(appdata) / "Microsoft/Windows/Start Menu/Programs/Startup"
    return startup / "quote0-monitor.lnk"


def _expected_autostart_command() -> tuple[str, str, str]:
    if _FROZEN:
        return sys.executable, "--silent", str(HERE)
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    if not pythonw.exists():
        pythonw = Path(sys.executable)      # 非 CPython 时退回当前解释器
    return str(pythonw), f'"{HERE / "monitor.py"}" --silent', str(HERE)


def is_autostart_enabled(lnk_path: Path | None = None) -> bool:
    return (lnk_path or autostart_shortcut()).is_file()


def _ps_no_window_flags() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def inspect_autostart_lnk(lnk_path: Path | None = None) -> dict:
    lnk = lnk_path or autostart_shortcut()
    if not lnk.is_file():
        return {"exists": False}
    if os.name != "nt":
        return {"exists": True, "target": ""}
    ps = (
        "$s=(New-Object -ComObject WScript.Shell).CreateShortcut($env:Q0_LNK);"
        "@{target=$s.TargetPath;args=$s.Arguments;workdir=$s.WorkingDirectory}"
        "|ConvertTo-Json -Compress"
    )
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            shell=False,
            creationflags=_ps_no_window_flags(),
            env={**os.environ, "Q0_LNK": str(lnk)},
        )
        if r.returncode == 0 and (r.stdout or "").strip():
            data = json.loads(r.stdout.strip())
            if isinstance(data, dict):
                return {"exists": True, **data}
    except Exception:
        pass
    return {"exists": True, "target": ""}


def set_autostart(enable: bool, lnk_path: Path | None = None) -> tuple[bool, str]:
    lnk = lnk_path or autostart_shortcut()
    if not enable:
        try:
            if lnk.exists():
                lnk.unlink()
        except OSError as e:
            return False, f"关闭开机自启失败：{e}"
        return True, "开机自启已关闭"

    if os.name != "nt":
        return False, "开机自启仅支持 Windows"
    try:
        lnk.parent.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        return False, f"无法访问启动目录：{e}"

    target, args, workdir = _expected_autostart_command()
    ps = (
        "$s=(New-Object -ComObject WScript.Shell).CreateShortcut($env:Q0_LNK);"
        "$s.TargetPath=$env:Q0_TARGET;"
        "$s.Arguments=$env:Q0_ARGS;"
        "$s.WorkingDirectory=$env:Q0_WD;"
        "$s.Description='Quote/0 usage monitor (silent)';"
        "$s.Save()"
    )
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            shell=False,
            creationflags=_ps_no_window_flags(),
            env={
                **os.environ,
                "Q0_LNK": str(lnk),
                "Q0_TARGET": target,
                "Q0_ARGS": args,
                "Q0_WD": workdir,
            },
        )
    except Exception as e:
        return False, f"创建启动快捷方式失败：{e}"
    if r.returncode != 0 or not lnk.is_file():
        detail = (r.stderr or r.stdout or "").strip()[:160]
        return False, f"创建启动快捷方式失败：{detail or '未知错误'}"
    return True, f"开机自启已开启（静默托盘模式：{target}）"


def repair_autostart_if_moved(log, lnk_path: Path | None = None) -> None:
    if not is_autostart_enabled(lnk_path):
        return
    info = inspect_autostart_lnk(lnk_path)
    old_target = str(info.get("target") or "").strip()
    if old_target and not Path(old_target).exists():
        ok, _msg = set_autostart(True, lnk_path=lnk_path)
        if ok:
            log("检测到开机自启快捷方式原路径已移动/失效，已自动更新为当前程序位置")


def install_autostart():
    ok, msg = set_autostart(True)
    if not ok:
        sys.exit(msg)
    print(f"{msg}\n  快捷方式: {autostart_shortcut()}")


def uninstall_autostart():
    existed = is_autostart_enabled()
    ok, msg = set_autostart(False)
    if not ok:
        sys.exit(msg)
    print(f"{msg}: {autostart_shortcut()}" if existed else "未找到开机自启快捷方式（本就没装）")


# ── 单实例锁 ─────────────────────────────────────────────────────────────────

def acquire_lock() -> bool:
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", LOCK_PORT))
        s.listen(1)
        globals()["_lock_sock"] = s      # 持有引用，进程存活期间不释放
        return True
    except OSError:
        return False


def lock_held() -> bool:
    """非占用式探测：常驻实例是否在运行（--once 自检的 429 预警用）。"""
    s = socket.socket()
    try:
        s.settimeout(1)
        return s.connect_ex(("127.0.0.1", LOCK_PORT)) == 0
    finally:
        s.close()


# ── 入口 ─────────────────────────────────────────────────────────────────────

def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--version", action="version", version=f"quote0-monitor v{__version__}")
    ap.add_argument("--silent", action="store_true", help="无界面后台模式")
    ap.add_argument("--once", action="store_true", help="单次抓取推送后退出（自检）")
    ap.add_argument("--install-autostart", action="store_true", help="安装开机自启后退出")
    ap.add_argument("--uninstall-autostart", action="store_true", help="移除开机自启后退出")
    args = ap.parse_args()

    if args.install_autostart:
        install_autostart()
        return
    if args.uninstall_autostart:
        uninstall_autostart()
        return

    fresh = not CONFIG_PATH.exists()
    cfg = load_config()
    mods = load_modules(cfg)
    dash = Dashboard(cfg, mods)

    if args.once:
        if lock_held():
            print("警告：已有常驻实例在运行——同时推送可能撞设备 429 限频，结果仅供参考。")
        if fresh:
            print(f"首次运行：已在 {HERE} 生成 config.json 模板。"
                  "请运行 python monitor.py（或双击 exe），在配置窗口里填写后自动保存。")
            sys.exit(1)
        if not dash.key.startswith("dot_app_") or len(dash.dev) < 6:
            print("未配置有效的 quote0_api_key / quote0_device_id，请先运行界面在「配置」窗口完成填写。")
            sys.exit(1)
        if any(cfg.get(fl, True) and _card_unfilled(str(cfg.get(f, "")).strip())
               for f, fl, _ in PROVIDER_SLOTS):
            print(auto_fill_cards(cfg))
        result = dash.cycle(lambda m: print(m))
        ok = all((result.get(t[1]) or {}).get("ok") for t in dash.tasks())
        sys.exit(0 if ok else 1)

    if not acquire_lock():
        msg = "quote0-monitor 已在运行（看右下角托盘图标，双击可显示窗口）。"
        if args.silent:
            print(msg)
            sys.exit(0)
        try:
            import tkinter as tk
            from tkinter import messagebox
            r = tk.Tk(); r.withdraw()
            messagebox.showinfo("quote0-monitor", msg + "\n\n本次启动自动退出。")
            r.destroy()
        except Exception:
            print(msg)
        sys.exit(0)

    if args.silent:
        run_ui(dash, cfg, start_hidden=True, auto_open_config=fresh)
    else:
        run_ui(dash, cfg, auto_open_config=fresh)


if __name__ == "__main__":
    main()
