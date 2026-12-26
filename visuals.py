import io
import os
import re
import math
import logging

from PIL import Image, ImageDraw, ImageFont

logger = logging.getLogger("ObserveStatsVisuals")

# Brand palette — Observe Statistics (Deep Dark Navy + Cyan + Warm Amber)
BG_TOP = (9, 14, 26)        # #090E1A
BG_BOTTOM = (13, 21, 40)    # #0D1528
CARD_BG = (12, 18, 34)      # #0C1222
PANEL_BG = (16, 25, 45)     # #10192D
BORDER = (30, 41, 59)       # #1E293B
GRID_LINE = (20, 30, 52)    # #141E34

CYAN = (56, 189, 248)       # #38BDF8 (primary data / highlights)
CYAN_DARK = (14, 165, 233)  # #0EA5E9
CYAN_SOFT = (12, 42, 69)    # #0C2A45
AMBER = (245, 158, 11)      # #F59E0B (secondary contrast / key stat)
AMBER_LIGHT = (251, 191, 36)# #FBBF24
AMBER_SOFT = (58, 41, 13)   # #3A290D

TEXT_PRIMARY = (248, 250, 252)   # #F8FAFC
TEXT_BODY = (203, 213, 225)      # #CBD5E1
TEXT_MUTED = (148, 163, 184)     # #94A3B8
TRACK_BG = (20, 30, 48)          # #141E30

MULTI_SERIES_COLORS = [
    CYAN,            # #38BDF8
    AMBER,           # #F59E0B
    (34, 211, 238),  # #22D3EE
    (96, 165, 250),  # #60A5FA
    (251, 191, 36),  # #FBBF24
    (148, 163, 184), # #94A3B8
]

VALID_VISUAL_TYPES = {
    "horizontal_bar",
    "donut",
    "line_area",
    "timeline",
    "vs_card",
    "spotlight",
    "ranking",
}

_FONT_CACHE = {}


def load_font(size, bold=False):
    key = (int(size), bool(bold))
    if key in _FONT_CACHE:
        return _FONT_CACHE[key]
    paths = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    ]
    font = None
    for p in paths:
        if os.path.exists(p):
            font = ImageFont.truetype(p, int(size))
            break
    if font is None:
        try:
            font = ImageFont.load_default(size=int(size))
        except Exception:
            font = ImageFont.load_default()
    _FONT_CACHE[key] = font
    return font


def ascii_safe(text, fallback=""):
    """Keep text crisp and tofu-free for Latin system fonts in Pillow cards."""
    s = str(text or "")
    replacements = {
        "—": "-", "–": "-", "’": "'", "‘": "'", "“": '"', "”": '"',
        "₹": "Rs.", "×": "x", "−": "-", "…": "...", "•": "-",
        "₀": "0", "₁": "1", "₂": "2", "₃": "3", "₄": "4",
        "⁰": "0", "¹": "1", "²": "2", "³": "3", "ⁿ": "n",
    }
    for src, dst in replacements.items():
        s = s.replace(src, dst)
    cleaned = "".join(
        ch for ch in s
        if 32 <= ord(ch) <= 126 or ch in ("°", "%", "÷", "±", "€", "£")
    )
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned or fallback


def safe_float(val, default=0.0):
    if isinstance(val, (int, float)) and not math.isnan(val) and not math.isinf(val):
        return float(val)
    cleaned = re.sub(r"[^0-9.\-]", "", str(val or "").replace(",", ""))
    try:
        num = float(cleaned)
        return num if not (math.isnan(num) or math.isinf(num)) else default
    except Exception:
        return default


def _text_width(draw, text, font):
    bbox = draw.textbbox((0, 0), text, font=font)
    return bbox[2] - bbox[0]


def _text_height(draw, text, font):
    bbox = draw.textbbox((0, 0), text, font=font)
    return bbox[3] - bbox[1]


def wrap_text_px(draw, text, font, max_width, max_lines=2):
    """Wrap text strictly by rendered pixel width with ellipsis on overflow."""
    clean = ascii_safe(text)
    if not clean:
        return []
    words = clean.split(" ")
    lines = []
    cur = ""
    i = 0
    while i < len(words):
        w = words[i]
        test = f"{cur} {w}".strip()
        if _text_width(draw, test, font) <= max_width:
            cur = test
            i += 1
        else:
            if cur:
                lines.append(cur)
                cur = ""
                if len(lines) == max_lines:
                    break
            else:
                # Single very long word: truncate cleanly
                trimmed = w
                while trimmed and _text_width(draw, trimmed + "...", font) > max_width:
                    trimmed = trimmed[:-1]
                lines.append((trimmed or w[:1]) + "...")
                i += 1
                if len(lines) == max_lines:
                    break
    if cur and len(lines) < max_lines:
        lines.append(cur)
    if i < len(words) and lines:
        last = lines[-1]
        while last and _text_width(draw, last + "...", font) > max_width:
            if " " in last:
                last = last.rsplit(" ", 1)[0]
            else:
                last = last[:-1]
        lines[-1] = last.rstrip(" ,;:-") + "..."
    return lines


def fit_single_line(draw, text, font, max_width):
    clean = ascii_safe(text)
    if _text_width(draw, clean, font) <= max_width:
        return clean
    s = clean
    while s and _text_width(draw, s + "...", font) > max_width:
        s = s[:-1]
    return (s.rstrip(" ,;:-") + "...") if s else ""


def fit_font_size(draw, text, max_width, start_size, min_size=22, bold=True):
    clean = ascii_safe(text)
    size = start_size
    while size > min_size:
        f = load_font(size, bold=bold)
        if _text_width(draw, clean, f) <= max_width:
            return f
        size -= 2
    return load_font(min_size, bold=bold)


def _create_gradient_canvas(W, H):
    """Smooth vertical dark-navy gradient canvas."""
    base = Image.new("RGB", (W, H), BG_TOP)
    grad = ImageDraw.Draw(base)
    for y in range(H):
        t = y / max(H - 1, 1)
        r = int(BG_TOP[0] + (BG_BOTTOM[0] - BG_TOP[0]) * t)
        g = int(BG_TOP[1] + (BG_BOTTOM[1] - BG_TOP[1]) * t)
        b = int(BG_TOP[2] + (BG_BOTTOM[2] - BG_TOP[2]) * t)
        grad.line([(0, y), (W, y)], fill=(r, g, b))
    return base


def _create_base_card(W=1200, H=760, badge_text="OBSERVE STATISTICS", accent=CYAN):
    img = _create_gradient_canvas(W, H)
    draw = ImageDraw.Draw(img)

    # Subtle ambient grid behind the inner card
    for x in range(0, W, 64):
        draw.line([(x, 0), (x, H)], fill=GRID_LINE, width=1)
    for y in range(0, H, 64):
        draw.line([(0, y), (W, y)], fill=GRID_LINE, width=1)

    # Main clean card container
    pad_x, pad_y = 36, 32
    draw.rounded_rectangle(
        [pad_x, pad_y, W - pad_x, H - pad_y],
        radius=28,
        fill=CARD_BG,
        outline=BORDER,
        width=2,
    )
    # Top accent bar
    draw.rounded_rectangle([80, pad_y, 310, pad_y + 7], radius=4, fill=accent)

    # Eyebrow pill badge
    f_badge = load_font(19, bold=True)
    badge = ascii_safe(badge_text, "OBSERVE STATISTICS").upper()
    bw = _text_width(draw, badge, f_badge) + 38
    pill_bg = CYAN_SOFT if accent == CYAN else AMBER_SOFT
    draw.rounded_rectangle([80, 62, 80 + bw, 102], radius=14, fill=pill_bg, outline=accent, width=2)
    draw.text((99, 82), badge, fill=accent, font=f_badge, anchor="lm")
    return img, draw


def _draw_header(draw, W, title, subtitle="", start_y=124, max_w=None):
    """Draw wrapped bold title + optional subtitle; return y where content area may safely start."""
    content_w = max_w or (W - 160)
    f_title = load_font(40, bold=True)
    lines = wrap_text_px(draw, title, f_title, content_w, max_lines=2)
    if len(lines) == 2 and _text_width(draw, lines[0], f_title) > content_w * 0.96:
        f_title = load_font(36, bold=True)
        lines = wrap_text_px(draw, title, f_title, content_w, max_lines=2)

    y = start_y
    for line in lines:
        draw.text((80, y), line, fill=TEXT_PRIMARY, font=f_title)
        y += int(f_title.size * 1.24)

    if subtitle:
        f_sub = load_font(22, bold=False)
        sub_lines = wrap_text_px(draw, subtitle, f_sub, content_w, max_lines=1)
        if sub_lines:
            draw.text((80, y + 6), sub_lines[0], fill=TEXT_MUTED, font=f_sub)
            y += 38
    return y + 26


def _draw_footer(draw, W, H, source_text, accent=CYAN):
    footer_line_y = H - 100
    draw.line([(80, footer_line_y), (W - 80, footer_line_y)], fill=BORDER, width=2)
    f_brand = load_font(22, bold=True)
    f_src = load_font(19, bold=False)

    brand = "@ObserveStatistics"
    brand_w = _text_width(draw, brand, f_brand)
    max_src_w = (W - 160) - brand_w - 40
    src_text = fit_single_line(draw, f"Source: {ascii_safe(source_text, 'Verified Data')}", f_src, max_src_w)

    text_y = footer_line_y + 34
    draw.text((80, text_y), src_text, fill=TEXT_MUTED, font=f_src, anchor="lm")
    draw.text((W - 80, text_y), brand, fill=accent, font=f_brand, anchor="rm")


def _to_png_buf(img):
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    buf.seek(0)
    return buf


def _format_num_compact(val):
    v = float(val)
    if abs(v) >= 1_000_000_000:
        return f"{v / 1_000_000_000:.1f}B"
    if abs(v) >= 1_000_000:
        return f"{v / 1_000_000:.1f}M"
    if abs(v) >= 10_000:
        return f"{v / 1_000:.1f}K"
    if abs(v - round(v)) < 0.01:
        return f"{int(round(v))}"
    return f"{v:.1f}"


# ---------------------------------------------------------------------
# 1. Clean Horizontal Bar Chart (Comparison / Percentage Split)
# ---------------------------------------------------------------------
def render_horizontal_bar(title, items, source, subtitle="", badge="DATA BREAKDOWN  |  COMPARISON"):
    clean_items = [it for it in (items or []) if str(it.get("label", "")).strip()][:6]
    if not clean_items:
        raise ValueError("horizontal_bar requires at least 1 item")

    n = len(clean_items)
    W = 1200
    H = max(720, 340 + n * 86)
    img, draw = _create_base_card(W, H, badge, CYAN)
    y_start = _draw_header(draw, W, title, subtitle)
    footer_limit = H - 118

    avail_h = footer_limit - y_start
    row_step = min(98, max(72, avail_h // max(n, 1)))
    bar_h = 30 if row_step >= 86 else 24

    max_val = max((abs(safe_float(it.get("num", 0))) for it in clean_items), default=1.0)
    if max_val <= 0:
        max_val = 1.0

    f_lbl = load_font(24, bold=True)
    f_val = load_font(25, bold=True)
    bar_x = 80
    bar_max_w = W - 160

    y = y_start + max(0, (avail_h - n * row_step) // 3)
    for idx, it in enumerate(clean_items):
        num = abs(safe_float(it.get("num", 0)))
        val_str = ascii_safe(it.get("val_str") or _format_num_compact(num))
        val_w = _text_width(draw, val_str, f_val)
        lbl = fit_single_line(draw, it.get("label", ""), f_lbl, bar_max_w - val_w - 28)

        col = CYAN if idx == 0 else (AMBER if idx == 1 else (96, 165, 250) if idx == 2 else (100, 116, 139))
        draw.text((bar_x, y), lbl, fill=TEXT_PRIMARY if idx < 2 else TEXT_BODY, font=f_lbl)
        draw.text((W - 80, y), val_str, fill=col, font=f_val, anchor="ra")

        bar_y = y + 34
        draw.rounded_rectangle([bar_x, bar_y, bar_x + bar_max_w, bar_y + bar_h], radius=bar_h // 2, fill=TRACK_BG)
        bw = max(int((num / max_val) * bar_max_w), bar_h)
        draw.rounded_rectangle([bar_x, bar_y, bar_x + bw, bar_y + bar_h], radius=bar_h // 2, fill=col)
        y += row_step

    _draw_footer(draw, W, H, source, CYAN)
    return _to_png_buf(img)


# ---------------------------------------------------------------------
# 2. Donut Chart (Percentage Split / Share Composition)
# ---------------------------------------------------------------------
def render_donut_chart(title, items, source, subtitle="", center_label="", center_sub="", badge="SHARE SPLIT  |  DONUT CHART"):
    raw = [it for it in (items or []) if safe_float(it.get("num", 0)) > 0][:6]
    if len(raw) < 2:
        raise ValueError("donut requires at least 2 positive items")
    total = sum(safe_float(it.get("num", 0)) for it in raw)
    if total <= 0:
        raise ValueError("donut total must be > 0")

    W, H = 1200, 760
    img, draw = _create_base_card(W, H, badge, CYAN)
    y_start = _draw_header(draw, W, title, subtitle)
    footer_limit = H - 118

    chart_avail_h = footer_limit - y_start
    diameter = min(380, chart_avail_h - 20)
    cx = 290
    cy = y_start + chart_avail_h // 2

    # 2x supersampled anti-aliased donut ring
    scale = 2
    sd = diameter * scale
    ring_img = Image.new("RGBA", (sd, sd), (0, 0, 0, 0))
    rd = ImageDraw.Draw(ring_img)
    thickness = int(diameter * 0.24 * scale)
    pad = 8 * scale
    bbox = [pad, pad, sd - pad, sd - pad]

    angle = -90.0
    for idx, it in enumerate(raw):
        val = safe_float(it.get("num", 0))
        sweep = (val / total) * 360.0
        col = MULTI_SERIES_COLORS[idx % len(MULTI_SERIES_COLORS)]
        # Small clean gap between slices
        end_angle = angle + max(sweep - 1.8, 0.8)
        rd.pieslice(bbox, start=angle, end=end_angle, fill=col + (255,))
        angle += sweep

    # Cut inner hole to match CARD_BG
    hole_box = [pad + thickness, pad + thickness, sd - pad - thickness, sd - pad - thickness]
    rd.ellipse(hole_box, fill=(0, 0, 0, 0))

    ring_smooth = ring_img.resize((diameter, diameter), Image.Resampling.LANCZOS)
    img.paste(ring_smooth, (cx - diameter // 2, cy - diameter // 2), ring_smooth)

    # Center text inside donut hole
    top_pct = (safe_float(raw[0].get("num", 0)) / total) * 100.0
    c_main = ascii_safe(center_label or f"{top_pct:.0f}%")
    c_sub = ascii_safe(center_sub or raw[0].get("label", "Top Share"))
    inner_max_w = int(diameter * 0.48)
    f_cmain = fit_font_size(draw, c_main, inner_max_w, 50, min_size=26, bold=True)
    f_csub = load_font(18, bold=False)
    draw.text((cx, cy - 10), c_main, fill=TEXT_PRIMARY, font=f_cmain, anchor="mm")
    sub_fit = fit_single_line(draw, c_sub, f_csub, inner_max_w)
    if sub_fit:
        draw.text((cx, cy + 28), sub_fit, fill=TEXT_MUTED, font=f_csub, anchor="mm")

    # Right-side clean legend with dynamic wrapping and zero overlap
    leg_x = 560
    leg_max_w = W - leg_x - 80
    n = len(raw)
    row_step = min(74, max(54, chart_avail_h // max(n, 1)))
    ly = y_start + max(0, (chart_avail_h - n * row_step) // 2)

    f_leg_lbl = load_font(23, bold=True)
    f_leg_val = load_font(22, bold=True)
    f_leg_sub = load_font(18, bold=False)

    for idx, it in enumerate(raw):
        val = safe_float(it.get("num", 0))
        pct = (val / total) * 100.0
        col = MULTI_SERIES_COLORS[idx % len(MULTI_SERIES_COLORS)]
        val_str = ascii_safe(it.get("val_str") or f"{pct:.1f}%")
        if "%" not in val_str:
            pct_str = f"{pct:.1f}%"
        else:
            pct_str = ""

        draw.rounded_rectangle([leg_x, ly + 8, leg_x + 22, ly + 30], radius=6, fill=col)
        vw = _text_width(draw, val_str, f_leg_val)
        lbl = fit_single_line(draw, it.get("label", ""), f_leg_lbl, leg_max_w - vw - 54)
        draw.text((leg_x + 36, ly + 19), lbl, fill=TEXT_PRIMARY, font=f_leg_lbl, anchor="lm")
        draw.text((W - 80, ly + 19), val_str, fill=col, font=f_leg_val, anchor="rm")
        if pct_str and row_step >= 62:
            draw.text((W - 80, ly + 44), pct_str, fill=TEXT_MUTED, font=f_leg_sub, anchor="rm")
        ly += row_step

    _draw_footer(draw, W, H, source, CYAN)
    return _to_png_buf(img)


# ---------------------------------------------------------------------
# 3. Minimal Line / Area Chart (Trend Over Time / Historical Data)
# ---------------------------------------------------------------------
def render_line_area_chart(title, points, source, subtitle="", unit_suffix="", badge="TREND OVER TIME  |  HISTORICAL DATA"):
    clean_pts = []
    for pt in (points or []):
        lbl = ascii_safe(pt.get("label", ""))
        if not lbl:
            continue
        clean_pts.append({"label": lbl, "num": safe_float(pt.get("num", 0)), "val_str": ascii_safe(pt.get("val_str", ""))})
    if len(clean_pts) < 3:
        raise ValueError("line_area requires at least 3 data points")
    clean_pts = clean_pts[:12]

    W, H = 1200, 760
    img, draw = _create_base_card(W, H, badge, CYAN)
    y_start = _draw_header(draw, W, title, subtitle)

    plot_left = 152
    plot_right = W - 96
    plot_top = y_start + 38
    plot_bottom = H - 166
    plot_w = plot_right - plot_left
    plot_h = plot_bottom - plot_top

    vals = [p["num"] for p in clean_pts]
    vmin, vmax = min(vals), max(vals)
    if vmax == vmin:
        vmin = max(0.0, vmin - 1.0)
        vmax = vmax + 1.0
    else:
        span = vmax - vmin
        vmin = 0.0 if (vmin >= 0 and vmin < vmax * 0.45) else vmin - span * 0.12
        vmax = vmax + span * 0.16

    # Horizontal gridlines & Y-axis labels
    f_axis = load_font(18, bold=False)
    for step in range(5):
        frac = step / 4.0
        gy = int(plot_bottom - frac * plot_h)
        gv = vmin + frac * (vmax - vmin)
        draw.line([(plot_left, gy), (plot_right, gy)], fill=BORDER if step == 0 else GRID_LINE, width=2 if step == 0 else 1)
        y_lbl = f"{_format_num_compact(gv)}{ascii_safe(unit_suffix)}"
        draw.text((plot_left - 16, gy), y_lbl, fill=TEXT_MUTED, font=f_axis, anchor="rm")

    coords = []
    n = len(clean_pts)
    for i, p in enumerate(clean_pts):
        px = plot_left + (i / max(n - 1, 1)) * plot_w
        py = plot_bottom - ((p["num"] - vmin) / max(vmax - vmin, 1e-6)) * plot_h
        coords.append((px, py))

    # 2x supersampled translucent area + crisp line
    scale = 2
    overlay = Image.new("RGBA", (W * scale, H * scale), (0, 0, 0, 0))
    od = ImageDraw.Draw(overlay)
    sc_coords = [(x * scale, y * scale) for x, y in coords]
    poly = [(plot_left * scale, plot_bottom * scale)] + sc_coords + [(plot_right * scale, plot_bottom * scale)]
    od.polygon(poly, fill=CYAN + (48,))
    od.line(sc_coords, fill=CYAN + (255,), width=6 * scale, joint="curve")

    peak_idx = max(range(n), key=lambda i: vals[i])
    last_idx = n - 1
    for i, (sx, sy) in enumerate(sc_coords):
        is_key = i in (peak_idx, last_idx)
        r = (9 if is_key else 5) * scale
        dot_col = AMBER if is_key else CYAN
        od.ellipse([sx - r, sy - r, sx + r, sy + r], fill=dot_col + (255,), outline=CARD_BG + (255,), width=2 * scale)

    smooth = overlay.resize((W, H), Image.Resampling.LANCZOS)
    img_rgba = img.convert("RGBA")
    img_rgba.alpha_composite(smooth)
    img = img_rgba.convert("RGB")
    draw = ImageDraw.Draw(img)

    # X-axis labels (thin if crowded so zero overlap)
    max_labels = 6
    step_idx = 1 if n <= max_labels else math.ceil(n / max_labels)
    shown_indices = set(range(0, n, step_idx))
    shown_indices.add(n - 1)
    for i in sorted(shown_indices):
        px, _ = coords[i]
        lbl = fit_single_line(draw, clean_pts[i]["label"], f_axis, 110)
        draw.text((px, plot_bottom + 20), lbl, fill=TEXT_MUTED, font=f_axis, anchor="ma")

    # Clean callout badge for latest / peak point (avoid colliding if same point)
    f_call = load_font(19, bold=True)
    call_indices = [last_idx] if peak_idx == last_idx else [peak_idx, last_idx]
    placed_boxes = []
    for ci in call_indices:
        px, py = coords[ci]
        txt = clean_pts[ci]["val_str"] or f"{_format_num_compact(clean_pts[ci]['num'])}{ascii_safe(unit_suffix)}"
        tw = _text_width(draw, txt, f_call) + 22
        th = 32
        bx = int(min(max(px - tw / 2, plot_left), plot_right - tw))
        by = int(max(plot_top - 30, py - th - 14))
        # Shift if overlapping previous callout
        for ox1, oy1, ox2, oy2 in placed_boxes:
            if not (bx + tw < ox1 or bx > ox2 or by + th < oy1 or by > oy2):
                by = int(min(plot_bottom - th - 8, py + 16))
        placed_boxes.append((bx, by, bx + tw, by + th))
        draw.rounded_rectangle([bx, by, bx + tw, by + th], radius=10, fill=AMBER_SOFT, outline=AMBER, width=2)
        draw.text((bx + tw // 2, by + th // 2), txt, fill=AMBER_LIGHT, font=f_call, anchor="mm")

    _draw_footer(draw, W, H, source, CYAN)
    return _to_png_buf(img)


# ---------------------------------------------------------------------
# 4. Sleek Timeline Card (Historical Milestones / Evolution)
# ---------------------------------------------------------------------
def render_timeline_card(title, events, source, subtitle="", badge="TIMELINE  |  KEY MILESTONES"):
    clean_ev = [e for e in (events or []) if str(e.get("year", "")).strip() or str(e.get("label", "")).strip()][:5]
    if len(clean_ev) < 2:
        raise ValueError("timeline requires at least 2 events")

    n = len(clean_ev)
    W = 1200
    H = max(760, 320 + n * 100)
    img, draw = _create_base_card(W, H, badge, AMBER)
    y_start = _draw_header(draw, W, title, subtitle)
    footer_limit = H - 118

    avail_h = footer_limit - y_start
    row_step = min(114, max(84, avail_h // max(n, 1)))
    spine_x = 246

    top_dot_y = y_start + 30
    bot_dot_y = top_dot_y + (n - 1) * row_step
    draw.line([(spine_x, top_dot_y), (spine_x, bot_dot_y)], fill=BORDER, width=5)

    f_year = load_font(26, bold=True)
    f_ev = load_font(24, bold=True)
    f_desc = load_font(19, bold=False)
    desc_max_w = W - spine_x - 130

    for idx, ev in enumerate(clean_ev):
        cy = top_dot_y + idx * row_step
        col = AMBER if idx in (0, n - 1) else CYAN
        yr = fit_single_line(draw, ev.get("year", ""), f_year, 140)
        draw.text((spine_x - 30, cy), yr, fill=col, font=f_year, anchor="rm")

        draw.ellipse([spine_x - 12, cy - 12, spine_x + 12, cy + 12], fill=col, outline=CARD_BG, width=3)

        ev_title = fit_single_line(draw, ev.get("label", ""), f_ev, desc_max_w)
        draw.text((spine_x + 36, cy - 14), ev_title, fill=TEXT_PRIMARY, font=f_ev, anchor="lm")
        ev_detail = fit_single_line(draw, ev.get("detail", ""), f_desc, desc_max_w)
        if ev_detail:
            draw.text((spine_x + 36, cy + 18), ev_detail, fill=TEXT_MUTED, font=f_desc, anchor="lm")

    _draw_footer(draw, W, H, source, AMBER)
    return _to_png_buf(img)


# ---------------------------------------------------------------------
# 5. Side-by-Side "VS" Comparison Card (Two-Entity / India vs World)
# ---------------------------------------------------------------------
def render_vs_card(
    title,
    left_name,
    left_val,
    left_label,
    right_name,
    right_val,
    right_label,
    source,
    ratio_badge="VS",
    context_line="",
    subtitle="",
    badge="SIDE-BY-SIDE  |  VS COMPARISON",
):
    W, H = 1200, 760
    img, draw = _create_base_card(W, H, badge, CYAN)
    y_start = _draw_header(draw, W, title, subtitle)

    mid = W // 2
    box_top = y_start + 12
    box_bot = box_top + 290
    left_x1, left_x2 = 80, mid - 28
    right_x1, right_x2 = mid + 28, W - 80
    panel_w = left_x2 - left_x1

    # Left Panel (Warm Amber accent)
    draw.rounded_rectangle([left_x1, box_top, left_x2, box_bot], radius=24, fill=PANEL_BG, outline=AMBER, width=3)
    draw.rounded_rectangle([left_x1 + 36, box_top, left_x2 - 36, box_top + 7], radius=4, fill=AMBER)
    lcx = (left_x1 + left_x2) // 2
    f_side = load_font(23, bold=True)
    draw.text((lcx, box_top + 44), fit_single_line(draw, ascii_safe(left_name).upper(), f_side, panel_w - 60), fill=AMBER_LIGHT, font=f_side, anchor="mm")
    l_val_s = ascii_safe(left_val)
    f_lval = fit_font_size(draw, l_val_s, panel_w - 64, 66, min_size=34, bold=True)
    draw.text((lcx, box_top + 132), l_val_s, fill=TEXT_PRIMARY, font=f_lval, anchor="mm")
    f_lbl = load_font(21, bold=False)
    for i, ln in enumerate(wrap_text_px(draw, left_label, f_lbl, panel_w - 64, max_lines=2)):
        draw.text((lcx, box_top + 206 + i * 28), ln, fill=TEXT_BODY, font=f_lbl, anchor="mm")

    # Right Panel (Cyan accent)
    draw.rounded_rectangle([right_x1, box_top, right_x2, box_bot], radius=24, fill=PANEL_BG, outline=CYAN, width=3)
    draw.rounded_rectangle([right_x1 + 36, box_top, right_x2 - 36, box_top + 7], radius=4, fill=CYAN)
    rcx = (right_x1 + right_x2) // 2
    draw.text((rcx, box_top + 44), fit_single_line(draw, ascii_safe(right_name).upper(), f_side, panel_w - 60), fill=CYAN, font=f_side, anchor="mm")
    r_val_s = ascii_safe(right_val)
    f_rval = fit_font_size(draw, r_val_s, panel_w - 64, 66, min_size=34, bold=True)
    draw.text((rcx, box_top + 132), r_val_s, fill=TEXT_PRIMARY, font=f_rval, anchor="mm")
    for i, ln in enumerate(wrap_text_px(draw, right_label, f_lbl, panel_w - 64, max_lines=2)):
        draw.text((rcx, box_top + 206 + i * 28), ln, fill=TEXT_BODY, font=f_lbl, anchor="mm")

    # Center badge pill
    r_txt = ascii_safe(ratio_badge or "VS", "VS")[:14]
    f_vs = load_font(22, bold=True)
    rw = max(_text_width(draw, r_txt, f_vs) + 34, 78)
    cy = (box_top + box_bot) // 2
    draw.rounded_rectangle([mid - rw // 2, cy - 26, mid + rw // 2, cy + 26], radius=22, fill=CYAN, outline=CARD_BG, width=4)
    draw.text((mid, cy), r_txt, fill=(6, 22, 38), font=f_vs, anchor="mm")

    # Relatable context takeaway below panels
    if context_line:
        f_ctx = load_font(23, bold=False)
        ctx_lines = wrap_text_px(draw, context_line, f_ctx, W - 200, max_lines=2)
        ty = box_bot + 44
        for ln in ctx_lines:
            draw.text((mid, ty), ln, fill=TEXT_BODY, font=f_ctx, anchor="mm")
            ty += 32

    _draw_footer(draw, W, H, source, CYAN)
    return _to_png_buf(img)


# ---------------------------------------------------------------------
# 6. Bold Data Spotlight Card (Single Big Statistic / Fact)
# ---------------------------------------------------------------------
def render_spotlight_card(title, hero_stat, hero_unit, context_line, source, subtitle="", badge="DATA SPOTLIGHT  |  KEY STAT"):
    W, H = 1200, 740
    img, draw = _create_base_card(W, H, badge, AMBER)
    y_start = _draw_header(draw, W, title, subtitle)

    panel_top = y_start + 14
    panel_bot = panel_top + 250
    draw.rounded_rectangle([80, panel_top, W - 80, panel_bot], radius=26, fill=PANEL_BG, outline=BORDER, width=2)
    draw.rounded_rectangle([80, panel_top + 18, 94, panel_bot - 18], radius=7, fill=AMBER)

    hero_txt = ascii_safe(hero_stat)[:18]
    f_hero = fit_font_size(draw, hero_txt, W - 260, 112, min_size=54, bold=True)
    draw.text((W // 2, panel_top + 96), hero_txt, fill=AMBER_LIGHT, font=f_hero, anchor="mm")

    unit_txt = fit_single_line(draw, hero_unit, load_font(30, bold=True), W - 240)
    f_unit = fit_font_size(draw, unit_txt, W - 240, 30, min_size=20, bold=True)
    draw.text((W // 2, panel_bot - 58), unit_txt, fill=CYAN, font=f_unit, anchor="mm")

    if context_line:
        f_ctx = load_font(24, bold=False)
        ctx_lines = wrap_text_px(draw, context_line, f_ctx, W - 200, max_lines=2)
        cy = panel_bot + 48
        for ln in ctx_lines:
            draw.text((W // 2, cy), ln, fill=TEXT_BODY, font=f_ctx, anchor="mm")
            cy += 34

    _draw_footer(draw, W, H, source, AMBER)
    return _to_png_buf(img)


# ---------------------------------------------------------------------
# 7. Sleek Ranked Bar Chart (Top 5 Leaderboard)
# ---------------------------------------------------------------------
def render_ranking_card(title, items, source, subtitle="", badge="TOP 5 RANKING  |  LEADERBOARD"):
    clean_items = [it for it in (items or []) if str(it.get("label", "")).strip()][:5]
    if len(clean_items) < 2:
        raise ValueError("ranking requires at least 2 items")

    W, H = 1200, 800
    img, draw = _create_base_card(W, H, badge, CYAN)
    y_start = _draw_header(draw, W, title, subtitle)
    footer_limit = H - 118

    n = len(clean_items)
    avail_h = footer_limit - y_start
    row_step = min(98, max(76, avail_h // max(n, 1)))
    max_val = max((abs(safe_float(it.get("num", 1))) for it in clean_items), default=1.0)
    if max_val <= 0:
        max_val = 1.0

    f_rank = load_font(22, bold=True)
    f_lbl = load_font(24, bold=True)
    f_val = load_font(24, bold=True)

    rank_x = 80
    bar_x = 152
    bar_max_w = W - bar_x - 80
    y = y_start + max(0, (avail_h - n * row_step) // 2)

    for idx, it in enumerate(clean_items):
        num = abs(safe_float(it.get("num", 0)))
        val_str = ascii_safe(it.get("val_str") or _format_num_compact(num))
        col = AMBER if idx == 0 else (CYAN if idx == 1 else (96, 165, 250) if idx == 2 else (100, 116, 139))
        pill_fill = AMBER_SOFT if idx == 0 else CYAN_SOFT if idx == 1 else TRACK_BG

        draw.rounded_rectangle([rank_x, y + 8, rank_x + 52, y + 60], radius=14, fill=pill_fill, outline=col, width=2)
        draw.text((rank_x + 26, y + 34), f"#{idx + 1}", fill=col, font=f_rank, anchor="mm")

        vw = _text_width(draw, val_str, f_val)
        lbl = fit_single_line(draw, it.get("label", ""), f_lbl, bar_max_w - vw - 24)
        draw.text((bar_x, y + 6), lbl, fill=TEXT_PRIMARY if idx < 3 else TEXT_BODY, font=f_lbl)
        draw.text((W - 80, y + 6), val_str, fill=col, font=f_val, anchor="ra")

        bw = max(int((num / max_val) * bar_max_w), 28)
        draw.rounded_rectangle([bar_x, y + 40, bar_x + bar_max_w, y + 64], radius=12, fill=TRACK_BG)
        draw.rounded_rectangle([bar_x, y + 40, bar_x + bw, y + 64], radius=12, fill=col)
        y += row_step

    _draw_footer(draw, W, H, source, CYAN)
    return _to_png_buf(img)


# ---------------------------------------------------------------------
# Adaptive Dispatcher
# ---------------------------------------------------------------------
def render_adaptive_visual(spec, source_override=""):
    """Dispatch JSON visual spec to the best matching chart/infographic with safe fallback."""
    vtype = str(spec.get("visual_type") or "").strip().lower()
    title = str(spec.get("headline") or spec.get("title") or "Observe Statistics").strip()
    subtitle = str(spec.get("subtitle") or "").strip()
    source = str(source_override or spec.get("source") or "Verified Data").strip()

    try:
        if vtype == "donut":
            return render_donut_chart(
                title, spec.get("items") or [], source, subtitle=subtitle,
                center_label=spec.get("center_label", ""), center_sub=spec.get("center_sub", ""),
            ), "donut"
        if vtype == "line_area":
            return render_line_area_chart(
                title, spec.get("points") or spec.get("items") or [], source,
                subtitle=subtitle, unit_suffix=spec.get("unit_suffix", ""),
            ), "line_area"
        if vtype == "timeline":
            return render_timeline_card(
                title, spec.get("events") or spec.get("items") or [], source, subtitle=subtitle,
            ), "timeline"
        if vtype == "vs_card":
            return render_vs_card(
                title,
                spec.get("left_name") or spec.get("item1") or "ENTITY A",
                spec.get("left_val") or spec.get("val1_str") or "",
                spec.get("left_label") or "",
                spec.get("right_name") or spec.get("item2") or "ENTITY B",
                spec.get("right_val") or spec.get("val2_str") or "",
                spec.get("right_label") or "",
                source,
                ratio_badge=spec.get("ratio_badge", "VS"),
                context_line=spec.get("context_line", ""),
                subtitle=subtitle,
                badge=spec.get("badge", "SIDE-BY-SIDE  |  VS COMPARISON"),
            ), "vs_card"
        if vtype == "ranking":
            return render_ranking_card(
                title, spec.get("items") or [], source, subtitle=subtitle,
            ), "ranking"
        if vtype == "spotlight":
            return render_spotlight_card(
                title,
                spec.get("hero_stat") or "",
                spec.get("hero_unit") or "",
                spec.get("context_line") or "",
                source,
                subtitle=subtitle,
            ), "spotlight"
        # Default: horizontal bar chart
        return render_horizontal_bar(
            title, spec.get("items") or [], source, subtitle=subtitle,
        ), "horizontal_bar"
    except Exception as e:
        logger.warning("Visual type '%s' failed (%s); attempting safe fallback.", vtype, e)
        # Safe fallbacks if LLM returned slightly malformed chart schema
        items = spec.get("items") or []
        if items and vtype != "horizontal_bar":
            try:
                return render_horizontal_bar(title, items, source, subtitle=subtitle), "horizontal_bar"
            except Exception:
                pass
        hero = str(spec.get("hero_stat") or spec.get("val1_str") or spec.get("left_val") or "").strip()
        if hero:
            return render_spotlight_card(
                title, hero, str(spec.get("hero_unit") or spec.get("left_name") or ""),
                str(spec.get("context_line") or subtitle), source,
            ), "spotlight"
        raise
