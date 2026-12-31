#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Safely clean Word-exported HTML files in two reversible tiers without touching
visible layout, colors, borders, margins, indents, images, links, or feedback blocks.

Tier 1 (zero visual risk):
  - Remove <!--[if gte mso N]>...<![endif]--> XML metadata blocks
  - Remove <?xml:namespace ...?> processing instructions (fixes HHC3004 warnings)
  - Remove Word-only <meta name=ProgId/Generator/Originator> and File-List/themeData <link>
  - Strip Word namespace tags (<o:*>, <w:*>, <st1:*>, <uN:*>, and non-image <v:*>)
    keeping inner text and &nbsp; untouched so empty paragraphs never collapse
  - Strip lang=... attributes on non-<html> tags
  - Strip mso-* declarations from inline style attributes (drop empty style attrs)
  - Remove completely empty attribute-less <span></span> tags

Tier 2 (conservative layout-equivalent slimming):
  - Remove Word-only / no-op inline CSS properties (layout-grid-mode, text-autospace,
    text-justify, text-justify-trim, tab-interval, letter-spacing:0pt, word-spacing:0pt,
    text-transform:none, font-variant:normal)
  - Strip redundant Word trailing zeros on numeric units (10.5000pt -> 10.5pt, 0.0000pt -> 0pt)
  - Normalize declaration separators and drop empty style attributes
  - Unwrap attribute-less <span>content</span> tags
  - Merge directly adjacent <span> tags with identical attribute strings

Mandatory safety assertions on EVERY modified file:
  1. Strict lossless round-trip in original encoding (utf-8-sig / utf-8 / gb18030)
  2. Exact feedback footer block preserved byte-for-byte
  3. Exact list of <img> tags unchanged
  4. Exact list of <a href=...> values unchanged
  5. Visible plain text (with &nbsp; preserved) unchanged
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from collections import Counter
from typing import List, Tuple

SKIP_DIRS = {".git", "archive", "scripts", "HTMLCleaner"}
META_CHARSET_RE = re.compile(rb'charset\s*=\s*["\']?\s*([A-Za-z0-9_\-]+)', re.I)

FEEDBACK_RE = re.compile(
    r"<!-- DND3R-FEEDBACK-BEGIN -->.*?<!-- DND3R-FEEDBACK-END -->", re.S
)
FEEDBACK_TOKEN = "\x00__DND3R_FEEDBACK_PLACEHOLDER__\x00"

# Extract comments/style/script/tags cleanly
PLAIN_STRIP_RE = re.compile(
    r"<!--.*?-->|<style\b[^>]*>.*?</style>|<script\b[^>]*>.*?</script>|<[^>]+>",
    re.S | re.I,
)
WS_RE = re.compile(r"[ \t\r\n]+")

IMG_RE = re.compile(r"<img\b[^>]*>", re.I)
A_HREF_RE = re.compile(
    r"""<a\b[^>]*?\bhref\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))""",
    re.I,
)

# Tier 1 regexes
MSO_COND_XML_RE = re.compile(r"<!--\[if gte mso \d+\]>.*?<!\[endif\]-->", re.S | re.I)
XML_NS_PI_RE = re.compile(r"<\?xml:namespace[^>]*>", re.I)
WORD_META_RE = re.compile(
    r"""<meta\s+[^>]*\bname\s*=\s*["']?(?:ProgId|Generator|Originator)["']?[^>]*>"""
    r"""|<link\s+[^>]*\brel\s*=\s*["']?(?:File-List|Edit-Time-Data|themeData|colorSchemeMapping|OLE-Object-Data)["']?[^>]*>""",
    re.I,
)
# Safe namespace tags (excluding v:imagedata/v:shape just in case)
NS_TAG_RE = re.compile(r"</?(?:o|w|st1|u\d+):[a-zA-Z0-9_-]+(?:\s[^>]*)?>", re.I)
EMPTY_SPAN_RE = re.compile(r"<span></span>", re.I)

# Non-comment, non-style, non-script tag processor
SEGMENT_RE = re.compile(
    r"(<!--.*?-->|<style\b[^>]*>.*?</style>|<script\b[^>]*>.*?</script>|<[^>]+>)",
    re.S | re.I,
)

LANG_ATTR_RE = re.compile(
    r"""\s+lang\s*=\s*(?:"[^"]*"|'[^']*'|[^\s>]+)""", re.I
)
STYLE_ATTR_RE = re.compile(
    r"""(\s+style\s*=\s*)(?:"([^"]*)"|'([^']*)')""", re.I
)
EMPTY_STYLE_RE = re.compile(r"""\s+style\s*=\s*(?:""|'')""", re.I)

# Tier 2 regexes
NOOP_PROP_PREFIXES = (
    "layout-grid-mode",
    "text-autospace",
    "text-justify",
    "text-justify-trim",
    "tab-interval",
)
NUM_ZERO_UNIT_RE = re.compile(r"(\d+)\.0+(?=[a-z%]+(?:\s|$))", re.I)
NUM_TRAIL_ZERO_UNIT_RE = re.compile(r"(\d+\.\d*[1-9])0+(?=[a-z%]+(?:\s|$))", re.I)
ZERO_LEN_RE = re.compile(r"^(?:0+(?:\.0+)?(?:pt|px|cm|mm|em|in|pc|%)?)$", re.I)

UNWRAP_BARE_SPAN_RE = re.compile(
    r"<span>((?:(?!<span\b|</span\s*>).)*?)</span>", re.S | re.I
)
MERGE_ADJ_SPAN_RE = re.compile(
    r"<span(\s+[^>]+)>((?:(?!<span\b|</span\s*>).)*?)</span><span\1>((?:(?!<span\b|</span\s*>).)*?)</span>",
    re.S | re.I,
)

WORD_DETECT_BYTES = (b"mso-", b"<o:p", b"urn:schemas-microsoft-com", b"?xml:namespace")
TIER2_DETECT_BYTES = (
    b"layout-grid-mode",
    b"text-autospace",
    b"text-justify",
    b"letter-spacing: 0pt",
    b"text-transform: none",
    b"font-variant: normal",
    b"000pt",
    b"<span",
)


def read_strict(path: str) -> Tuple[str, str, bytes]:
    raw = open(path, "rb").read()
    if raw.startswith(b"\xef\xbb\xbf"):
        t = raw.decode("utf-8-sig", errors="strict")
        assert t.encode("utf-8-sig") == raw, f"Round-trip failed: {path}"
        return "utf-8-sig", t, raw
    m = META_CHARSET_RE.search(raw[:4096])
    decl = m.group(1).decode("ascii", errors="ignore").lower() if m else ""
    if decl in ("utf-8", "utf8"):
        try:
            t = raw.decode("utf-8", errors="strict")
            if t.encode("utf-8") == raw:
                return "utf-8", t, raw
        except UnicodeError:
            pass
    t = raw.decode("gb18030", errors="strict")
    assert t.encode("gb18030") == raw, f"Round-trip failed: {path}"
    return "gb18030", t, raw


def visible_plain_text(html: str) -> str:
    txt = PLAIN_STRIP_RE.sub("", html)
    return WS_RE.sub(" ", txt).strip()


def extract_hrefs(html: str) -> List[str]:
    out = []
    # Strip comments/style/script first so we only check real links
    stripped = re.sub(r"<!--.*?-->|<style\b[^>]*>.*?</style>|<script\b[^>]*>.*?</script>", "", html, flags=re.S | re.I)
    for m in A_HREF_RE.finditer(stripped):
        out.append(m.group(1) if m.group(1) is not None else (m.group(2) if m.group(2) is not None else m.group(3)))
    return out


def clean_style_value_tier1(val: str) -> str:
    parts = [p.strip() for p in val.split(";") if p.strip()]
    kept = []
    for p in parts:
        if ":" not in p:
            kept.append(p)
            continue
        k = p.split(":", 1)[0].strip().lower()
        if k.startswith("mso-"):
            continue
        kept.append(p)
    return "; ".join(kept)


def clean_style_value_tier2(val: str) -> str:
    parts = [p.strip() for p in val.split(";") if p.strip()]
    kept = []
    for p in parts:
        if ":" not in p:
            kept.append(p)
            continue
        k, v = p.split(":", 1)
        kl = k.strip().lower()
        vs = v.strip()
        vl = vs.lower()
        if kl.startswith("mso-"):
            continue
        if kl in NOOP_PROP_PREFIXES:
            continue
        if kl in ("letter-spacing", "word-spacing") and ZERO_LEN_RE.match(vl):
            continue
        if kl == "text-transform" and vl == "none":
            continue
        if kl == "font-variant" and vl == "normal":
            continue
        # Normalize bloated Word trailing zeros in units (e.g. 10.5000pt -> 10.5pt, 12.0000pt -> 12pt)
        vs_norm = NUM_TRAIL_ZERO_UNIT_RE.sub(r"\1", vs)
        vs_norm = NUM_ZERO_UNIT_RE.sub(r"\1", vs_norm)
        kept.append(f"{k.strip()}: {vs_norm}")
    return "; ".join(kept)


def process_tag(tag: str, tier: int) -> str:
    low = tag.lower()
    if low.startswith(("</", "<!", "<?", "<img", "<meta", "<link")):
        return tag
    is_html_tag = bool(re.match(r"<html[\s>]", low))
    if tier == 1:
        if not is_html_tag:
            tag = LANG_ATTR_RE.sub("", tag)
        if "mso-" in low:
            def repl_s1(m):
                prefix = m.group(1)
                q = '"' if m.group(2) is not None else "'"
                val = m.group(2) if m.group(2) is not None else m.group(3)
                new_val = clean_style_value_tier1(val)
                if not new_val:
                    return ""
                return f"{prefix}{q}{new_val}{q}"
            tag = STYLE_ATTR_RE.sub(repl_s1, tag)
        tag = EMPTY_STYLE_RE.sub("", tag)
    elif tier == 2:
        if "style" in low:
            def repl_s2(m):
                prefix = m.group(1)
                q = '"' if m.group(2) is not None else "'"
                val = m.group(2) if m.group(2) is not None else m.group(3)
                new_val = clean_style_value_tier2(val)
                if not new_val:
                    return ""
                return f"{prefix}{q}{new_val}{q}"
            tag = STYLE_ATTR_RE.sub(repl_s2, tag)
        tag = EMPTY_STYLE_RE.sub("", tag)
    return tag


def clean_html(text: str, tier: int) -> str:
    # Protect feedback footer byte-for-byte
    fb_match = FEEDBACK_RE.search(text)
    fb_orig = fb_match.group(0) if fb_match else None
    if fb_orig is not None:
        text = text[: fb_match.start()] + FEEDBACK_TOKEN + text[fb_match.end() :]

    if tier == 1:
        text = MSO_COND_XML_RE.sub("", text)
        text = XML_NS_PI_RE.sub("", text)
        text = WORD_META_RE.sub("", text)
        text = NS_TAG_RE.sub("", text)
        # Process individual tags (skipping comments/style/script blocks)
        parts = SEGMENT_RE.split(text)
        for i in range(1, len(parts), 2):
            seg = parts[i]
            if seg.startswith("<") and not seg.startswith(("<!--", "<?", "</")):
                seg_low = seg.lower()
                if not seg_low.startswith(("<style", "<script")):
                    parts[i] = process_tag(seg, tier=1)
        text = "".join(parts)
        for _ in range(5):
            new_t = EMPTY_SPAN_RE.sub("", text)
            if new_t == text:
                break
            text = new_t
    elif tier == 2:
        parts = SEGMENT_RE.split(text)
        for i in range(1, len(parts), 2):
            seg = parts[i]
            if seg.startswith("<") and not seg.startswith(("<!--", "<?", "</")):
                seg_low = seg.lower()
                if not seg_low.startswith(("<style", "<script")):
                    parts[i] = process_tag(seg, tier=2)
        text = "".join(parts)
        # Unwrap attribute-less <span>...</span> and merge adjacent identical <span>...</span>
        for _ in range(8):
            new_t = UNWRAP_BARE_SPAN_RE.sub(r"\1", text)
            if new_t == text:
                break
            text = new_t
        for _ in range(10):
            new_t = MERGE_ADJ_SPAN_RE.sub(r"<span\1>\2\3</span>", text)
            if new_t == text:
                break
            text = new_t

    if fb_orig is not None:
        assert text.count(FEEDBACK_TOKEN) == 1
        text = text.replace(FEEDBACK_TOKEN, fb_orig, 1)

    return text


def main() -> int:
    parser = argparse.ArgumentParser(description="Safe Word HTML cleaner (Tier 1 / Tier 2).")
    parser.add_argument("--tier", type=int, choices=(1, 2), required=True)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--only-word", action="store_true", help="For tier 2, still restrict to Word-like files.")
    args = parser.parse_args()

    stats = Counter()
    failures: List[Tuple[str, str]] = []

    for dp, dns, fns in os.walk("."):
        dns[:] = [d for d in dns if d not in SKIP_DIRS]
        for fn in sorted(fns):
            if os.path.splitext(fn)[1].lower() not in (".htm", ".html"):
                continue
            rel = os.path.relpath(os.path.join(dp, fn), ".").replace("\\", "/")
            raw = open(rel, "rb").read()
            low_raw = raw.lower()
            if args.tier == 1:
                if not any(tok in low_raw for tok in WORD_DETECT_BYTES):
                    continue
            else:
                if args.only_word and not any(tok in low_raw for tok in (b"mso-", b"msonormal", b"layout-grid-mode", b"text-autospace")):
                    continue
                if not any(tok in low_raw for tok in TIER2_DETECT_BYTES):
                    continue

            stats["scanned"] += 1
            enc, orig_text, orig_raw = read_strict(rel)
            orig_plain = visible_plain_text(orig_text)
            orig_imgs = IMG_RE.findall(re.sub(r"<!--.*?-->", "", orig_text, flags=re.S))
            orig_hrefs = extract_hrefs(orig_text)
            orig_fb = FEEDBACK_RE.search(orig_text)

            new_text = clean_html(orig_text, args.tier)
            if new_text == orig_text:
                continue

            # Mandatory invariants
            new_plain = visible_plain_text(new_text)
            if new_plain != orig_plain:
                failures.append((rel, f"plain-text mismatch (orig={len(orig_plain)} vs new={len(new_plain)})"))
                continue
            new_imgs = IMG_RE.findall(re.sub(r"<!--.*?-->", "", new_text, flags=re.S))
            if new_imgs != orig_imgs:
                failures.append((rel, f"<img> mismatch (orig={len(orig_imgs)} vs new={len(new_imgs)})"))
                continue
            new_hrefs = extract_hrefs(new_text)
            if new_hrefs != orig_hrefs:
                failures.append((rel, f"<a href> mismatch (orig={len(orig_hrefs)} vs new={len(new_hrefs)})"))
                continue
            if orig_fb:
                new_fb = FEEDBACK_RE.search(new_text)
                if not new_fb or new_fb.group(0) != orig_fb.group(0):
                    failures.append((rel, "feedback block altered"))
                    continue

            new_raw = new_text.encode(enc, errors="strict")
            stats["modified"] += 1
            stats["orig_bytes"] += len(orig_raw)
            stats["new_bytes"] += len(new_raw)
            if not args.dry_run:
                open(rel, "wb").write(new_raw)

    mode = "DRY-RUN" if args.dry_run else "APPLIED"
    saved = stats["orig_bytes"] - stats["new_bytes"]
    pct = (saved / max(1, stats["orig_bytes"])) * 100
    print(f"=== Tier {args.tier} ({mode}) ===")
    print(f"Scanned:  {stats['scanned']}")
    print(f"Modified: {stats['modified']}")
    print(f"Raw size (modified files): {stats['orig_bytes']/1048576:.2f} MB -> {stats['new_bytes']/1048576:.2f} MB (saved {saved/1048576:.2f} MB, {pct:.1f}%)")
    print(f"Invariant failures (skipped safely): {len(failures)}")
    for fp, reason in failures[:20]:
        print(f"  SKIP {fp}: {reason}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
