#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Optimize images for CHM size reduction while keeping full Windows hh.exe
(IE/Trident) compatibility (JPEG / PNG / GIF only; no WebP).

Features:
- Convert large opaque photographic PNGs (no transparency, >min_png_colors, >=min_png_kb)
  to progressive optimized JPEG, updating all references in .htm/.html/.css/.hhp.
- Losslessly re-compress transparent or low-color/small PNGs.
- Re-compress JPG/JPEG files (stripping EXIF/ICC/XMP/Photoshop metadata after
  baking EXIF orientation via ImageOps.exif_transpose, optionally capping max dimension).
- Only overwrite/convert when strictly smaller; preserve exact file encodings and line endings.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import sys
import urllib.parse
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

from PIL import Image, ImageOps

SKIP_DIRS = {".git"}
TEXT_EXTS = {".htm", ".html", ".css"}
HHP_EXTS = {".hhp"}
IMG_EXTS = {".jpg", ".jpeg", ".png"}

META_CHARSET_RE = re.compile(
    rb'charset\s*=\s*["\']?\s*([A-Za-z0-9_\-]+)', re.IGNORECASE
)

# Combined attribute matcher: double-quoted (allows '), single-quoted (allows "), then unquoted
ATTR_RE = re.compile(
    r"""(?P<prefix>\b(?:src|href|background)\s*=\s*)"""
    r"""(?:"(?P<dqurl>[^"]+)"|'(?P<squrl>[^']+)'|(?P<uurl>[^\s>"']+))""",
    re.IGNORECASE,
)

CSS_URL_RE = re.compile(
    r"""(?P<prefix>url\(\s*)"""
    r"""(?:"(?P<dqurl>[^"]+)"|'(?P<squrl>[^']+)'|(?P<uurl>[^"')]+))"""
    r"""(?P<suffix>\s*\))""",
    re.IGNORECASE,
)

PNG_EXT_ENC_RE = re.compile(
    r"(?:\.|%2e)(?:p|%70)(?:n|%6e)(?:g|%67)$", re.IGNORECASE
)


def is_external_url(url: str) -> bool:
    u = url.strip().lower()
    return u.startswith(("http://", "https://", "mailto:", "data:", "javascript:", "ftp:", "file:", "mk:@", "#"))


def norm_rel_key(path: str) -> str:
    return os.path.normpath(path).replace("\\", "/").lstrip("./").lower()


def has_real_transparency(im: Image.Image) -> bool:
    if im.mode in ("RGBA", "LA"):
        alpha = im.getchannel("A")
        extrema = alpha.getextrema()
        if extrema[0] < 255:
            return True
    elif im.mode == "P":
        if "transparency" in im.info:
            return True
    elif "transparency" in im.info:
        return True
    return False


def detect_encoding_strict(raw: bytes) -> Tuple[Optional[str], Optional[str]]:
    """Return (encoding, decoded_text) with guaranteed lossless round-trip."""
    if raw.startswith(b"\xef\xbb\xbf"):
        try:
            text = raw.decode("utf-8-sig")
            if text.encode("utf-8-sig") == raw:
                return "utf-8-sig", text
        except UnicodeError:
            pass
        return None, None

    m = META_CHARSET_RE.search(raw[:4096])
    declared = m.group(1).decode("ascii", errors="ignore").lower() if m else ""

    candidates: List[str] = []
    if declared in ("utf-8", "utf8"):
        candidates = ["utf-8", "gb18030"]
    else:
        candidates = ["gb18030", "utf-8"]

    for enc in candidates:
        try:
            text = raw.decode(enc, errors="strict")
            if text.encode(enc) == raw:
                return enc, text
        except UnicodeError:
            continue

    return None, None


def resolve_candidate(base_dir: str, raw_url: str, known_keys: Set[str]) -> Optional[Tuple[str, str]]:
    """
    Resolve raw_url (relative to base_dir) against known_keys.
    Returns (matched_key, decode_mode) where decode_mode indicates how the URL was decoded.
    """
    if is_external_url(raw_url):
        return None
    # Split off query/fragment
    url_part = raw_url.split("#", 1)[0].split("?", 1)[0]
    if not url_part:
        return None

    # Quick extension check before expensive unquote
    if not PNG_EXT_ENC_RE.search(url_part):
        return None

    trials: List[Tuple[str, str]] = [("plain", url_part)]
    if "%" in url_part:
        for enc in ("utf-8", "gb18030"):
            try:
                dec = urllib.parse.unquote(url_part, encoding=enc, errors="strict")
                if dec != url_part:
                    trials.append((enc, dec))
            except UnicodeError:
                continue

    for mode, candidate in trials:
        joined = os.path.join(base_dir, candidate.replace("/", os.sep).replace("\\", os.sep))
        key = norm_rel_key(joined)
        if key in known_keys:
            return key, mode
    return None


def replace_url_target(raw_url: str, old_rel: str, new_rel: str, decode_mode: str) -> Optional[str]:
    """
    Replace only the filename / .png suffix inside raw_url while preserving
    query/fragment, path separators, and existing URL-encoding style.
    """
    # Separate path from ?query/#fragment
    q_idx = len(raw_url)
    for ch in ("?", "#"):
        idx = raw_url.find(ch)
        if idx != -1 and idx < q_idx:
            q_idx = idx
    url_path = raw_url[:q_idx]
    tail = raw_url[q_idx:]

    old_name = os.path.basename(old_rel)
    new_name = os.path.basename(new_rel)
    old_stem, _ = os.path.splitext(old_name)
    new_stem, new_ext = os.path.splitext(new_name)

    # Case 1: simple extension change (stem unchanged)
    if old_stem.lower() == new_stem.lower():
        new_path, count = PNG_EXT_ENC_RE.subn(new_ext, url_path, count=1)
        if count == 1:
            return new_path + tail
        return None

    # Case 2: stem changed (collision suffix like _png.jpg)
    sep_idx = max(url_path.rfind("/"), url_path.rfind("\\"))
    dir_part = url_path[: sep_idx + 1] if sep_idx != -1 else ""
    if decode_mode == "plain":
        return dir_part + new_name + tail
    else:
        enc = "utf-8" if decode_mode == "utf-8" else "gb18030"
        return dir_part + urllib.parse.quote(new_name, encoding=enc, safe="._-()[] ") + tail


def iter_repo_files(root: str) -> List[str]:
    result: List[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for fn in filenames:
            result.append(os.path.join(dirpath, fn))
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="Optimize images for CHM size reduction.")
    parser.add_argument("--root", default=".", help="Repository root directory (default: .)")
    parser.add_argument("--dry-run", action="store_true", help="Analyze and preview without modifying files.")
    parser.add_argument("--jpg-quality", type=int, default=80, help="JPEG quality for JPG re-compression (default: 80)")
    parser.add_argument("--png-to-jpg-quality", type=int, default=82, help="JPEG quality for opaque PNG->JPG (default: 82)")
    parser.add_argument("--max-dim", type=int, default=1200, help="Max width/height in pixels; 0 disables resizing (default: 1200)")
    parser.add_argument("--min-png-colors", type=int, default=256, help="Keep PNGs with <= this many colors as PNG (default: 256)")
    parser.add_argument("--min-png-kb", type=int, default=20, help="Keep PNGs smaller than this KB as PNG (default: 20)")
    parser.add_argument("--report-json", default="", help="Optional path to write JSON summary report.")
    args = parser.parse_args()

    root = os.path.abspath(args.root)
    orig_cwd = os.getcwd()
    os.chdir(root)

    all_files = [os.path.relpath(p, root) for p in iter_repo_files(root)]
    existing_lower: Set[str] = {norm_rel_key(p) for p in all_files}
    planned_targets_lower: Set[str] = set()

    png_files = sorted([p for p in all_files if os.path.splitext(p)[1].lower() == ".png"])
    jpg_files = sorted([p for p in all_files if os.path.splitext(p)[1].lower() in (".jpg", ".jpeg")])
    text_files = sorted([p for p in all_files if os.path.splitext(p)[1].lower() in TEXT_EXTS])
    hhp_files = sorted([p for p in all_files if os.path.splitext(p)[1].lower() in HHP_EXTS])

    stats = {
        "dry_run": args.dry_run,
        "params": {
            "jpg_quality": args.jpg_quality,
            "png_to_jpg_quality": args.png_to_jpg_quality,
            "max_dim": args.max_dim,
            "min_png_colors": args.min_png_colors,
            "min_png_kb": args.min_png_kb,
        },
        "png_total": len(png_files),
        "png_converted_to_jpg": 0,
        "png_converted_orig_bytes": 0,
        "png_converted_new_bytes": 0,
        "png_collision_renamed": 0,
        "png_kept_recompressed": 0,
        "png_kept_unchanged": 0,
        "png_kept_orig_bytes": 0,
        "png_kept_new_bytes": 0,
        "jpg_total": len(jpg_files),
        "jpg_recompressed": 0,
        "jpg_resized": 0,
        "jpg_unchanged": 0,
        "jpg_orig_bytes": 0,
        "jpg_new_bytes": 0,
        "errors": [],
        "text_files_updated": 0,
        "hhp_files_updated": 0,
        "refs_replaced": 0,
        "text_files_skipped_encoding": [],
        "remaining_refs_after_rewrite": [],
        "png_to_jpg_map": {},
    }

    # Pending writes: (new_path, bytes)
    new_jpgs_to_write: List[Tuple[str, str, bytes]] = []  # (old_png, new_jpg, data)
    png_overwrites: List[Tuple[str, bytes]] = []
    jpg_overwrites: List[Tuple[str, bytes]] = []

    print(f"Scanning {len(png_files)} PNG files and {len(jpg_files)} JPG/JPEG files...")

    # 1. Process PNG files
    for p in png_files:
        orig_bytes = os.path.getsize(p)
        try:
            with open(p, "rb") as f:
                raw = f.read()
            im = Image.open(io.BytesIO(raw))
            im.load()
            im = ImageOps.exif_transpose(im)
        except Exception as e:
            stats["errors"].append(f"PNG open error {p}: {e}")
            stats["png_kept_unchanged"] += 1
            stats["png_kept_orig_bytes"] += orig_bytes
            stats["png_kept_new_bytes"] += orig_bytes
            continue

        is_transparent = has_real_transparency(im)
        can_convert = False
        if not is_transparent and orig_bytes >= args.min_png_kb * 1024:
            rgb_check = im.convert("RGB")
            colors = rgb_check.getcolors(maxcolors=args.min_png_colors)
            if colors is None:  # strictly more than min_png_colors
                can_convert = True

        if can_convert:
            out_im = im.convert("L") if im.mode == "L" else im.convert("RGB")
            if args.max_dim > 0 and max(out_im.size) > args.max_dim:
                out_im.thumbnail((args.max_dim, args.max_dim), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            out_im.save(buf, format="JPEG", quality=args.png_to_jpg_quality, optimize=True, progressive=True)
            data = buf.getvalue()
            if len(data) < int(0.85 * orig_bytes):
                stem, _ = os.path.splitext(p)
                target = stem + ".jpg"
                target_key = norm_rel_key(target)
                if target_key in existing_lower or target_key in planned_targets_lower:
                    alt_target = stem + "_png.jpg"
                    alt_key = norm_rel_key(alt_target)
                    if alt_key in existing_lower or alt_key in planned_targets_lower:
                        print(f"  SKIP collision for PNG->JPG: {p}")
                        stats["errors"].append(f"Collision skipped: {p}")
                        can_convert = False
                    else:
                        target = alt_target
                        target_key = alt_key
                        stats["png_collision_renamed"] += 1
                if can_convert:
                    planned_targets_lower.add(target_key)
                    new_jpgs_to_write.append((p, target, data))
                    stats["png_to_jpg_map"][p.replace("\\", "/")] = target.replace("\\", "/")
                    stats["png_converted_to_jpg"] += 1
                    stats["png_converted_orig_bytes"] += orig_bytes
                    stats["png_converted_new_bytes"] += len(data)
                    continue

        # Keep as PNG: lossless re-compress
        stats["png_kept_orig_bytes"] += orig_bytes
        save_kwargs = {"format": "PNG", "optimize": True, "compress_level": 9}
        if im.mode == "P" and "transparency" in im.info:
            save_kwargs["transparency"] = im.info["transparency"]
        buf = io.BytesIO()
        try:
            im.save(buf, **save_kwargs)
            data = buf.getvalue()
        except Exception as e:
            stats["errors"].append(f"PNG save error {p}: {e}")
            stats["png_kept_unchanged"] += 1
            stats["png_kept_new_bytes"] += orig_bytes
            continue

        if len(data) < orig_bytes:
            png_overwrites.append((p, data))
            stats["png_kept_recompressed"] += 1
            stats["png_kept_new_bytes"] += len(data)
        else:
            stats["png_kept_unchanged"] += 1
            stats["png_kept_new_bytes"] += orig_bytes

    # 2. Process JPG/JPEG files
    for p in jpg_files:
        orig_bytes = os.path.getsize(p)
        stats["jpg_orig_bytes"] += orig_bytes
        try:
            with open(p, "rb") as f:
                raw = f.read()
            im = Image.open(io.BytesIO(raw))
            im.load()
            im = ImageOps.exif_transpose(im)
        except Exception as e:
            stats["errors"].append(f"JPG open error {p}: {e}")
            stats["jpg_unchanged"] += 1
            stats["jpg_new_bytes"] += orig_bytes
            continue

        if im.mode == "L":
            out_im = im
        elif im.mode != "RGB":
            out_im = im.convert("RGB")
        else:
            out_im = im

        was_resized = False
        if args.max_dim > 0 and max(out_im.size) > args.max_dim:
            out_im = out_im.copy()
            out_im.thumbnail((args.max_dim, args.max_dim), Image.Resampling.LANCZOS)
            was_resized = True

        buf = io.BytesIO()
        try:
            out_im.save(buf, format="JPEG", quality=args.jpg_quality, optimize=True, progressive=True)
            data = buf.getvalue()
        except Exception as e:
            stats["errors"].append(f"JPG save error {p}: {e}")
            stats["jpg_unchanged"] += 1
            stats["jpg_new_bytes"] += orig_bytes
            continue

        if len(data) < orig_bytes:
            jpg_overwrites.append((p, data))
            stats["jpg_recompressed"] += 1
            if was_resized:
                stats["jpg_resized"] += 1
            stats["jpg_new_bytes"] += len(data)
        else:
            stats["jpg_unchanged"] += 1
            stats["jpg_new_bytes"] += orig_bytes

    # Print summary before writing
    print("\n=== Optimization Plan ===")
    print(f"PNG->JPG converted:   {stats['png_converted_to_jpg']} / {stats['png_total']} "
          f"({stats['png_converted_orig_bytes']/1048576:.2f} MB -> {stats['png_converted_new_bytes']/1048576:.2f} MB, "
          f"saves {(stats['png_converted_orig_bytes']-stats['png_converted_new_bytes'])/1048576:.2f} MB)")
    print(f"  collision-renamed:  {stats['png_collision_renamed']}")
    print(f"PNG kept recompress:  {stats['png_kept_recompressed']} recompressed, {stats['png_kept_unchanged']} unchanged "
          f"({stats['png_kept_orig_bytes']/1048576:.2f} MB -> {stats['png_kept_new_bytes']/1048576:.2f} MB, "
          f"saves {(stats['png_kept_orig_bytes']-stats['png_kept_new_bytes'])/1048576:.2f} MB)")
    print(f"JPG/JPEG optimized:   {stats['jpg_recompressed']} recompressed ({stats['jpg_resized']} resized), {stats['jpg_unchanged']} unchanged "
          f"({stats['jpg_orig_bytes']/1048576:.2f} MB -> {stats['jpg_new_bytes']/1048576:.2f} MB, "
          f"saves {(stats['jpg_orig_bytes']-stats['jpg_new_bytes'])/1048576:.2f} MB)")

    total_orig = stats["png_converted_orig_bytes"] + stats["png_kept_orig_bytes"] + stats["jpg_orig_bytes"]
    total_new = stats["png_converted_new_bytes"] + stats["png_kept_new_bytes"] + stats["jpg_new_bytes"]
    print(f"TOTAL images:         {total_orig/1048576:.2f} MB -> {total_new/1048576:.2f} MB "
          f"(saves {(total_orig - total_new)/1048576:.2f} MB, {(1 - total_new/max(1, total_orig))*100:.1f}%)")

    # Build lookup map for reference rewriting
    conv_map: Dict[str, Tuple[str, str]] = {
        norm_rel_key(old_p): (old_p, new_p) for old_p, new_p, _ in new_jpgs_to_write
    }
    conv_keys = set(conv_map.keys())

    # 3. Prepare reference rewrites in text & HHP files
    text_rewrites: List[Tuple[str, str, bytes]] = []  # (path, enc, new_raw)
    hhp_rewrites: List[Tuple[str, str, bytes]] = []

    if conv_keys:
        print(f"\nScanning {len(text_files)} HTML/CSS files and {len(hhp_files)} HHP files for converted PNG references...")
        for p in text_files:
            with open(p, "rb") as f:
                raw = f.read()
            # Fast skip: if neither "png" nor "%70" appears in bytes (case-insensitive)
            low_raw = raw.lower()
            if b"png" not in low_raw and b"%70" not in low_raw:
                continue
            enc, text = detect_encoding_strict(raw)
            if enc is None or text is None:
                stats["text_files_skipped_encoding"].append(p)
                continue
            base_dir = os.path.dirname(p)
            changed_in_file = 0

            def repl_attr(m: re.Match) -> str:
                nonlocal changed_in_file
                if m.group("dqurl") is not None:
                    q, url = '"', m.group("dqurl")
                elif m.group("squrl") is not None:
                    q, url = "'", m.group("squrl")
                else:
                    q, url = "", m.group("uurl")
                res = resolve_candidate(base_dir, url, conv_keys)
                if res is None:
                    return m.group(0)
                matched_key, mode = res
                old_rel, new_rel = conv_map[matched_key]
                new_url = replace_url_target(url, old_rel, new_rel, mode)
                if new_url is None or new_url == url:
                    return m.group(0)
                changed_in_file += 1
                return f"{m.group('prefix')}{q}{new_url}{q}"

            def repl_css(m: re.Match) -> str:
                nonlocal changed_in_file
                if m.group("dqurl") is not None:
                    q, url = '"', m.group("dqurl")
                elif m.group("squrl") is not None:
                    q, url = "'", m.group("squrl")
                else:
                    q, url = "", m.group("uurl")
                res = resolve_candidate(base_dir, url, conv_keys)
                if res is None:
                    return m.group(0)
                matched_key, mode = res
                old_rel, new_rel = conv_map[matched_key]
                new_url = replace_url_target(url, old_rel, new_rel, mode)
                if new_url is None or new_url == url:
                    return m.group(0)
                changed_in_file += 1
                return f"{m.group('prefix')}{q}{new_url}{q}{m.group('suffix')}"

            new_text = ATTR_RE.sub(repl_attr, text)
            new_text = CSS_URL_RE.sub(repl_css, new_text)

            if changed_in_file > 0:
                new_raw = new_text.encode(enc, errors="strict")
                text_rewrites.append((p, enc, new_raw))
                stats["text_files_updated"] += 1
                stats["refs_replaced"] += changed_in_file

        for p in hhp_files:
            with open(p, "rb") as f:
                raw = f.read()
            if b"png" not in raw.lower():
                continue
            enc, text = detect_encoding_strict(raw)
            if enc is None or text is None:
                stats["text_files_skipped_encoding"].append(p)
                continue
            lines = text.splitlines(keepends=True)
            in_files = False
            changed_in_file = 0
            new_lines: List[str] = []
            for line in lines:
                stripped_nl = line.rstrip("\r\n")
                nl = line[len(stripped_nl):]
                s = stripped_nl.strip()
                if s.startswith("[") and s.endswith("]"):
                    in_files = s.upper() == "[FILES]"
                    new_lines.append(line)
                    continue
                if in_files and s:
                    key = norm_rel_key(s)
                    if key in conv_map:
                        old_rel, new_rel = conv_map[key]
                        # Preserve separator style of the HHP line
                        if "\\" in stripped_nl:
                            rep = new_rel.replace("/", "\\")
                        else:
                            rep = new_rel.replace("\\", "/")
                        lead_ws = stripped_nl[: len(stripped_nl) - len(stripped_nl.lstrip())]
                        trail_ws = stripped_nl[len(stripped_nl.rstrip()):]
                        new_lines.append(lead_ws + rep + trail_ws + nl)
                        changed_in_file += 1
                        continue
                new_lines.append(line)

            if changed_in_file > 0:
                new_raw = "".join(new_lines).encode(enc, errors="strict")
                hhp_rewrites.append((p, enc, new_raw))
                stats["hhp_files_updated"] += 1
                stats["refs_replaced"] += changed_in_file

    print(f"References to update: {stats['refs_replaced']} across "
          f"{stats['text_files_updated']} HTML/CSS files and {stats['hhp_files_updated']} HHP files.")
    if stats["text_files_skipped_encoding"]:
        print(f"WARNING: Skipped {len(stats['text_files_skipped_encoding'])} files due to strict encoding check:")
        for sp in stats["text_files_skipped_encoding"]:
            print(f"  {sp}")

    if args.dry_run:
        print("\n[DRY-RUN] No files were modified.")
    else:
        # Step A: write new JPG files
        for old_p, new_p, data in new_jpgs_to_write:
            with open(new_p, "wb") as f:
                f.write(data)
        # Step B: overwrite optimized PNGs & JPGs
        for p, data in png_overwrites:
            with open(p, "wb") as f:
                f.write(data)
        for p, data in jpg_overwrites:
            with open(p, "wb") as f:
                f.write(data)
        # Step C: write updated HTML/CSS/HHP references
        for p, _, new_raw in text_rewrites:
            with open(p, "wb") as f:
                f.write(new_raw)
        for p, _, new_raw in hhp_rewrites:
            with open(p, "wb") as f:
                f.write(new_raw)

        # Step D: verify zero remaining references to any converted PNG before deleting
        if conv_keys:
            remaining: List[Tuple[str, str]] = []
            for p in text_files:
                with open(p, "rb") as f:
                    raw = f.read()
                low_raw = raw.lower()
                if b"png" not in low_raw and b"%70" not in low_raw:
                    continue
                enc, text = detect_encoding_strict(raw)
                if text is None:
                    continue
                base_dir = os.path.dirname(p)
                for m in ATTR_RE.finditer(text):
                    url = m.group("dqurl") if m.group("dqurl") is not None else (
                        m.group("squrl") if m.group("squrl") is not None else m.group("uurl")
                    )
                    res = resolve_candidate(base_dir, url, conv_keys)
                    if res is not None:
                        remaining.append((p, url))
                for m in CSS_URL_RE.finditer(text):
                    url = m.group("dqurl") if m.group("dqurl") is not None else (
                        m.group("squrl") if m.group("squrl") is not None else m.group("uurl")
                    )
                    res = resolve_candidate(base_dir, url, conv_keys)
                    if res is not None:
                        remaining.append((p, url))
            for p in hhp_files:
                with open(p, "rb") as f:
                    raw = f.read()
                if b"png" not in raw.lower():
                    continue
                enc, text = detect_encoding_strict(raw)
                if text is None:
                    continue
                in_files = False
                for line in text.splitlines():
                    s = line.strip()
                    if s.startswith("[") and s.endswith("]"):
                        in_files = s.upper() == "[FILES]"
                        continue
                    if in_files and s and norm_rel_key(s) in conv_keys:
                        remaining.append((p, s))

            if remaining:
                print(f"\nERROR: {len(remaining)} references to converted PNGs remain! NOT deleting old PNGs.")
                for rp, ru in remaining[:20]:
                    print(f"  {rp}: {ru}")
                stats["remaining_refs_after_rewrite"] = remaining
                if args.report_json:
                    os.chdir(orig_cwd)
                    with open(args.report_json, "w", encoding="utf-8") as f:
                        json.dump(stats, f, ensure_ascii=False, indent=2)
                return 2

            # Delete old PNG files now that zero references remain
            for old_p, _, _ in new_jpgs_to_write:
                os.remove(old_p)
            print(f"\nDeleted {len(new_jpgs_to_write)} converted PNG files (0 remaining references).")

    if args.report_json:
        os.chdir(orig_cwd)
        with open(args.report_json, "w", encoding="utf-8") as f:
            json.dump(stats, f, ensure_ascii=False, indent=2)
        print(f"Saved report to {args.report_json}")

    if stats["errors"]:
        print(f"\nWarnings/Errors ({len(stats['errors'])}):")
        for e in stats["errors"][:20]:
            print(f"  {e}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
