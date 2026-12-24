"""Google Antigravity (agy) provider: official CLI locator, installer, usage fetch, snapshot builder.

数据来源：谷歌官方 Antigravity CLI (`agy usage --json`)，v1.5.22+ 原生支持的
非交互脚本命令——不抓包私有接口，不读取内部加密存储，不消耗模型对话额度。
凭证由官方统一认证层（Windows 凭据管理器）托管并自动续期，无需在 config.json
保存任何 Google 密钥或 token。
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

import requests

MANIFEST_URL_AMD64 = (
    "https://antigravity-cli-auto-updater-974169037036.us-central1.run.app"
    "/manifests/windows_amd64.json"
)
MANIFEST_URL_ARM64 = (
    "https://antigravity-cli-auto-updater-974169037036.us-central1.run.app"
    "/manifests/windows_arm64.json"
)
ALLOWED_DOWNLOAD_HOST = "storage.googleapis.com"
ALLOWED_DOWNLOAD_PREFIX = "/antigravity-public/antigravity-cli/"
_SHA512_RE = re.compile(r"^[0-9a-f]{128}$")
_CHUNK_SIZE = 1024 * 1024  # 1 MiB


def _no_window_flags() -> int:
    if os.name == "nt":
        return getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return 0


def _run_cli(args: list[str], timeout: int = 20) -> subprocess.CompletedProcess:
    return subprocess.run(
        args,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        shell=False,
        creationflags=_no_window_flags(),
    )


def _replace_with_retry(
    src: Path,
    dst: Path,
    delays: tuple[float, ...] = (0.3, 0.5, 0.8, 1.0, 1.2, 1.5, 2.0),
) -> None:
    """落盘替换时重试 PermissionError，规避 Windows Defender/杀软扫描锁文件（WinError 32）。"""
    for attempt in range(len(delays) + 1):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt >= len(delays):
                raise
            time.sleep(delays[attempt])


def default_target_path() -> Path:
    local = os.environ.get("LOCALAPPDATA", "").strip()
    if not local:
        local = str(Path.home() / "AppData" / "Local")
    return Path(local) / "agy" / "bin" / "agy.exe"


def _staging_part_path() -> Path:
    local = os.environ.get("LOCALAPPDATA", "").strip()
    if not local:
        local = str(Path.home() / "AppData" / "Local")
    return Path(local) / "antigravity" / "staging" / "agy.exe.part"


def find_agy_bin() -> Path | None:
    """按优先级定位官方 agy CLI 可执行文件。"""
    env_bin = os.environ.get("AGY_BIN", "").strip()
    if env_bin:
        p = Path(env_bin)
        if p.is_file():
            return p

    which = shutil.which("agy")
    if which:
        p = Path(which)
        if p.is_file():
            return p

    win_default = default_target_path()
    if win_default.is_file():
        return win_default

    posix_default = Path.home() / ".local" / "bin" / "agy"
    if posix_default.is_file():
        return posix_default

    return None


def _manifest_url_for_arch() -> str:
    if os.name != "nt":
        raise RuntimeError("自动下载安装目前仅支持 Windows，请按官方文档手动安装 agy CLI")
    arch = (
        os.environ.get("PROCESSOR_ARCHITEW6432")
        or os.environ.get("PROCESSOR_ARCHITECTURE")
        or platform.machine()
        or ""
    ).upper()
    if arch in ("AMD64", "X86_64"):
        return MANIFEST_URL_AMD64
    if arch in ("ARM64", "AARCH64"):
        return MANIFEST_URL_ARM64
    raise RuntimeError(f"不支持的 CPU 架构：{arch or '未知'}")


def _validate_download_url(raw_url: str) -> str:
    parsed = urlparse(str(raw_url or "").strip())
    if parsed.scheme != "https":
        raise ValueError("官方清单中的下载地址不是 HTTPS")
    if parsed.netloc != ALLOWED_DOWNLOAD_HOST:
        raise ValueError(f"官方清单下载地址域名校验失败：{parsed.netloc}")
    if not parsed.path.startswith(ALLOWED_DOWNLOAD_PREFIX):
        raise ValueError("官方清单下载地址路径前缀校验失败")
    if not parsed.path.endswith(".exe"):
        raise ValueError("官方清单下载地址不是 .exe 文件")
    if ".." in parsed.path or "\\" in parsed.path or parsed.query or parsed.fragment:
        raise ValueError("官方清单下载地址包含非法字符或参数")
    return f"https://{ALLOWED_DOWNLOAD_HOST}{parsed.path}"


def install_cli(progress_cb=None, cancel_event=None) -> Path:
    """从谷歌官方清单流式下载 agy.exe，校验 SHA-512 后落盘到用户目录。

    不修改系统 PATH，不触发 UAC 提权，不调用 PowerShell iex。
    """
    manifest_url = _manifest_url_for_arch()
    r = requests.get(manifest_url, timeout=20)
    r.raise_for_status()
    manifest = r.json()
    if not isinstance(manifest, dict):
        raise ValueError("官方安装清单格式异常")

    safe_url = _validate_download_url(manifest.get("url", ""))
    expected_sha = str(manifest.get("sha512", "")).strip().lower()
    if not _SHA512_RE.match(expected_sha):
        raise ValueError("官方安装清单缺少有效的 SHA-512 校验值")

    part_path = _staging_part_path()
    part_path.parent.mkdir(parents=True, exist_ok=True)
    if part_path.exists():
        try:
            part_path.unlink()
        except OSError:
            pass
    target_path = default_target_path()
    hasher = hashlib.sha512()
    downloaded = 0
    total = 0
    max_attempts = 3

    try:
        for attempt in range(1, max_attempts + 1):
            req_headers = {"Range": f"bytes={downloaded}-"} if downloaded > 0 else {}
            try:
                with requests.get(safe_url, headers=req_headers, stream=True, timeout=(20, 60)) as resp:
                    if resp.status_code == 416 and total > 0 and downloaded >= total:
                        break
                    resp.raise_for_status()
                    if downloaded > 0 and resp.status_code == 206:
                        mode = "ab"
                        if total == 0:
                            try:
                                total = downloaded + int(resp.headers.get("Content-Length") or 0)
                            except (TypeError, ValueError):
                                total = 0
                    else:
                        mode = "wb"
                        downloaded = 0
                        hasher = hashlib.sha512()
                        try:
                            total = int(resp.headers.get("Content-Length") or 0)
                        except (TypeError, ValueError):
                            total = 0

                    with open(part_path, mode) as f:
                        for chunk in resp.iter_content(chunk_size=_CHUNK_SIZE):
                            if cancel_event is not None and cancel_event.is_set():
                                raise InterruptedError("下载已取消")
                            if not chunk:
                                continue
                            f.write(chunk)
                            hasher.update(chunk)
                            downloaded += len(chunk)
                            if progress_cb is not None:
                                progress_cb(downloaded, total)
                break
            except InterruptedError:
                raise
            except (requests.RequestException, OSError):
                if attempt >= max_attempts:
                    raise
                time.sleep(2 * attempt)

        actual_sha = hasher.hexdigest().lower()
        if actual_sha != expected_sha:
            raise ValueError("SHA-512 校验失败：文件可能已损坏或被篡改")

        target_path.parent.mkdir(parents=True, exist_ok=True)
        _replace_with_retry(part_path, target_path)
    finally:
        if part_path.exists():
            try:
                part_path.unlink()
            except OSError:
                pass

    # 官方原生安装收尾（跳过 PATH 与别名修改，保持用户环境零污染）
    try:
        _run_cli([str(target_path), "install", "--skip-path", "--skip-aliases"], timeout=15)
    except Exception:
        pass

    return target_path


def probe_environment() -> dict:
    """探测本机 agy CLI 安装与登录状态。

    返回 {"state": "no_cli" | "no_auth" | "ready", "bin": str|None, "version": str, "detail": str}
    """
    bin_path = find_agy_bin()
    if bin_path is None:
        return {"state": "no_cli", "bin": None, "version": "", "detail": ""}

    ver = ""
    try:
        vp = _run_cli([str(bin_path), "--version"], timeout=10)
        raw_ver = (vp.stdout or vp.stderr or "").strip()
        if vp.returncode == 0 and raw_ver:
            ver = raw_ver.splitlines()[0].strip()[:60]
    except Exception:
        ver = ""

    try:
        sp = _run_cli([str(bin_path), "login", "--status"], timeout=15)
        detail = (sp.stderr or sp.stdout or "").strip()[:200]
        state = "ready" if sp.returncode == 0 else "no_auth"
        return {"state": state, "bin": str(bin_path), "version": ver, "detail": detail}
    except subprocess.TimeoutExpired:
        return {"state": "no_auth", "bin": str(bin_path), "version": ver, "detail": "timeout"}
    except Exception as e:
        return {"state": "no_auth", "bin": str(bin_path), "version": ver, "detail": str(e)[:200]}


def start_browser_login(timeout: int = 180) -> tuple[bool, str]:
    """调用官方 `agy login`（弹出可见终端窗口）完成 Google OAuth 登录。"""
    bin_path = find_agy_bin()
    if bin_path is None:
        return False, "未检测到官方 Antigravity CLI，请先下载安装。"
    try:
        flags = getattr(subprocess, "CREATE_NEW_CONSOLE", 0) if os.name == "nt" else 0
        subprocess.run(
            [str(bin_path), "login"],
            timeout=timeout,
            shell=False,
            creationflags=flags,
        )
        env = probe_environment()
        if env["state"] == "ready":
            return True, "Google 账号登录成功，Antigravity 已就绪。"
        return False, "未检测到有效登录状态，请确认已在弹出的窗口/浏览器中完成授权。"
    except subprocess.TimeoutExpired:
        return False, "登录等待超时，请重试。"
    except Exception as e:
        return False, f"启动登录失败（{type(e).__name__}）：{e}"


def _pct_status(pct: int | None) -> str:
    """已用百分比 → ok / warn / hot / unknown（阈值与 quote0-burnout / glm 一致）。"""
    if pct is None:
        return "unknown"
    if pct >= 90:
        return "hot"
    if pct >= 70:
        return "warn"
    return "ok"


def _time_until(val) -> str:
    """ISO 字符串、unix 秒/毫秒时间戳或剩余秒数 → 紧凑倒计时（2h13m / 3d4h / 45m / now）。"""
    if val is None or val == "":
        return "?"
    try:
        if isinstance(val, (int, float)):
            num = float(val)
            if num > 1e12:  # 毫秒时间戳
                dt = datetime.fromtimestamp(num / 1000.0, tz=timezone.utc)
            else:
                dt = datetime.fromtimestamp(num, tz=timezone.utc)
        else:
            dt = datetime.fromisoformat(str(val).replace("Z", "+00:00"))
    except Exception:
        return "?"
    secs = int((dt - datetime.now(timezone.utc)).total_seconds())
    return _format_secs(secs)


def _format_secs(secs: int | float | None) -> str:
    if secs is None:
        return "?"
    try:
        total = int(secs)
    except (TypeError, ValueError):
        return "?"
    if total <= 0:
        return "now"
    h, rem = divmod(total, 3600)
    m = rem // 60
    if h >= 24:
        d, h = divmod(h, 24)
        return f"{d}d{h}h" if h > 0 else f"{d}d"
    if h > 0:
        return f"{h}h{m:02d}m" if m > 0 else f"{h}h"
    return f"{m}m"


_AUTH_HINT_WORDS = ("login", "auth", "not signed in", "sign in", "unauthenticated", "credential")


def get_usage() -> dict:
    """调用 `agy usage --json` 获取官方实时配额。"""
    bin_path = find_agy_bin()
    if bin_path is None:
        return {"ok": False, "status": "no cli"}

    try:
        proc = _run_cli([str(bin_path), "usage", "--json"], timeout=25)
    except subprocess.TimeoutExpired:
        return {"ok": False, "status": "timeout"}
    except FileNotFoundError:
        return {"ok": False, "status": "no cli"}
    except Exception as e:
        return {"ok": False, "status": f"error: {type(e).__name__}", "detail": str(e)[:200]}

    out = (proc.stdout or "").strip()
    err = (proc.stderr or "").strip()
    combined_low = (err + "\n" + out).lower()

    if proc.returncode != 0:
        if any(w in combined_low for w in _AUTH_HINT_WORDS):
            return {"ok": False, "status": "no auth", "detail": (err or out)[:200]}
        env = probe_environment()
        if env["state"] == "no_auth":
            return {"ok": False, "status": "no auth", "detail": env.get("detail", "")}
        return {"ok": False, "status": f"exit {proc.returncode}", "detail": (err or out)[:200]}

    if not out:
        return {"ok": False, "status": "empty output", "detail": err[:200]}

    try:
        parsed = json.loads(out)
    except ValueError:
        if any(w in combined_low for w in _AUTH_HINT_WORDS):
            return {"ok": False, "status": "no auth", "detail": out[:200]}
        return {"ok": False, "status": "bad json", "detail": out[:200]}

    if isinstance(parsed, dict) and parsed.get("status") not in (None, "SUCCESS"):
        api_err = str(parsed.get("error") or parsed.get("status") or "api error")
        if any(w in api_err.lower() for w in _AUTH_HINT_WORDS):
            return {"ok": False, "status": "no auth", "detail": api_err[:200]}
        return {"ok": False, "status": api_err[:40], "detail": api_err[:200]}

    return {"ok": True, "data": parsed, "raw": parsed}


def _bucket_used_pct(bucket: dict) -> int | None:
    """官方 bucket 返回 remaining_fraction (0..1)，换算为 quote0-monitor 约定的已用百分比 (0..100)。"""
    frac = bucket.get("remaining_fraction")
    if frac is not None:
        try:
            rem_pct = float(frac) * 100.0
            return max(0, min(100, int(round(100.0 - rem_pct))))
        except (TypeError, ValueError):
            pass
    rem_p = bucket.get("remaining_percent")
    if rem_p is not None:
        try:
            return max(0, min(100, int(round(100.0 - float(rem_p)))))
        except (TypeError, ValueError):
            pass
    return None


def _bucket_reset(bucket: dict) -> str:
    if bucket.get("reset_time"):
        return _time_until(bucket["reset_time"])
    if bucket.get("reset_in_seconds") is not None:
        return _format_secs(bucket["reset_in_seconds"])
    return "?"


def _bucket_window_kind(bucket: dict) -> str:
    win = str(bucket.get("window") or "").lower()
    bid = str(bucket.get("id") or "").lower()
    name = str(bucket.get("name") or "").lower()
    if win == "5h" or "5h" in bid or "five hour" in name:
        return "5h"
    if win in ("weekly", "week", "7d") or "week" in bid or "weekly" in name:
        return "weekly"
    return win or bid or "?"


def _extract_credits(data: dict) -> int | float | str | None:
    for key in ("credits", "ai_credits", "model_credits"):
        val = data.get(key)
        if val is None:
            continue
        if isinstance(val, (int, float)):
            return int(val) if float(val).is_integer() else round(float(val), 1)
        if isinstance(val, dict):
            for sub in ("remaining", "balance", "available"):
                sv = val.get(sub)
                if isinstance(sv, (int, float)):
                    return int(sv) if float(sv).is_integer() else round(float(sv), 1)
    return None


def build_snapshot(raw: dict) -> dict:
    """将 `agy usage --json` 响应归一化为 quote0-monitor 标准快照结构。

    兼容两种常见个人账号结构：
    - Pro / Ultra：Gemini 组含 5h + weekly 两个 bucket，可附带第三方模型组（CLD）
    - Free / Plus：可能仅有 weekly 单窗口（自动省略 5h 行）
    """
    if not raw.get("ok"):
        return {
            "ok": False,
            "status": "error",
            "raw_status": raw.get("status", "error"),
        }

    payload = raw.get("data") or {}
    cmd_data = ((payload.get("command") or {}).get("data")) if isinstance(payload, dict) else None
    data = cmd_data if isinstance(cmd_data, dict) else (payload if isinstance(payload, dict) else {})
    groups = [g for g in (data.get("groups") or []) if isinstance(g, dict)]

    primary_group = None
    other_groups = []
    for g in groups:
        gname = str(g.get("name") or "").lower()
        gids = " ".join(str(b.get("id") or "").lower() for b in (g.get("buckets") or []) if isinstance(b, dict))
        if primary_group is None and ("gemini" in gname or "gemini" in gids):
            primary_group = g
        else:
            other_groups.append(g)
    if primary_group is None and groups:
        primary_group = groups[0]
        other_groups = groups[1:]

    short_used = None
    short_reset = "?"
    long_used = None
    long_reset = "?"
    rows: list[dict] = []

    if primary_group is not None:
        buckets = [b for b in (primary_group.get("buckets") or []) if isinstance(b, dict)]
        for b in buckets:
            kind = _bucket_window_kind(b)
            used = _bucket_used_pct(b)
            if used is None:
                continue
            rst = _bucket_reset(b)
            if kind == "5h" and short_used is None:
                short_used, short_reset = used, rst
            elif kind == "weekly" and long_used is None:
                long_used, long_reset = used, rst

        if short_used is not None:
            rows.append({"label": "5h", "used_percent": short_used, "reset": short_reset})
        if long_used is not None:
            rows.append({"label": "Wk", "used_percent": long_used, "reset": long_reset})

        # 若主模型组不包含 5h/weekly（未知新窗口名），兜底按原顺序取前两项
        if not rows:
            for b in buckets[:2]:
                used = _bucket_used_pct(b)
                if used is None:
                    continue
                lbl = str(b.get("window") or b.get("id") or "?")[:4]
                rows.append({"label": lbl, "used_percent": used, "reset": _bucket_reset(b)})

    # 第三方模型组（如 Claude and GPT models）：取最紧迫窗口（已用百分比最高）作为第 3 行
    for g in other_groups:
        if len(rows) >= 3:
            break
        buckets = [b for b in (g.get("buckets") or []) if isinstance(b, dict)]
        scored = []
        for b in buckets:
            used = _bucket_used_pct(b)
            if used is not None:
                scored.append((used, _bucket_reset(b)))
        if not scored:
            continue
        scored.sort(key=lambda item: item[0], reverse=True)
        worst_used, worst_rst = scored[0]
        gname = str(g.get("name") or "").lower()
        lbl = "CLD" if ("claude" in gname or "gpt" in gname or "3p" in gname) else str(g.get("name") or "ALT")[:4].upper()
        rows.append({"label": lbl, "used_percent": worst_used, "reset": worst_rst})

    plan = str(data.get("plan_tier") or data.get("plan") or payload.get("plan_tier") or "").strip().lower()
    credits = _extract_credits(data)
    if credits is None and data is not payload and isinstance(payload, dict):
        credits = _extract_credits(payload)

    used_vals = [r["used_percent"] for r in rows if r.get("used_percent") is not None]
    worst = max(used_vals) if used_vals else None

    return {
        "ok": True,
        "plan": plan,
        "short_label": "5h",
        "short_used_percent": short_used,
        "short_reset": short_reset,
        "long_label": "Wk",
        "long_used_percent": long_used,
        "long_reset": long_reset,
        "rows": rows[:3],
        "credits": credits,
        "status": _pct_status(worst),
        "raw_status": "",
    }
