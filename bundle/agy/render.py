"""渲染 296×152 纯黑白 PNG（Quote/0 电子墨水屏 — Google Antigravity 独立卡）。

单 provider（Antigravity / agy）独占整屏，视觉语言与 ChatGPT / GLM 卡完全一致：
像素字体原生点阵、16×16 agy 图标、点阵进度条（实心填充 = 余量）、虚线分隔线。
严格 1-bit 黑白、不做灰阶抖动，推送时 ditherType=NONE，避免小字号残影。
"""

from __future__ import annotations

import io
from datetime import datetime
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

W, H = 296, 152
PAD = 10
BLACK, WHITE = 0, 255

_ASSETS = Path(__file__).resolve().parent.parent / "burnout" / "assets"
PIXEL_FONT = _ASSETS / "fonts" / "Minecraftia-Regular.ttf"    # 8px — 时间戳/页脚
OP_FONT    = _ASSETS / "fonts" / "PixelOperator.ttf"          # 16px — 副标题/行标签
VCR_FONT   = _ASSETS / "fonts" / "VCR_OSD_MONO_1.001.ttf"     # 21px — 主标题/大号百分比
LOGO_PATH  = _ASSETS / "logos" / "agy.png"                    # 16×16 像素图标

DIVIDER_TOP = 34
DIVIDER_BOTTOM = 132
LOGO_SIZE = 16

_pixel_cache = None
_op_cache = None
_vcr_cache = None
_logo_cache = None


def _pixel() -> ImageFont.FreeTypeFont:
    global _pixel_cache
    if _pixel_cache is None:
        _pixel_cache = ImageFont.truetype(str(PIXEL_FONT), 8)
    return _pixel_cache


def _op() -> ImageFont.FreeTypeFont:
    global _op_cache
    if _op_cache is None:
        _op_cache = ImageFont.truetype(str(OP_FONT), 16)
    return _op_cache


def _vcr() -> ImageFont.FreeTypeFont:
    global _vcr_cache
    if _vcr_cache is None:
        _vcr_cache = ImageFont.truetype(str(VCR_FONT), 21)
    return _vcr_cache


def _logo() -> Image.Image | None:
    global _logo_cache
    if _logo_cache is None and LOGO_PATH.exists():
        img = Image.open(LOGO_PATH).convert("L")
        if img.size != (LOGO_SIZE, LOGO_SIZE):
            img = img.resize((LOGO_SIZE, LOGO_SIZE), Image.NEAREST)
        _logo_cache = img.convert("1", dither=Image.Dither.NONE)
    return _logo_cache


def _tsize(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.FreeTypeFont):
    bbox = draw.textbbox((0, 0), text, font=font)
    return bbox[2] - bbox[0], bbox[3] - bbox[1]


def _clip_text(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.FreeTypeFont, max_w: int) -> str:
    if max_w <= 0:
        return ""
    while text and _tsize(draw, text, font)[0] > max_w:
        text = text[:-1]
    return text


def _divider(draw: ImageDraw.ImageDraw, y: int, dash_len: int = 6, gap_len: int = 4):
    """zellux 风格虚线：6px 实线 / 4px 间隔。"""
    x = 0
    while x < W:
        draw.line([(x, y), (min(x + dash_len - 1, W), y)], fill=BLACK, width=1)
        x += dash_len + gap_len


def _bar_dots(draw: ImageDraw.ImageDraw, x: int, y: int, w: int, h: int, remaining_pct: float):
    """点阵进度条：外框 + 填充（=余量）+ 空区的点阵网格（4px 间距）。"""
    remaining_pct = max(0, min(100, remaining_pct if remaining_pct is not None else 0))
    draw.rectangle([x, y, x + w - 1, y + h - 1], outline=BLACK)
    filled = int((w - 2) * remaining_pct / 100)
    if filled > 0:
        draw.rectangle([x + 1, y + 1, x + filled, y + h - 2], fill=BLACK)
    dot_spacing = 4
    filled_x1 = x + 1 + filled
    margin = dot_spacing // 2
    for dy in range(y + 1 + margin, y + h - 1 - margin + 1, dot_spacing):
        for dx in range(x + 1 + margin, x + w - 1 - margin + 1, dot_spacing):
            if dx >= filled_x1:
                draw.point((dx, dy), fill=BLACK)


def _paste_logo(img: Image.Image, x: int, y: int):
    logo = _logo()
    if logo is None:
        return
    lw, lh = logo.size
    for dy in range(lh):
        for dx in range(lw):
            if logo.getpixel((dx, dy)) == 0:
                img.putpixel((x + dx, y + dy), BLACK)


def _usage_rows(sn: dict) -> list[tuple[str, int, str]]:
    """提取最多 3 行 (标签, 已用百分比, 重置倒计时)，缺数据行自动省略。"""
    raw_rows = sn.get("rows")
    rows: list[tuple[str, int, str]] = []
    if isinstance(raw_rows, list) and raw_rows:
        for item in raw_rows:
            if isinstance(item, dict):
                lbl = str(item.get("label") or "?").strip()
                used = item.get("used_percent")
                rst = str(item.get("reset") or "?")
            elif isinstance(item, (list, tuple)) and len(item) >= 2:
                lbl = str(item[0] or "?").strip()
                used = item[1]
                rst = str(item[2] if len(item) >= 3 and item[2] is not None else "?")
            else:
                continue
            if used is not None:
                try:
                    rows.append((lbl, int(round(float(used))), rst))
                except (TypeError, ValueError):
                    pass
    else:
        if sn.get("short_used_percent") is not None:
            rows.append((
                str(sn.get("short_label") or "5h"),
                int(round(float(sn["short_used_percent"]))),
                str(sn.get("short_reset") or "?"),
            ))
        if sn.get("long_used_percent") is not None:
            rows.append((
                str(sn.get("long_label") or "Wk"),
                int(round(float(sn["long_used_percent"]))),
                str(sn.get("long_reset") or "?"),
            ))
    return rows[:3]


def _subtitle(plan: str) -> str:
    p = (plan or "").strip()
    if not p:
        return "ANTIGRAVITY"
    low = p.lower()
    if low in ("free", "plus", "pro", "ultra"):
        return f"GOOGLE AI {p.upper()}"
    return p.upper()


def _footer_left(sn: dict, rows: list[tuple[str, int, str]]) -> str:
    bits: list[str] = []
    for lbl, _used, rst in rows:
        if rst not in (None, "", "?"):
            bits.append(f"{lbl} {rst}")
    credits = sn.get("credits")
    if credits is not None:
        bits.append(f"CR {credits}")
    return "  ".join(bits)


def _status_label(sn: dict, is_cached: bool) -> str:
    if is_cached:
        kind = sn.get("err_kind")
        if kind == "nocli":
            return "NO CLI"
        if kind == "auth":
            return "AUTH ERR"
        return "NET ERR"
    if not sn.get("ok"):
        raw_status = str(sn.get("raw_status") or "").lower()
        if "no cli" in raw_status:
            return "NO CLI"
        if "auth" in raw_status:
            return "AUTH ERR"
        return "ERROR"
    return str(sn.get("status") or "unknown").upper()


def render_image(snapshot: dict) -> bytes:
    """快照 → 296×152 1-bit PNG 字节。"""
    img = Image.new("L", (W, H), WHITE)
    draw = ImageDraw.Draw(img)
    sn = snapshot.get("agy", snapshot)
    is_cached = bool(snapshot.get("_cached") or sn.get("_cached"))
    ts = str(snapshot.get("updated_at") or datetime.now().strftime("%H:%M"))
    if is_cached and not ts.endswith("*"):
        ts += "*"

    op, small, vcr = _op(), _pixel(), _vcr()

    # ── 页眉：16×16 图标 + AGY 字标 + 套餐副标题 + 右上角刷新时间 ───────
    tsw, _ = _tsize(draw, ts, small)
    draw.text((W - PAD - tsw, 8), ts, font=small, fill=BLACK)

    _paste_logo(img, PAD, 10)
    title_x = PAD + LOGO_SIZE + 4
    draw.text((title_x, 6), "AGY", font=vcr, fill=BLACK)
    aw, _ = _tsize(draw, "AGY", vcr)
    sub_x = title_x + aw + 6
    max_sub_w = (W - PAD - tsw - 8) - sub_x
    sub = _clip_text(draw, _subtitle(sn.get("plan", "")), op, max_sub_w)
    if sub:
        draw.text((sub_x, 11), sub, font=op, fill=BLACK)

    _divider(draw, DIVIDER_TOP)

    # ── 数据行 / 错误态 ─────────────────────────────────────────────────
    rows: list[tuple[str, int, str]] = []
    if sn.get("ok"):
        rows = _usage_rows(sn)
        if not rows:
            draw.text((PAD, 48), "no quota data", font=op, fill=BLACK)
        else:
            label_w = min(56, max(36, max(_tsize(draw, lbl, op)[0] + 6 for lbl, _, _ in rows)))
            notes = [f"{max(0, min(100, 100 - used)):.0f}%" for _, used, _ in rows]
            note_w = max((_tsize(draw, n, vcr)[0] for n in notes), default=0)
            note_x = W - PAD - note_w
            bar_x = PAD + label_w
            bar_w = note_x - 6 - bar_x

            if len(rows) >= 3:
                y, pitch, bar_h = 43, 29, 14
            else:
                y, pitch, bar_h = 48, 40, 16

            for lbl, used, _rst in rows:
                bar_y = y + 4
                _, lh = _tsize(draw, lbl, op)
                draw.text((PAD, bar_y + (bar_h - lh) // 2), lbl, font=op, fill=BLACK)
                remaining = max(0, min(100, 100 - used))
                note = f"{remaining:.0f}%"
                nw, nh = _tsize(draw, note, vcr)
                draw.text((W - PAD - nw, y + (bar_h + 8 - nh) // 2), note, font=vcr, fill=BLACK)
                if bar_w > 6:
                    _bar_dots(draw, bar_x, bar_y, bar_w, bar_h, remaining)
                y += pitch
    else:
        err = str(sn.get("raw_status") or "error")
        low = err.lower()
        if "no cli" in low:
            draw.text((PAD, 48), "CLI not installed", font=op, fill=BLACK)
            draw.text((PAD, 74), "Config -> Install AGY CLI", font=small, fill=BLACK)
        elif "no auth" in low or "auth" in low:
            draw.text((PAD, 48), "not signed in", font=op, fill=BLACK)
            draw.text((PAD, 74), "Config -> Google Login", font=small, fill=BLACK)
        else:
            draw.text((PAD, 48), err[:24], font=op, fill=BLACK)
            draw.text((PAD, 74), "check agy login / network", font=small, fill=BLACK)

    # ── 页脚：重置倒计时/积分（左） + 状态徽标（右） ────────────────────
    _divider(draw, DIVIDER_BOTTOM)
    left = _footer_left(sn, rows) if sn.get("ok") else ""
    status = _status_label(sn, is_cached)
    sw, _ = _tsize(draw, status, small)
    max_left_w = W - 2 * PAD - sw - 8
    left = _clip_text(draw, left, small, max_left_w)
    draw.text((PAD, 139), left, font=small, fill=BLACK)
    draw.text((W - PAD - sw, 139), status, font=small, fill=BLACK)

    img = img.convert("1", dither=Image.Dither.NONE)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


if __name__ == "__main__":
    snap = {
        "agy": {
            "ok": True,
            "plan": "pro",
            "short_label": "5h", "short_used_percent": 22, "short_reset": "3h12m",
            "long_label": "Wk", "long_used_percent": 41, "long_reset": "4d06h",
            "rows": [
                {"label": "5h", "used_percent": 22, "reset": "3h12m"},
                {"label": "Wk", "used_percent": 41, "reset": "4d06h"},
            ],
            "credits": 150,
            "status": "ok",
        },
        "updated_at": datetime.now().strftime("%H:%M"),
    }
    png = render_image(snap)
    out = Path(__file__).resolve().parent.parent.parent / "tmp" / "preview_agy_test.png"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(png)
    print(f"Saved {out} ({len(png)} bytes)")
