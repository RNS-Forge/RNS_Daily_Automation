from __future__ import annotations

import hashlib
import logging
import math
import os
import random
import textwrap
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from PIL import Image, ImageDraw, ImageFilter, ImageFont

from config.settings import get_settings

logger = logging.getLogger(__name__)

SUPPORTED_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp"}


def build_dated_image_path(downloads_dir: Optional[Path] = None, dt: Optional[datetime] = None) -> Path:
    """Return a unique date-named PNG path inside Posting Activity/downloads (e.g. 2026-12-11.png)."""
    target_dir = downloads_dir or get_settings().downloads_dir
    target_dir.mkdir(parents=True, exist_ok=True)
    date_str = (dt or datetime.now()).strftime("%Y-%m-%d")
    candidate = target_dir / f"{date_str}.png"
    if not candidate.exists():
        return candidate
    idx = 2
    while True:
        candidate = target_dir / f"{date_str}_{idx}.png"
        if not candidate.exists():
            return candidate
        idx += 1


def find_latest_downloaded_image(
    since_ts: float,
    downloads_dir: Optional[Path] = None,
) -> Optional[Path]:
    """Search Posting Activity/downloads and Windows Downloads for a newly downloaded image."""
    project_dl = downloads_dir or get_settings().downloads_dir
    win_dl = Path.home() / "Downloads"
    search_dirs = [project_dl]
    if win_dl.is_dir() and win_dl.resolve() != project_dl.resolve():
        search_dirs.append(win_dl)

    candidates: list[tuple[float, Path]] = []
    for folder in search_dirs:
        if not folder.is_dir():
            continue
        for fp in folder.iterdir():
            if not fp.is_file():
                continue
            if fp.suffix.lower() not in SUPPORTED_IMAGE_EXTS:
                continue
            mtime = fp.stat().st_mtime
            if mtime >= since_ts - 5.0:
                candidates.append((mtime, fp))

    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def import_downloaded_image(
    since_ts: float,
    explicit_path: Optional[str] = None,
    downloads_dir: Optional[Path] = None,
) -> Optional[dict[str, Any]]:
    """
    Locate a downloaded image (explicit path, Posting Activity/downloads, or Windows Downloads),
    convert/save it as a date-named PNG inside Posting Activity/downloads, and validate dimensions.
    """
    target_dir = downloads_dir or get_settings().downloads_dir
    src: Optional[Path] = None
    if explicit_path:
        cand = Path(explicit_path.strip().strip('"'))
        if cand.is_file():
            src = cand
    if src is None:
        src = find_latest_downloaded_image(since_ts=since_ts, downloads_dir=target_dir)
    if src is None:
        return None

    dest = build_dated_image_path(downloads_dir=target_dir)
    with Image.open(src) as im:
        im.convert("RGB").save(dest, format="PNG", optimize=True)

    # Remove raw non-dated temporary download if it is distinct from destination
    try:
        if src.resolve() != dest.resolve():
            src.unlink(missing_ok=True)
    except Exception:
        pass

    w, h = validate_image_file(dest)
    return {
        "local_path": dest,
        "width": w,
        "height": h,
        "provider": "gemini_chat_assisted",
    }

THEMES: dict[str, dict[str, tuple[int, int, int]]] = {
    "neural_navy": {
        "bg_top": (10, 17, 36),
        "bg_bottom": (18, 34, 68),
        "accent": (56, 189, 248),
        "accent_2": (99, 102, 241),
        "card_bg": (16, 26, 52),
        "text_main": (244, 247, 254),
        "text_muted": (166, 184, 214),
    },
    "deep_slate": {
        "bg_top": (15, 23, 42),
        "bg_bottom": (30, 41, 59),
        "accent": (34, 211, 238),
        "accent_2": (168, 85, 247),
        "card_bg": (22, 32, 54),
        "text_main": (248, 250, 252),
        "text_muted": (175, 190, 210),
    },
    "emerald_compute": {
        "bg_top": (9, 26, 28),
        "bg_bottom": (14, 48, 46),
        "accent": (52, 211, 153),
        "accent_2": (56, 189, 248),
        "card_bg": (13, 36, 38),
        "text_main": (242, 253, 250),
        "text_muted": (165, 209, 198),
    },
}


def _load_font(size: int, bold: bool = False, mono: bool = False) -> ImageFont.ImageFont:
    win_fonts = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
    if mono:
        candidates = ["consolab.ttf" if bold else "consola.ttf", "courbd.ttf", "arial.ttf"]
    elif bold:
        candidates = ["segoeuib.ttf", "arialbd.ttf", "calibrib.ttf"]
    else:
        candidates = ["segoeui.ttf", "arial.ttf", "calibri.ttf"]
    for name in candidates:
        fp = win_fonts / name
        if fp.is_file():
            try:
                return ImageFont.truetype(str(fp), size=size)
            except Exception:
                continue
    return ImageFont.load_default()


def render_editorial_pillow_image(
    output_path: Path,
    headline: str,
    sublabel: str,
    category_badge: str,
    source_name: str,
    accent_terms: list[str],
    theme_name: str = "neural_navy",
    seed: int = 42,
) -> tuple[int, int]:
    """Render a crisp 1200x675 editorial technology visual locally."""
    width, height = 1200, 675
    palette = THEMES.get(theme_name, THEMES["neural_navy"])
    canvas = Image.new("RGBA", (width, height))
    draw_bg = ImageDraw.Draw(canvas)
    top, bottom = palette["bg_top"], palette["bg_bottom"]
    for y in range(height):
        ratio = y / max(1, height - 1)
        r = int(top[0] + (bottom[0] - top[0]) * ratio)
        g = int(top[1] + (bottom[1] - top[1]) * ratio)
        b = int(top[2] + (bottom[2] - top[2]) * ratio)
        draw_bg.line([(0, y), (width, y)], fill=(r, g, b, 255))

    accent, accent2 = palette["accent"], palette["accent_2"]
    glow = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    gdraw = ImageDraw.Draw(glow)
    gdraw.ellipse([760, 40, 1220, 500], fill=(*accent, 36))
    gdraw.ellipse([860, 210, 1260, 650], fill=(*accent2, 32))
    canvas = Image.alpha_composite(canvas, glow.filter(ImageFilter.GaussianBlur(radius=52)))

    overlay = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    odraw = ImageDraw.Draw(overlay)
    rng = random.Random(seed)
    for x in range(600, width, 48):
        odraw.line([(x, 0), (x, height)], fill=(*accent, 14), width=1)
    for y in range(0, height, 48):
        odraw.line([(580, y), (width, y)], fill=(*accent, 14), width=1)

    nodes = [(rng.randint(770, 1145), rng.randint(85, 585)) for _ in range(18)]
    for i, (x1, y1) in enumerate(nodes):
        for x2, y2 in nodes[i + 1 :]:
            if math.hypot(x2 - x1, y2 - y1) < 190:
                odraw.line([(x1, y1), (x2, y2)], fill=(*accent, 85), width=2)
    for idx, (nx, ny) in enumerate(nodes):
        rad = 8 if idx % 3 == 0 else 5
        col = accent2 if idx % 2 == 0 else accent
        odraw.ellipse([nx - rad, ny - rad, nx + rad, ny + rad], fill=(*col, 235))

    canvas = Image.alpha_composite(canvas, overlay)
    draw = ImageDraw.Draw(canvas)
    card_bg = palette["card_bg"]
    text_main, text_muted = palette["text_main"], palette["text_muted"]

    draw.rounded_rectangle(
        [48, 48, 760, 627],
        radius=24,
        fill=(*card_bg, 226),
        outline=(*accent, 95),
        width=2,
    )
    draw.rounded_rectangle([84, 84, 154, 90], radius=3, fill=(*accent, 255))

    f_badge = _load_font(20, bold=True, mono=True)
    f_title = _load_font(40, bold=True)
    f_sub = _load_font(23, bold=False)
    f_chip = _load_font(19, bold=True, mono=True)
    f_foot = _load_font(18, bold=False, mono=True)

    badge = (category_badge or "AI BRIEFING").upper()[:24]
    bb = draw.textbbox((0, 0), badge, font=f_badge)
    bw = bb[2] - bb[0] + 34
    draw.rounded_rectangle([84, 112, 84 + bw, 152], radius=18, fill=(*accent, 42), outline=(*accent, 190), width=2)
    draw.text((101, 121), badge, font=f_badge, fill=(*accent, 255))

    y_cur = 185
    for line in textwrap.wrap(headline.strip(), width=28)[:4]:
        draw.text((84, y_cur), line, font=f_title, fill=(*text_main, 255))
        y_cur += 52

    y_cur += 14
    for line in textwrap.wrap(sublabel.strip(), width=48)[:3]:
        draw.text((84, y_cur), line, font=f_sub, fill=(*text_muted, 255))
        y_cur += 32

    cx = 84
    for term in (accent_terms or ["AI", "Research"])[:3]:
        lbl = str(term).strip()[:20]
        if not lbl:
            continue
        tb = draw.textbbox((0, 0), lbl, font=f_chip)
        tw = tb[2] - tb[0] + 28
        if cx + tw > 725:
            break
        draw.rounded_rectangle([cx, 515, cx + tw, 553], radius=10, fill=(*accent2, 48), outline=(*accent2, 175), width=1)
        draw.text((cx + 14, 523), lbl, font=f_chip, fill=(*text_main, 240))
        cx += tw + 12

    draw.line([(84, 574), (724, 574)], fill=(*text_muted, 65), width=1)
    draw.text((84, 588), f"SOURCE: {source_name.upper()[:34]}  |  VERIFIED AI BRIEF", font=f_foot, fill=(*text_muted, 220))

    output_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.convert("RGB").save(output_path, format="PNG", optimize=True)
    return validate_image_file(output_path)


def validate_image_file(path: Path) -> tuple[int, int]:
    if not path.is_file() or path.stat().st_size == 0:
        raise RuntimeError(f"Generated image file missing or empty: {path}")
    with Image.open(path) as im:
        w, h = im.size
    if w < 200 or h < 200:
        raise RuntimeError(f"Generated image dimensions invalid ({w}x{h}): {path}")
    return w, h


def generate_via_gemini_image(prompt: str, output_path: Path) -> tuple[int, int]:
    """Generate image via official google-genai SDK when configured."""
    settings = get_settings()
    api_key = settings.active_image_api_key
    if not api_key:
        raise RuntimeError("IMAGE_API_KEY / GEMINI_API_KEY missing for gemini_image provider.")

    from google import genai

    client = genai.Client(api_key=api_key)
    resp = client.models.generate_content(
        model=settings.IMAGE_MODEL,
        contents=prompt,
    )
    candidates = getattr(resp, "candidates", None) or []
    for cand in candidates:
        parts = getattr(getattr(cand, "content", None), "parts", None) or []
        for part in parts:
            inline = getattr(part, "inline_data", None)
            if inline and getattr(inline, "data", None):
                output_path.parent.mkdir(parents=True, exist_ok=True)
                output_path.write_bytes(inline.data)
                return validate_image_file(output_path)

    raise RuntimeError(f"Model '{settings.IMAGE_MODEL}' did not return inline image bytes.")


def create_image_asset(
    workflow_id: str,
    prompt: str,
    headline: str,
    sublabel: str,
    category_badge: str,
    source_name: str,
    accent_terms: list[str],
    theme_name: str = "neural_navy",
    provider_override: Optional[str] = None,
) -> dict[str, Any]:
    settings = get_settings()
    provider = (provider_override or settings.IMAGE_PROVIDER or "editorial_pillow").lower()
    output_path = build_dated_image_path(downloads_dir=settings.downloads_dir)

    if provider == "gemini_image":
        w, h = generate_via_gemini_image(prompt=prompt, output_path=output_path)
    elif provider == "editorial_pillow":
        seed = int(hashlib.md5(f"{workflow_id}:{headline}".encode("utf-8")).hexdigest()[:8], 16)
        w, h = render_editorial_pillow_image(
            output_path=output_path,
            headline=headline,
            sublabel=sublabel,
            category_badge=category_badge,
            source_name=source_name,
            accent_terms=accent_terms,
            theme_name=theme_name,
            seed=seed,
        )
    else:
        raise ValueError(f"Unsupported IMAGE_PROVIDER '{provider}'.")

    return {
        "local_path": output_path,
        "width": w,
        "height": h,
        "provider": provider,
    }
