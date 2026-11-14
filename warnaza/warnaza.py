"""
Warnaza — Pure Pixel Color Extraction Engine
============================================
Extracts colors that literally exist in the wallpaper.
No synthesis, no centroid, no generation.

Algorithm:
1. Resize image to 200x200 (speed)
2. Bin each pixel's RGB to nearest multiple of 4 (bin_size)
3. Count frequency of every binned color
4. Convert to LAB, split into 3 luminance zones
5. From each zone, pick most frequent colors up to slot quota
6. Sort final palette dark → light by luminance
7. Export JSON, CSS variables, Hyprland rgba format

Usage:
    python warnaza.py wallpaper.jpg
    python warnaza.py wallpaper.jpg --output /path/to/output
    python warnaza.py wallpaper.jpg --preview
    python warnaza.py wallpaper.jpg --mode dark
    python warnaza.py wallpaper.jpg --full
    python warnaza.py wallpaper.jpg --no-cache
"""

import argparse
import configparser
import json
import math
import os
import subprocess
import shutil
from pathlib import Path
from collections import Counter
from functools import lru_cache

from PIL import Image, ImageStat
import numpy as np

# Constants

RESIZE_RES = 200  # Fixed — no reason to change
NUM_COLORS = 32  # Fixed — always 32
ZONE_SLOTS = (11, 11, 10)  # dark0..10, mid0..10, light0..9

# Defaults (overridable via config)
DEFAULT_BIN_SIZE = 4
DEFAULT_DELTA_MIN = 5.0

# Video: GIF sengaja TIDAK di sini — PIL membuka frame pertama GIF dengan cepat,
# dan awww memutar GIF aslinya.
VIDEO_EXTS = {".mp4", ".mkv", ".webm", ".mov", ".m4v"}


def load_extraction_config(config: configparser.ConfigParser) -> tuple[int, float]:
    """Load extraction parameters from config."""
    bin_size = int(config.get("Extraction", "bin_size", fallback=str(DEFAULT_BIN_SIZE)))
    delta_min = float(
        config.get("Extraction", "delta_min", fallback=str(DEFAULT_DELTA_MIN))
    )
    return bin_size, delta_min


# Config


def load_config() -> configparser.ConfigParser:
    """Load config from ~/.config/warnaza/warnaza.conf, create defaults if missing."""
    config_file = Path.home() / ".config" / "warnaza" / "warnaza.conf"

    defaults = {
        "General": {
            "operation_mode": "full",
            "mode": "auto",
            "brightness_threshold": "128",
        },
        "Paths": {
            "templates_dir": "templates",
            "cache_dir": "~/.cache/warnaza",
            "config_dir": "~/.config/warnaza",
        },
        "Features": {
            "generate_preview": "true",
            "set_wallpaper": "true",
            "apply_xresources": "true",
            "run_post_script": "true",
            "create_symlink": "true",
            "deploy_configs": "true",
        },
        "Hooks": {
            "scripts_dir": "~/.config/warnaza/hooks",
        },
        "Hook.Scripts": {
            "enabled": "false",
            "scripts": "",
        },
        "Extraction": {
            "bin_size": "4",
            "delta_min": "5.0",
        },
        "PostScript": {
            "script_path": "warnaza-post.sh",
        },
    }

    config = configparser.ConfigParser()

    if config_file.exists():
        config.read(config_file)
        for section, keys in defaults.items():
            if not config.has_section(section):
                config.add_section(section)
            for key, value in keys.items():
                if not config.has_option(section, key):
                    config.set(section, key, value)
        with open(config_file, "w") as f:
            config.write(f)
    else:
        for section, keys in defaults.items():
            config[section] = keys
        config_file.parent.mkdir(parents=True, exist_ok=True)
        with open(config_file, "w") as f:
            config.write(f)
        print(f"[CONFIG] Created default config: {config_file}")

    return config


# Color Math

@lru_cache(maxsize=None)
def rgb_to_lab(r: int, g: int, b: int) -> tuple[float, float, float]:
    """Convert sRGB (0-255) to CIELAB (L*, a*, b*)."""
    r_, g_, b_ = r / 255.0, g / 255.0, b / 255.0

    def linearize(c):
        return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4

    r_lin, g_lin, b_lin = linearize(r_), linearize(g_), linearize(b_)

    x = r_lin * 0.4124564 + g_lin * 0.3575761 + b_lin * 0.1804375
    y = r_lin * 0.2126729 + g_lin * 0.7151522 + b_lin * 0.0721750
    z = r_lin * 0.0193339 + g_lin * 0.1191920 + b_lin * 0.9503041

    xn, yn, zn = 0.95047, 1.00000, 1.08883

    def f(t):
        return t ** (1 / 3) if t > 0.008856 else (7.787 * t) + (16 / 116)

    fx, fy, fz = f(x / xn), f(y / yn), f(z / zn)
    return 116 * fy - 16, 500 * (fx - fy), 200 * (fy - fz)


def luminance_of(r: int, g: int, b: int) -> float:
    L, _, _ = rgb_to_lab(r, g, b)
    return L


def rgb_to_hex(r: int, g: int, b: int) -> str:
    return f"#{r:02x}{g:02x}{b:02x}"


def hex_to_hyprland(hex_color: str, alpha: str = "ff") -> str:
    return f"rgba({hex_color.lstrip('#').lower()}{alpha})"


def rgb_str(r: int, g: int, b: int) -> str:
    return f"{r},{g},{b}"


def zone_index(luminance: float) -> int:
    if luminance < 33.33:
        return 0
    elif luminance < 66.66:
        return 1
    return 2


def lab_to_rgb(L: float, a: float, b_lab: float) -> tuple[int, int, int]:
    """Convert CIELAB (L*, a*, b*) back to sRGB (0-255), clamped."""
    xn, yn, zn = 0.95047, 1.00000, 1.08883

    def f_inv(t):
        return t**3 if t > 0.206897 else (t - 16 / 116) / 7.787

    fy = (L + 16) / 116
    fx = a / 500 + fy
    fz = fy - b_lab / 200

    x, y, z = f_inv(fx) * xn, f_inv(fy) * yn, f_inv(fz) * zn

    r_lin = 3.2404542 * x - 1.5371385 * y - 0.4985314 * z
    g_lin = -0.9692660 * x + 1.8760108 * y + 0.0415560 * z
    b_lin = 0.0556434 * x - 0.2040259 * y + 1.0572252 * z

    def gamma(c):
        c = max(0.0, min(1.0, c))
        return 12.92 * c if c <= 0.0031308 else 1.055 * (c ** (1 / 2.4)) - 0.055

    return (
        round(gamma(r_lin) * 255),
        round(gamma(g_lin) * 255),
        round(gamma(b_lin) * 255),
    )


def shift_luminance(r: int, g: int, b: int, target_L: float) -> tuple[int, int, int]:
    """Return a new color with the same hue/chroma but different L* luminance."""
    _, a, b_lab = rgb_to_lab(r, g, b)
    return lab_to_rgb(target_L, a, b_lab)


# Video support


def is_video(path: str) -> bool:
    return Path(path).suffix.lower() in VIDEO_EXTS


def get_still(wallpaper_path: str) -> str:
    """Path gambar diam untuk wallpaper ini.

    Gambar/GIF dikembalikan apa adanya. Untuk video, satu keyframe diambil
    dengan ffmpeg (~0.1-0.2s walau 4K) dan di-cache berdasarkan path+mtime+size,
    jadi video yang sama tidak pernah didekode dua kali.
    """
    src = Path(wallpaper_path).expanduser()
    if not is_video(str(src)):
        return str(src)

    import hashlib

    st = src.stat()
    key = hashlib.md5(f"{src.resolve()}|{st.st_mtime_ns}|{st.st_size}".encode())
    still_dir = Path.home() / ".cache" / "warnaza" / "stills"
    still_dir.mkdir(parents=True, exist_ok=True)
    # "_hd": resolusi asli video (dulu 640px -> blur saat jadi wallpaper diam)
    still = still_dir / f"{src.stem}_{key.hexdigest()[:10]}_hd.jpg"

    if still.exists():
        print(f"[VIDEO] Using cached frame: {still.name}")
        return str(still)

    # -skip_frame nokey : hanya decode keyframe (tanpa decode frame P/B)
    # -ss sebelum -i    : seek cepat; detik ke-2 menghindari frame hitam/fade-in
    def grab(ss: int) -> bool:
        r = subprocess.run(
            [
                "ffmpeg", "-loglevel", "error", "-y",
                "-skip_frame", "nokey", "-ss", str(ss), "-i", str(src),
                "-frames:v", "1", "-an", "-sn",
                "-q:v", "2", str(still),
            ]
        )
        return r.returncode == 0 and still.exists()

    if not (grab(2) or grab(0)):  # video lebih pendek dari 2 detik -> frame pertama
        raise RuntimeError(f"ffmpeg gagal mengambil frame dari {src}")
    print(f"[VIDEO] Extracted frame: {still.name}")
    return str(still)


# Brightness Detection


def detect_mode(wallpaper_path: str, threshold: int = 128) -> str:
    """Detect if wallpaper is dark or light based on average brightness."""
    img = Image.open(wallpaper_path)
    img.draft("L", (256, 256))  # JPEG: decode langsung dalam ukuran kecil
    img = img.convert("L")
    img.thumbnail((256, 256))
    avg = ImageStat.Stat(img).mean[0]
    mode = "dark" if avg < threshold else "light"
    print(f"[MODE]  avg brightness={avg:.1f}, threshold={threshold} → {mode}")
    return mode


# Cache


def scheme_path(output_dir: Path, stem: str, mode: str, ext: str = "json") -> Path:
    """Path output/cache. Mode ikut di nama file supaya dark & light tidak bentrok."""
    return output_dir / f"{stem}_{mode}_warnaza.{ext}"


def load_from_cache(stem: str, mode: str, output_dir: Path):
    """
    Load palette from existing JSON in output_dir if available.
    Returns (palette, mode, bin_size) if cache hit, None if cache miss.
    """
    cache_path = scheme_path(output_dir, stem, mode)
    if not cache_path.exists():
        return None

    data = json.loads(cache_path.read_text())
    # Reconstruct palette list from colors dict
    palette = []
    for name, entry in data["colors"].items():
        palette.append({**entry, "name": name})

    print(f"[CACHE] Hit: {cache_path.name}")
    print(f"[CACHE] Skipping extraction — loaded {len(palette)} colors from cache")
    return palette, data.get("mode", "dark"), data.get("bin_size", DEFAULT_BIN_SIZE)


# Extraction Core

def extract_pixels(
    image_path: str, bin_size: int = DEFAULT_BIN_SIZE, fast: bool = False
) -> Counter:
    """Open image, resize, bin every pixel, return frequency counter.

    fast=True (frame video resolusi penuh): decode JPEG langsung dalam ukuran kecil.
    """
    img = Image.open(image_path)
    if fast:
        img.draft("RGB", (RESIZE_RES * 2, RESIZE_RES * 2))
    img = img.convert("RGBA")
    img = img.resize((RESIZE_RES, RESIZE_RES), Image.LANCZOS)

    bg = Image.new("RGBA", img.size, (0, 0, 0, 255))
    bg.paste(img, mask=img.split()[3])
    img = bg.convert("RGB")

    arr = np.asarray(img, dtype=np.float32)
    binned = np.minimum(255, np.round(arr / bin_size) * bin_size).astype(np.int64)
    flat = binned.reshape(-1, 3)
    keys = flat[:, 0] * 65536 + flat[:, 1] * 256 + flat[:, 2]
    uniq, counts = np.unique(keys, return_counts=True)

    counter = Counter()
    for k, c in zip(uniq.tolist(), counts.tolist()):
        counter[(k >> 16, (k >> 8) & 255, k & 255)] = c

    return counter


def pick_zone(
    candidates: list, quota: int, delta_min: float = DEFAULT_DELTA_MIN
) -> tuple[list, int]:
    """Pick up to quota colors enforcing delta_min luminance between picks."""
    picked: list[tuple[int, int, int]] = []
    last_L: float | None = None

    for _, color in candidates:
        if len(picked) >= quota:
            break
        L = luminance_of(*color)
        if last_L is None or abs(L - last_L) >= delta_min:
            picked.append(color)
            last_L = L

    return picked, max(0, quota - len(picked))


def pick_colors(
    counter: Counter, slots: tuple, delta_min: float
) -> list[tuple[int, int, int]]:
    """Distribute colors across 3 luminance zones with delta filtering."""
    zones: dict[int, list] = {0: [], 1: [], 2: []}
    for (r, g, b), count in counter.items():
        zones[zone_index(luminance_of(r, g, b))].append((count, (r, g, b)))
    for z in zones:
        zones[z].sort(reverse=True)

    selected: list[tuple[int, int, int]] = []
    selected_set: set[tuple[int, int, int]] = set()

    for z in range(3):
        picked, _ = pick_zone(zones[z], list(slots)[z], delta_min)
        selected.extend(picked)
        selected_set.update(picked)

    selected.sort(key=lambda c: luminance_of(*c))
    return selected


# Build Palette


def make_entry(r: int, g: int, b: int) -> dict:
    """Build a single palette entry dict from RGB."""
    L, _, _ = rgb_to_lab(r, g, b)
    return {
        "hex": rgb_to_hex(r, g, b),
        "rgb": rgb_str(r, g, b),
        "hypr": hex_to_hyprland(rgb_to_hex(r, g, b)),
        "r": r,
        "g": g,
        "b": b,
        "luminance": round(L, 2),
        "zone": ["dark", "mid", "light"][zone_index(L)],
    }


def fill_missing_zones(entries: list[dict]) -> list[dict]:
    """
    If any zone is incomplete, generate missing colors by shifting
    the luminance of the nearest anchor. Hue and chroma are preserved.
    """
    dark_entries = [e for e in entries if e["zone"] == "dark"]
    mid_entries = [e for e in entries if e["zone"] == "mid"]
    light_entries = [e for e in entries if e["zone"] == "light"]

    if not mid_entries and not dark_entries and not light_entries:
        return entries

    filled = list(entries)

    # ── Fill dark zone ──────────────────────────────────────────────────────
    if len(dark_entries) < ZONE_SLOTS[0]:
        anchor = dark_entries[0] if dark_entries else mid_entries[0]
        slots = ZONE_SLOTS[0] - len(dark_entries)
        L_top = (dark_entries[0]["luminance"] - 0.5) if dark_entries else 32.0
        L_top = min(L_top, 32.0)
        L_bot = 2.0

        print(
            f"[FILL]  Dark zone incomplete ({len(dark_entries)}/{ZONE_SLOTS[0]}) — generating {slots} colors (L={L_bot:.1f}→{L_top:.1f})"
        )
        for i in range(slots):
            t = i / (slots - 1) if slots > 1 else 0
            target_L = L_bot + t * (L_top - L_bot)
            r, g, b = shift_luminance(anchor["r"], anchor["g"], anchor["b"], target_L)
            entry = make_entry(r, g, b)
            entry["zone"] = "dark"
            entry["synthesized"] = True
            filled.append(entry)

    # ── Fill mid zone ───────────────────────────────────────────────────────
    if len(mid_entries) < ZONE_SLOTS[1]:
        slots = ZONE_SLOTS[1] - len(mid_entries)
        slots_low = slots // 2
        slots_high = slots - slots_low

        print(
            f"[FILL]  Mid zone incomplete ({len(mid_entries)}/{ZONE_SLOTS[1]}) — generating {slots} colors"
        )

        # Fill under mid0 — from 33.5 up to mid0
        anchor = (
            mid_entries[0]
            if mid_entries
            else (dark_entries[-1] if dark_entries else light_entries[0])
        )
        L_bot = 33.5
        L_top = mid_entries[0]["luminance"] if mid_entries else 40.0
        L_top = max(L_top, L_bot + 0.5)
        for i in range(slots_low):
            t = (i + 1) / (slots_low + 1)
            target_L = L_bot + t * (L_top - L_bot)
            r, g, b = shift_luminance(anchor["r"], anchor["g"], anchor["b"], target_L)
            entry = make_entry(r, g, b)
            entry["zone"] = "mid"
            entry["synthesized"] = True
            filled.append(entry)

        # Fill over mid[-1] — from mid[-1] up to 65.0
        anchor = (
            mid_entries[-1]
            if mid_entries
            else (dark_entries[-1] if dark_entries else light_entries[0])
        )
        L_bot = mid_entries[-1]["luminance"] if mid_entries else 40.0
        L_top = 65.0
        for i in range(slots_high):
            t = (i + 1) / (slots_high + 1)
            target_L = L_bot + t * (L_top - L_bot)
            target_L = min(target_L, 65.0)
            r, g, b = shift_luminance(anchor["r"], anchor["g"], anchor["b"], target_L)
            entry = make_entry(r, g, b)
            entry["zone"] = "mid"
            entry["synthesized"] = True
            filled.append(entry)

    # Re-evaluate light_entries
    light_entries = [
        e
        for e in filled
        if e["zone"] == "light" or (e.get("synthesized") and e["luminance"] > 66.66)
    ]

    # Fill light zone
    if len(light_entries) < ZONE_SLOTS[2]:
        anchor = light_entries[-1] if light_entries else mid_entries[-1]
        slots = ZONE_SLOTS[2] - len(light_entries)
        L_bot = (light_entries[-1]["luminance"] + 0.5) if light_entries else 67.0
        L_bot = (
            max(light_entries[-1]["luminance"] + 0.5, 67.0) if light_entries else 67.0
        )
        L_top = 95.0

        print(
            f"[FILL]  Light zone incomplete ({len(light_entries)}/{ZONE_SLOTS[2]}) — generating {slots} colors (L={L_bot:.1f}→{L_top:.1f})"
        )
        for i in range(slots):
            t = i / (slots - 1) if slots > 1 else 0
            target_L = L_bot + t * (L_top - L_bot)
            r, g, b = shift_luminance(anchor["r"], anchor["g"], anchor["b"], target_L)
            entry = make_entry(r, g, b)
            entry["zone"] = "light"
            entry["synthesized"] = True
            filled.append(entry)

    return filled


def build_palette(colors: list[tuple[int, int, int]], mode: str = "dark") -> list[dict]:
    """Build palette entries with zone+index naming.
    If any zone is incomplete, fills it via luminance-shifted colors
    derived from the nearest anchor (hue/chroma preserved).
    """
    entries = [make_entry(r, g, b) for r, g, b in colors]

    # Fill missing zones before naming
    entries = fill_missing_zones(entries)

    # Re-assign zone berdasarkan luminance aktual (synthesized entries mungkin mismatch)
    for entry in entries:
        if not entry.get("synthesized"):
            entry["zone"] = ["dark", "mid", "light"][zone_index(entry["luminance"])]

    # Sort dark → light
    entries.sort(key=lambda e: e["luminance"])

    # Assign names
    zone_counters = {"dark": 0, "mid": 0, "light": 0}
    for entry in entries:
        z = entry["zone"]
        entry["name"] = f"{z}{zone_counters[z]}"
        zone_counters[z] += 1

    return entries


# Export


def export_json(
    palette: list[dict],
    wallpaper_path: str,
    mode: str,
    output_path: Path,
    bin_size: int = DEFAULT_BIN_SIZE,
):
    colors_by_name = {
        e["name"]: {k: v for k, v in e.items() if k != "name"} for e in palette
    }
    output = {
        "wallpaper": str(Path(wallpaper_path).resolve()),
        "mode": mode,
        "bin_size": bin_size,
        "total": len(palette),
        "colors": colors_by_name,
    }
    with open(output_path, "w") as f:
        json.dump(output, f, indent=2)
    print(f"[JSON]  → {output_path}")


def export_css(palette: list[dict], mode: str, output_path: Path):
    lines = [f"/* Warnaza — mode: {mode} */", ":root {"]
    for entry in palette:
        lines.append(
            f"  --warnaza-{entry['name']}: {entry['hex']};  /* L={entry['luminance']} */"
        )
    lines.append("}")
    with open(output_path, "w") as f:
        f.write("\n".join(lines))
    print(f"[CSS]   → {output_path}")


def export_shell(palette: list[dict], mode: str, output_path: Path):
    lines = [f"# Warnaza — shell color variables (mode: {mode})"]
    lines.append(f'WARNAZA_MODE="{mode}"')
    for entry in palette:
        n = entry["name"].upper()
        lines.append(f'WARNAZA_{n}="{entry["hex"]}"')
        lines.append(f'WARNAZA_{n}_HYPR="{entry["hypr"]}"')
        lines.append(f'WARNAZA_{n}_RGB="{entry["rgb"]}"')
    with open(output_path, "w") as f:
        f.write("\n".join(lines))
    print(f"[SH]    → {output_path}")


def export_preview(palette: list[dict], output_path: Path):
    try:
        from PIL import ImageDraw
    except ImportError:
        print("[WARN] Pillow not available for preview")
        return

    SWATCH_W, SWATCH_H, COLS = 80, 60, 16
    ROWS = math.ceil(len(palette) / COLS)
    img = Image.new("RGB", (SWATCH_W * COLS, SWATCH_H * ROWS), (20, 20, 20))
    draw = ImageDraw.Draw(img)

    for i, entry in enumerate(palette):
        col, row = i % COLS, i // COLS
        draw.rectangle(
            [
                col * SWATCH_W,
                row * SWATCH_H,
                (col + 1) * SWATCH_W,
                (row + 1) * SWATCH_H,
            ],
            fill=(entry["r"], entry["g"], entry["b"]),
        )

    img.save(output_path)
    print(f"[PNG]   → {output_path}")


# Ricing Operations


def apply_templates(
    palette: list[dict],
    mode: str,
    wallpaper_path: str,
    config: configparser.ConfigParser,
) -> list[str]:
    """Apply palette to all .template files in parallel, output to cache dir."""
    config_tmpl_dir = Path.home() / ".config" / "warnaza" / "templates"
    cache_dir = Path(config.get("Paths", "cache_dir")).expanduser()
    cache_dir.mkdir(parents=True, exist_ok=True)

    try:
        from importlib.resources import files

        bundled_path = Path(str(files("warnaza").joinpath("templates")))
    except Exception:
        bundled_path = None

    template_files: dict[str, Path] = {}

    if bundled_path and bundled_path.exists():
        for t in bundled_path.glob("*.template"):
            template_files[t.name] = t

    if config_tmpl_dir.exists():
        for t in config_tmpl_dir.glob("*.template"):
            if t.name in template_files:
                print(f"[TMPL]  Override: {t.name}")
            template_files[t.name] = t

    if not template_files:
        print("[TMPL]  No templates found")
        return []

    context: dict[str, str] = {
        "warnaza_mode": mode,
        "wallpaper_path": str(Path(wallpaper_path).resolve()),
    }
    for entry in palette:
        n = entry["name"]
        context[n] = entry["hex"]
        context[f"{n}_rgb"] = entry["rgb"]
        context[f"{n}_hypr"] = entry["hypr"]

    generated = []
    print(f"\n[TMPL]  Applying {len(template_files)} template(s) in parallel...")

    from concurrent.futures import ThreadPoolExecutor, as_completed

    def process_template(item: tuple[str, Path]) -> tuple[bool, str, str]:
        name, path = item
        try:
            text = path.read_text()
            for key, value in context.items():
                text = text.replace(f"{{{{{key}}}}}", value)
            out = cache_dir / Path(name).stem
            out.write_text(text)
            return True, name, str(out)
        except Exception as e:
            return False, name, str(e)

    with ThreadPoolExecutor(max_workers=4) as executor:
        futures = {
            executor.submit(process_template, item): item
            for item in template_files.items()
        }
        for future in as_completed(futures):
            ok, name, result = future.result()
            if ok:
                generated.append(result)
                print(f"✓ {name} → {result}")
            else:
                print(f"✗ {name}: {result}")

    return generated


def deploy_configs(config: configparser.ConfigParser):
    """Deploy generated configs based on deploy.json."""
    deploy_file = Path.home() / ".config" / "warnaza" / "deploy.json"
    cache_dir = Path(config.get("Paths", "cache_dir")).expanduser()

    if not deploy_file.exists():
        deploy_file.parent.mkdir(parents=True, exist_ok=True)
        deploy_file.write_text(json.dumps({"deployments": []}, indent=2))
        print(f"[DEPLOY] Created empty deploy.json: {deploy_file}")
        return

    data = json.loads(deploy_file.read_text())
    print(f"\n[DEPLOY] Deploying {len(data.get('deployments', []))} config(s)...")

    for item in data.get("deployments", []):
        src = cache_dir / item["source"]
        dest = Path(item["destination"]).expanduser()
        if src.exists():
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dest)
            print(f"✓ {item['source']} → {dest}")
        else:
            print(f"✗ {item['source']} not found in cache")


def set_wallpaper(wallpaper_path: str):
    """Set wallpaper using feh."""
    wp = Path(wallpaper_path).expanduser()
    if wp.exists():
        subprocess.run(["feh", "--bg-fill", str(wp)], check=False)
        print(f"[WALL]  Set wallpaper: {wp.name}")
    else:
        print(f"[WALL]  File not found: {wp}")


def apply_xresources(config: configparser.ConfigParser):
    """Merge Xresources from cache."""
    cache_dir = Path(config.get("Paths", "cache_dir")).expanduser()
    xresources = cache_dir / "colors.Xresources"
    if xresources.exists():
        subprocess.run(["xrdb", "-merge", str(xresources)], check=False)
        print(f"[XRES]  Applied Xresources")
    else:
        print(f"[XRES]  No colors.Xresources found (add template to generate it)")


def create_symlink(wallpaper_path: str, still_path: str | None = None):
    """Create symlink to current wallpaper in ~/.config/warnaza."""
    config_dir = Path.home() / ".config" / "warnaza"
    config_dir.mkdir(parents=True, exist_ok=True)
    symlink_path = config_dir / "current_wallpaper"
    wallpaper = Path(wallpaper_path).resolve()

    if symlink_path.exists() or symlink_path.is_symlink():
        symlink_path.unlink()
    symlink_path.symlink_to(wallpaper)
    print(f"[LINK]  → {symlink_path}")

    # Gambar diam (frame video) untuk rofi/magick dsb.
    still_link = config_dir / "current_wallpaper_still"
    if still_link.exists() or still_link.is_symlink():
        still_link.unlink()
    still_link.symlink_to(Path(still_path or wallpaper_path).resolve())


def run_hook_scripts(
    palette: list[dict],
    mode: str,
    wallpaper_path: str,
    config: configparser.ConfigParser,
    still_path: str | None = None,
):
    """Run external hook scripts with color env vars."""
    if not config.getboolean("Hook.Scripts", "enabled", fallback=False):
        return

    scripts_dir = Path(config.get("Hooks", "scripts_dir")).expanduser()
    if not scripts_dir.exists():
        return

    scripts = [
        s.strip()
        for s in config.get("Hook.Scripts", "scripts", fallback="").split(",")
        if s.strip()
    ]

    env = os.environ.copy()
    env["WARNAZA_MODE"] = mode
    env["WARNAZA_WALLPAPER"] = str(Path(wallpaper_path).resolve())
    # Gambar diam (frame untuk video) — untuk tool yang tidak bisa baca video
    env["WARNAZA_WALLPAPER_STILL"] = str(Path(still_path or wallpaper_path).resolve())
    for entry in palette:
        n = entry["name"].upper()
        env[f"WARNAZA_{n}"] = entry["hex"]
        env[f"WARNAZA_{n}_HYPR"] = entry["hypr"]
        env[f"WARNAZA_{n}_RGB"] = entry["rgb"]

    print(f"\n[HOOK]  Running {len(scripts)} hook script(s)...")
    for script_name in scripts:
        script = scripts_dir / script_name
        if script.exists():
            try:
                subprocess.run(
                    ["bash", str(script)],
                    env=env,
                    check=True,
                    stdin=subprocess.DEVNULL,
                    timeout=15,  # hook yang tidak pernah selesai tidak boleh menggantung CLI
                )
                print(f"✓ {script_name}")
            except Exception as e:
                print(f"✗ {script_name}: {e}")


def run_post_script(config: configparser.ConfigParser):
    """Run post-generation script."""
    script_path = config.get("PostScript", "script_path", fallback="warnaza-post.sh")

    if not Path(script_path).is_absolute():
        config_dir = Path(config.get("Paths", "config_dir")).expanduser()
        script_path = config_dir / script_path

    script = Path(script_path).expanduser()
    if script.exists():
        subprocess.run(["bash", str(script)], check=False)
        print(f"[POST]  Executed {script.name}")
    else:
        print(f"[POST]  Script not found: {script}")


# CLI


def main():
    parser = argparse.ArgumentParser(
        description="Warnaza — Pure pixel color extraction from wallpaper",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("wallpaper", help="Path to wallpaper image")
    parser.add_argument(
        "--output", "-o", default=None, help="Output directory override"
    )
    parser.add_argument(
        "--mode",
        "-m",
        choices=["auto", "dark", "light"],
        default=None,
        help="Force dark/light mode",
    )
    parser.add_argument(
        "--preview", "-p", action="store_true", help="Generate PNG palette preview"
    )
    parser.add_argument(
        "--generate-only",
        "-g",
        action="store_true",
        help="Only extract colors, skip ricing",
    )
    parser.add_argument(
        "--full", "-f", action="store_true", help="Apply all configurations"
    )
    parser.add_argument(
        "--no-shell", action="store_true", help="Skip shell variables export"
    )
    parser.add_argument(
        "--no-cache", action="store_true", help="Force re-extraction, ignore cache"
    )

    args = parser.parse_args()
    config = load_config()

    wallpaper = args.wallpaper
    if not Path(wallpaper).exists():
        print(f"[ERROR] File not found: {wallpaper}")
        return

    # Resolve operation mode
    if args.generate_only:
        operation_mode = "generate"
    elif args.full:
        operation_mode = "full"
    else:
        operation_mode = config.get("General", "operation_mode", fallback="full")

    # Resolve dirs
    config_dir = Path(config.get("Paths", "config_dir")).expanduser()
    output_dir = (
        Path(args.output).expanduser() if args.output else config_dir / "output"
    )
    sample_dir = config_dir / "sample"
    output_dir.mkdir(parents=True, exist_ok=True)
    sample_dir.mkdir(parents=True, exist_ok=True)

    stem = Path(wallpaper).stem

    # Video -> satu frame diam (cache). Gambar/GIF: path asli.
    # Semua analisis warna memakai `source_img`, tidak pernah membuka video langsung.
    source_img = get_still(wallpaper)

    # Load extraction params
    bin_size, delta_min = load_extraction_config(config)

    # Tentukan mode DULU (murah: gambar kecil), karena cache dipisah per mode
    mode_override = args.mode or config.get("General", "mode", fallback="auto")
    if mode_override == "auto":
        threshold = int(config.get("General", "brightness_threshold", fallback="128"))
        mode = detect_mode(source_img, threshold)
    else:
        mode = mode_override

    # Try cache first (unless --no-cache)
    palette = None

    if not args.no_cache:
        cached = load_from_cache(stem, mode, output_dir)
        if cached is not None:
            palette, mode, bin_size = cached

    # Cache miss — run full extraction
    if palette is None:
        print(f"\nWarnaza extracting: {Path(wallpaper).name}")
        print(f"mode={mode}, operation={operation_mode}")
        print(
            f"bin_size={bin_size}, resize={RESIZE_RES}x{RESIZE_RES}, target={NUM_COLORS} colors"
        )
        print(
            f"zones: {ZONE_SLOTS[0]} dark / {ZONE_SLOTS[1]} mid / {ZONE_SLOTS[2]} light, delta_min={delta_min}\n"
        )

        counter = extract_pixels(source_img, bin_size, fast=is_video(wallpaper))
        print(f"unique binned colors: {len(counter)}")

        colors = pick_colors(counter, ZONE_SLOTS, delta_min)
        palette = build_palette(colors, mode)

        dark_c = sum(1 for e in palette if e["zone"] == "dark")
        mid_c = sum(1 for e in palette if e["zone"] == "mid")
        light_c = sum(1 for e in palette if e["zone"] == "light")
        print(f"extracted: {dark_c} dark / {mid_c} mid / {light_c} light\n")

        for e in palette:
            bar = "█" * int(e["luminance"] / 5)
            print(f"{e['name']:<8} {e['hex']}  L={e['luminance']:5.1f}  {bar}")

        print()

    else:
        print(f"mode={mode}, operation={operation_mode}\n")

    # Always export — timestamp always updated regardless cache hit or miss
    export_json(palette, wallpaper, mode, scheme_path(output_dir, stem, mode), bin_size)
    export_css(palette, mode, scheme_path(output_dir, stem, mode, "css"))
    if not args.no_shell:
        export_shell(palette, mode, scheme_path(output_dir, stem, mode, "sh"))
    if args.preview or config.getboolean("Features", "generate_preview", fallback=True):
        export_preview(palette, sample_dir / f"{stem}_warnaza_preview.png")

    # Full mode: ricing (always runs, cache or not)
    if operation_mode == "full":
        print(f"\n{'='*50}")
        print("[FULL]  Applying configurations...")

        apply_templates(palette, mode, wallpaper, config)

        if config.getboolean("Features", "deploy_configs", fallback=True):
            deploy_configs(config)
        if config.getboolean("Features", "set_wallpaper", fallback=True):
            set_wallpaper(wallpaper)
        if config.getboolean("Features", "apply_xresources", fallback=True):
            apply_xresources(config)
        if config.getboolean("Features", "create_symlink", fallback=True):
            create_symlink(wallpaper, source_img)

        run_hook_scripts(palette, mode, wallpaper, config, source_img)

        if config.getboolean("Features", "run_post_script", fallback=True):
            run_post_script(config)
    else:
        print(f"\n{'='*50}")
        print("[INFO]  Generate-only mode — ricing skipped")
        print("        Use --full or set operation_mode=full in config to apply")

    print(f"\nDone! Output in: {output_dir}")


if __name__ == "__main__":
    main()
