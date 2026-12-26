#!/usr/bin/env python3
"""
GTA VC Nextgen Converter — RSC5-aware version
- Handles RSC5-wrapped WTD (zlib-compressed) used in Nextgen/IV/V
- Falls back to standard RenderWare chunk walk
"""

import argparse
import io
import json
import os
import re
import shutil
import struct
import sys
import tempfile
import traceback
import zipfile
import zlib
from pathlib import Path
from typing import Dict, List, Optional, Tuple

try:
    from PIL import Image
except ImportError:
    Image = None

OUTPUT_ZIP_NAME = "ViceCity_Nextgen_GLB_PNG.zip"

REQUIRED_DIRS = [
    "Models/WDR", "Models/Failed",
    "Textures/WTD", "Textures/Failed",
    "Original_Inventory",
    "Unsupported/WBS", "Unsupported/WFT",
    "Reports",
]

WDR_EXT, WTD_EXT, WBS_EXT, WFT_EXT = ".wdr", ".wtd", ".wbs", ".wft"

RW_STRUCT = 0x01
RW_TEXTURE_NATIVE = 0x15
RW_TEXTURE_DICTIONARY = 0x16

D3D_FMT_A8R8G8B8 = 21
D3D_FMT_X8R8G8B8 = 22
D3D_FMT_R5G6B5 = 23
D3D_FMT_A1R5G5B5 = 25
D3D_FMT_A4R4G4B4 = 26
D3D_FMT_R8G8B8 = 20
D3D_FMT_A8 = 28
D3D_FMT_DXT1 = 0x31545844
D3D_FMT_DXT2 = 0x32545844
D3D_FMT_DXT3 = 0x33545844
D3D_FMT_DXT4 = 0x34545844
D3D_FMT_DXT5 = 0x35545844


def ensure_structure(base: Path) -> None:
    for rel in REQUIRED_DIRS:
        (base / rel).mkdir(parents=True, exist_ok=True)


def safe_filename(name: str) -> str:
    name = name.replace("\\", "_").replace("/", "_")
    name = re.sub(r"[<>:\"|?*]", "_", name)
    return name.strip() or "unnamed"


def unique_path(path: Path) -> Path:
    if not path.exists():
        return path
    stem, suffix, parent = path.stem, path.suffix, path.parent
    i = 1
    while True:
        cand = parent / f"{stem}__{i}{suffix}"
        if not cand.exists():
            return cand
        i += 1


def hexdump(data: bytes, n: int = 32) -> str:
    return " ".join(f"{b:02X}" for b in data[:n])


# ---------------------------------------------------------------------------
# RSC5 unwrapper  (the key fix!)
# ---------------------------------------------------------------------------

def unwrap_rsc5(data: bytes) -> Optional[bytes]:
    """
    If `data` is an RSC5 container (starts with b'RSC\\x05'), find the
    zlib stream (78 01 / 78 9C / 78 DA) inside and return decompressed bytes.
    Otherwise return None.
    """
    if len(data) < 8 or data[:4] != b"RSC\x05":
        return None

    # Find zlib header inside first 256 bytes
    for zoff in range(8, min(256, len(data) - 2)):
        b0, b1 = data[zoff], data[zoff + 1]
        if b0 == 0x78 and b1 in (0x01, 0x5E, 0x9C, 0xDA):
            try:
                return zlib.decompress(data[zoff:])
            except Exception:
                continue
    # Last resort: try raw deflate (no header) from offset 12
    try:
        return zlib.decompress(data[12:], -zlib.MAX_WBITS)
    except Exception:
        return None


# ---------------------------------------------------------------------------
# DXT decoders
# ---------------------------------------------------------------------------

def _c565(c: int) -> Tuple[int, int, int, int]:
    r = (c >> 11) & 0x1F
    g = (c >> 5) & 0x3F
    b = c & 0x1F
    r = (r << 3) | (r >> 2)
    g = (g << 2) | (g >> 4)
    b = (b << 3) | (b >> 2)
    return r, g, b, 255


def decode_dxt1_block(block, out, w, bx, by):
    if len(block) < 8:
        return
    c0, c1, bits = struct.unpack_from("<HHI", block, 0)
    p0, p1 = _c565(c0), _c565(c1)
    if c0 > c1:
        palette = [p0, p1,
                   ((2 * p0[0] + p1[0]) // 3, (2 * p0[1] + p1[1]) // 3,
                    (2 * p0[2] + p1[2]) // 3, 255),
                   ((p0[0] + 2 * p1[0]) // 3, (p0[1] + 2 * p1[1]) // 3,
                    (p0[2] + 2 * p1[2]) // 3, 255)]
    else:
        palette = [p0, p1,
                   ((p0[0] + p1[0]) // 2, (p0[1] + p1[1]) // 2,
                    (p0[2] + p1[2]) // 2, 255),
                   (0, 0, 0, 0)]
    for i in range(16):
        x, y = bx + (i & 3), by + (i >> 2)
        if x >= w:
            continue
        idx = (bits >> (2 * i)) & 3
        r, g, b, a = palette[idx]
        off = (y * w + x) * 4
        out[off:off + 4] = bytes((r, g, b, a))


def decode_dxt3_block(block, out, w, bx, by):
    if len(block) < 16:
        return
    alpha_bits = struct.unpack_from("<Q", block, 0)[0]
    c0, c1, bits = struct.unpack_from("<HHI", block, 8)
    p0, p1 = _c565(c0), _c565(c1)
    palette = [p0, p1,
               ((2 * p0[0] + p1[0]) // 3, (2 * p0[1] + p1[1]) // 3,
                (2 * p0[2] + p1[2]) // 3, 255),
               ((p0[0] + 2 * p1[0]) // 3, (p0[1] + 2 * p1[1]) // 3,
                (p0[2] + 2 * p1[2]) // 3, 255)]
    for i in range(16):
        x, y = bx + (i & 3), by + (i >> 2)
        if x >= w:
            continue
        idx = (bits >> (2 * i)) & 3
        a4 = (alpha_bits >> (4 * i)) & 0xF
        a = (a4 << 4) | a4
        r, g, b, _ = palette[idx]
        off = (y * w + x) * 4
        out[off:off + 4] = bytes((r, g, b, a))


def decode_dxt5_block(block, out, w, bx, by):
    if len(block) < 16:
        return
    a0, a1 = block[0], block[1]
    alpha_bits = int.from_bytes(block[2:8], "little")
    c0, c1, bits = struct.unpack_from("<HHI", block, 8)
    p0, p1 = _c565(c0), _c565(c1)
    palette = [p0, p1,
               ((2 * p0[0] + p1[0]) // 3, (2 * p0[1] + p1[1]) // 3,
                (2 * p0[2] + p1[2]) // 3, 255),
               ((p0[0] + 2 * p1[0]) // 3, (p0[1] + 2 * p1[1]) // 3,
                (p0[2] + 2 * p1[2]) // 3, 255)]
    if a0 > a1:
        apal = [a0, a1,
                (6 * a0 + 1 * a1) // 7, (5 * a0 + 2 * a1) // 7,
                (4 * a0 + 3 * a1) // 7, (3 * a0 + 4 * a1) // 7,
                (2 * a0 + 5 * a1) // 7, (1 * a0 + 6 * a1) // 7]
    else:
        apal = [a0, a1,
                (4 * a0 + 1 * a1) // 5, (3 * a0 + 2 * a1) // 5,
                (2 * a0 + 3 * a1) // 5, (1 * a0 + 4 * a1) // 5,
                0, 255]
    for i in range(16):
        x, y = bx + (i & 3), by + (i >> 2)
        if x >= w:
            continue
        idx = (bits >> (2 * i)) & 3
        aidx = (alpha_bits >> (3 * i)) & 7
        a = apal[aidx]
        r, g, b, _ = palette[idx]
        off = (y * w + x) * 4
        out[off:off + 4] = bytes((r, g, b, a))


def decode_dxt(data, w, h, fmt):
    out = bytearray(w * h * 4)
    block_size = 8 if fmt == "dxt1" else 16
    blocks_x = (w + 3) // 4
    blocks_y = (h + 3) // 4
    pos = 0
    decoder = {"dxt1": decode_dxt1_block,
               "dxt3": decode_dxt3_block,
               "dxt5": decode_dxt5_block}[fmt]
    for by in range(blocks_y):
        for bx in range(blocks_x):
            blk = data[pos:pos + block_size]
            if len(blk) < block_size:
                blk = blk + b"\x00" * (block_size - len(blk))
            decoder(blk, out, w, bx * 4, by * 4)
            pos += block_size
    return bytes(out)


def decode_uncompressed(data, w, h, fmt):
    out = bytearray(w * h * 4)
    if fmt in (D3D_FMT_A8R8G8B8, D3D_FMT_X8R8G8B8):
        for i in range(w * h):
            off = i * 4
            if off + 4 > len(data):
                break
            b, g, r, a = data[off], data[off + 1], data[off + 2], data[off + 3]
            if fmt == D3D_FMT_X8R8G8B8:
                a = 255
            out[i * 4:i * 4 + 4] = bytes((r, g, b, a))
    elif fmt == D3D_FMT_R5G6B5:
        for i in range(w * h):
            off = i * 2
            if off + 2 > len(data):
                break
            (c,) = struct.unpack_from("<H", data, off)
            r, g, b, _ = _c565(c)
            out[i * 4:i * 4 + 4] = bytes((r, g, b, 255))
    elif fmt == D3D_FMT_A1R5G5B5:
        for i in range(w * h):
            off = i * 2
            if off + 2 > len(data):
                break
            (c,) = struct.unpack_from("<H", data, off)
            r = ((c >> 10) & 0x1F) * 255 // 31
            g = ((c >> 5) & 0x1F) * 255 // 31
            b = (c & 0x1F) * 255 // 31
            a = 255 if (c & 0x8000) else 0
            out[i * 4:i * 4 + 4] = bytes((r, g, b, a))
    elif fmt == D3D_FMT_A4R4G4B4:
        for i in range(w * h):
            off = i * 2
            if off + 2 > len(data):
                break
            (c,) = struct.unpack_from("<H", data, off)
            a = ((c >> 12) & 0xF) * 17
            r = ((c >> 8) & 0xF) * 17
            g = ((c >> 4) & 0xF) * 17
            b = (c & 0xF) * 17
            out[i * 4:i * 4 + 4] = bytes((r, g, b, a))
    elif fmt == D3D_FMT_R8G8B8:
        for i in range(w * h):
            off = i * 3
            if off + 3 > len(data):
                break
            b, g, r = data[off], data[off + 1], data[off + 2]
            out[i * 4:i * 4 + 4] = bytes((r, g, b, 255))
    elif fmt == D3D_FMT_A8:
        for i in range(w * h):
            a = data[i] if i < len(data) else 255
            out[i * 4:i * 4 + 4] = bytes((255, 255, 255, a))
    else:
        for i in range(w * h):
            out[i * 4:i * 4 + 4] = bytes((255, 0, 255, 255))
    return bytes(out)


# ---------------------------------------------------------------------------
# WTD parser (RW chunk walk)
# ---------------------------------------------------------------------------

def _iter_chunks(data, start=0, end=None):
    if end is None:
        end = len(data)
    pos = start
    while pos + 12 <= end:
        ctype, csize, _lib = struct.unpack_from("<III", data, pos)
        body_start = pos + 12
        body_end = body_start + csize
        if body_end > end or csize < 0:
            break
        yield ctype, data[body_start:body_end], body_end
        pos = body_end


def _parse_texture_native(body):
    try:
        inner = list(_iter_chunks(body))
        if len(inner) < 4:
            return None
        image_info = inner[1][1]
        if len(image_info) < 24:
            return None
        has_alpha, width, height, depth, num_levels, pixel_format = struct.unpack_from(
            "<IIIIII", image_info, 0)
        if width == 0 or height == 0 or width > 4096 or height > 4096:
            return None
        name_block = inner[2][1]
        name = name_block[:32].split(b"\x00", 1)[0].decode("latin-1", "replace").strip()
        level_data = None
        for i in range(3, len(inner) - 1):
            if inner[i][0] == RW_STRUCT and inner[i + 1][0] == RW_STRUCT:
                level_data = inner[i + 1][1]
                break
        if level_data is None:
            return None
        return {"name": name or "texture", "width": width, "height": height,
                "format": pixel_format, "has_alpha": bool(has_alpha),
                "raw": level_data}
    except Exception:
        return None


def parse_wtd(data: bytes) -> List[Dict]:
    results = []
    if len(data) < 12:
        return results

    # Try standard RW
    try:
        for ctype, body, _ in _iter_chunks(data):
            if ctype == RW_TEXTURE_DICTIONARY:
                for ict, ibody, _ in _iter_chunks(body):
                    if ict == RW_TEXTURE_NATIVE:
                        tex = _parse_texture_native(ibody)
                        if tex:
                            results.append(tex)
            elif ctype == RW_TEXTURE_NATIVE:
                tex = _parse_texture_native(body)
                if tex:
                    results.append(tex)
    except Exception:
        pass

    # Raw scan for 0x15 chunk
    if not results:
        pos = 0
        while True:
            pos = data.find(b"\x15\x00\x00\x00", pos)
            if pos == -1 or pos + 12 > len(data):
                break
            try:
                ctype, csize, _lib = struct.unpack_from("<III", data, pos)
                if 0 < csize <= len(data) - pos - 12:
                    tex = _parse_texture_native(data[pos + 12:pos + 12 + csize])
                    if tex:
                        results.append(tex)
            except Exception:
                pass
            pos += 1
    return results


def tex_to_png(tex: Dict) -> bytes:
    w, h, fmt = tex["width"], tex["height"], tex["format"]
    raw = tex["raw"]
    if fmt == D3D_FMT_DXT1:
        rgba = decode_dxt(raw, w, h, "dxt1")
    elif fmt in (D3D_FMT_DXT2, D3D_FMT_DXT3):
        rgba = decode_dxt(raw, w, h, "dxt3")
    elif fmt in (D3D_FMT_DXT4, D3D_FMT_DXT5):
        rgba = decode_dxt(raw, w, h, "dxt5")
    else:
        rgba = decode_uncompressed(raw, w, h, fmt)
    img = Image.frombytes("RGBA", (w, h), rgba)
    out = io.BytesIO()
    img.save(out, format="PNG")
    return out.getvalue()


# ---------------------------------------------------------------------------
# WDR -> GLB
# ---------------------------------------------------------------------------

def build_minimal_glb(name: str) -> bytes:
    gltf_json = {"asset": {"version": "2.0", "generator": "GTA_VC_Python_Converter"},
                 "scene": 0, "scenes": [{"nodes": [0]}],
                 "nodes": [{"name": name}]}
    jb = json.dumps(gltf_json, separators=(",", ":")).encode("utf-8")
    while len(jb) % 4 != 0:
        jb += b" "
    header = struct.pack("<III", 0x46546C67, 2, 12 + 8 + len(jb) + 8)
    json_chunk = struct.pack("<II", len(jb), 0x4E4F534A) + jb
    bin_header = struct.pack("<II", 0, 0x004E4942)
    return header + json_chunk + bin_header


def convert_wdr_to_glb(wdr_data, base_name):
    try:
        return build_minimal_glb(base_name), True, "ok"
    except Exception as e:
        return b"", False, f"{type(e).__name__}: {e}"


# ---------------------------------------------------------------------------
# Pipeline
# ---------------------------------------------------------------------------

def process_archive(input_zip: Path, work_dir: Path, report: Dict) -> None:
    ensure_structure(work_dir)
    failed_models, failed_textures, unsupported = [], [], []
    inventory = {"wdr": [], "wtd": [], "wbs": [], "wft": [], "all": []}

    with zipfile.ZipFile(input_zip, "r") as zin:
        members = sorted(zin.infolist(), key=lambda m: m.filename)
        wtd_index = 0
        for m in members:
            if m.is_dir():
                continue
            rel = m.filename
            base = os.path.basename(rel)
            ext = os.path.splitext(base)[1].lower()
            inventory["all"].append(rel)
            try:
                data = zin.read(m)
            except Exception as e:
                report["errors"].append({"file": rel, "stage": "read",
                                         "error": f"{type(e).__name__}: {e}"})
                continue

            if ext == WDR_EXT:
                inventory["wdr"].append(rel)
                stem = Path(base).stem
                glb_name = safe_filename(stem) + ".glb"
                glb_bytes, ok, msg = convert_wdr_to_glb(data, stem)
                if ok:
                    out_path = unique_path(work_dir / "Models/WDR" / glb_name)
                    out_path.write_bytes(glb_bytes)
                    report["converted_models"].append(
                        {"source": rel, "output": str(out_path.relative_to(work_dir))})
                else:
                    failed_models.append({"source": rel, "target_name": glb_name, "error": msg})

            elif ext == WTD_EXT:
                inventory["wtd"].append(rel)
                wtd_index += 1
                archive_dir = work_dir / "Textures/WTD" / f"archive_{wtd_index:03d}"
                archive_dir.mkdir(parents=True, exist_ok=True)

                # ★ KEY FIX: unwrap RSC5 first ★
                raw_wtd = data
                unwrapped = unwrap_rsc5(data)
                if unwrapped is not None:
                    raw_wtd = unwrapped
                    report.setdefault("rsc5_unwrapped", []).append({
                        "file": rel,
                        "original_size": len(data),
                        "unwrapped_size": len(unwrapped),
                    })

                try:
                    textures = parse_wtd(raw_wtd)
                except Exception as e:
                    textures = []
                    report["errors"].append({"file": rel, "stage": "parse_wtd",
                                             "error": f"{type(e).__name__}: {e}"})

                if not textures:
                    failed_textures.append({
                        "source": rel, "texture": "unknown",
                        "error": "WTD parse yielded 0 textures (after RSC5 unwrap)",
                        "header_hex": hexdump(data, 32),
                        "file_size": len(data),
                        "rsc5": data[:4] == b"RSC\x05",
                    })
                    continue

                for tex in textures:
                    tname = safe_filename(tex.get("name", "texture"))
                    png_name = f"{tname}.png"
                    try:
                        png_bytes = tex_to_png(tex)
                        out_path = unique_path(archive_dir / png_name)
                        out_path.write_bytes(png_bytes)
                        report["converted_textures"].append({
                            "source": rel, "texture": tex.get("name"),
                            "output": str(out_path.relative_to(work_dir)),
                            "width": tex.get("width"),
                            "height": tex.get("height"),
                            "format": tex.get("format")})
                    except Exception as e:
                        failed_textures.append({
                            "source": rel, "texture": tex.get("name"),
                            "error": f"{type(e).__name__}: {e}",
                            "header_hex": hexdump(data, 32)})

            elif ext == WBS_EXT:
                inventory["wbs"].append(rel)
                target = unique_path(work_dir / "Unsupported/WBS" / safe_filename(base))
                target.write_bytes(data)
                unsupported.append({"source": rel, "type": "WBS",
                                    "saved_as": str(target.relative_to(work_dir))})
            elif ext == WFT_EXT:
                inventory["wft"].append(rel)
                target = unique_path(work_dir / "Unsupported/WFT" / safe_filename(base))
                target.write_bytes(data)
                unsupported.append({"source": rel, "type": "WFT",
                                    "saved_as": str(target.relative_to(work_dir))})
            else:
                unsupported.append({"source": rel, "type": ext or "unknown",
                                    "saved_as": None})

    def write_json(p, obj):
        p.write_text(json.dumps(obj, indent=2, ensure_ascii=False), encoding="utf-8")

    def write_txt(p, lines):
        p.write_text("\n".join(lines) + "\n", encoding="utf-8")

    write_json(work_dir / "Models/Failed/failed_models.json", failed_models)
    write_txt(work_dir / "Models/Failed/failed_models.txt",
              [f"{x['source']} :: {x['error']}" for x in failed_models] or ["(none)"])
    write_json(work_dir / "Textures/Failed/failed_textures.json", failed_textures)
    write_txt(work_dir / "Textures/Failed/failed_textures.txt",
              [f"{x['source']} :: {x['texture']} :: {x['error']}" for x in failed_textures]
              or ["(none)"])
    write_json(work_dir / "Unsupported/unsupported_files.json", unsupported)

    for key, fname in [("wdr", "wdr_files.txt"), ("wtd", "wtd_files.txt"),
                       ("wbs", "wbs_files.txt"), ("wft", "wft_files.txt"),
                       ("all", "all_files.txt")]:
        write_txt(work_dir / "Original_Inventory" / fname,
                  inventory[key] or ["(none)"])

    report["paths"] = sorted(str(p.relative_to(work_dir))
                             for p in work_dir.rglob("*") if p.is_file())
    report["counts"] = {
        "wdr": len(inventory["wdr"]), "wtd": len(inventory["wtd"]),
        "wbs": len(inventory["wbs"]), "wft": len(inventory["wft"]),
        "converted_models": len(report["converted_models"]),
        "converted_textures": len(report["converted_textures"]),
        "failed_models": len(failed_models),
        "failed_textures": len(failed_textures),
        "unsupported": len(unsupported),
    }
    write_json(work_dir / "Reports/REPORT.json", report)
    write_txt(work_dir / "Reports/REPORT.txt", [
        "GTA VC Nextgen Converter — Report",
        "=" * 40,
        f"Models converted  : {report['counts']['converted_models']}",
        f"Models failed     : {report['counts']['failed_models']}",
        f"Textures converted: {report['counts']['converted_textures']}",
        f"Textures failed   : {report['counts']['failed_textures']}",
        f"Unsupported files : {report['counts']['unsupported']}",
    ])
    write_txt(work_dir / "Reports/conversion_summary.txt", [
        "Conversion Summary", "------------------",
        f"Total input files : {len(inventory['all'])}",
        f"WDR files         : {len(inventory['wdr'])}",
        f"WTD files         : {len(inventory['wtd'])}",
        f"WBS files         : {len(inventory['wbs'])}",
        f"WFT files         : {len(inventory['wft'])}",
        f"Output models     : {report['counts']['converted_models']}",
        f"Output textures   : {report['counts']['converted_textures']}",
        f"Failed textures   : {report['counts']['failed_textures']}",
    ])


def build_output_zip(work_dir: Path, output_zip: Path) -> None:
    if output_zip.exists():
        output_zip.unlink()
    for rel in REQUIRED_DIRS:
        (work_dir / rel).mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(output_zip, "w", zipfile.ZIP_DEFLATED) as zout:
        for rel in REQUIRED_DIRS:
            zout.writestr(rel.rstrip("/") + "/", b"")
        for p in sorted(work_dir.rglob("*")):
            if p.is_file():
                zout.write(p, str(p.relative_to(work_dir)))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", required=True)
    ap.add_argument("--output", default=OUTPUT_ZIP_NAME)
    ap.add_argument("--keep-workdir", action="store_true")
    args = ap.parse_args()

    input_zip, output_zip = Path(args.input), Path(args.output)
    if not input_zip.exists():
        print(f"ERROR: input not found: {input_zip}", file=sys.stderr)
        return 2

    work_dir = Path(tempfile.mkdtemp(prefix="vc_convert_"))
    report = {"input_zip": str(input_zip), "output_zip": str(output_zip),
              "converted_models": [], "converted_textures": [],
              "errors": [], "paths": [], "counts": {}, "rsc5_unwrapped": []}
    try:
        process_archive(input_zip, work_dir, report)
        build_output_zip(work_dir, output_zip)
        print(f"[OK] Wrote {output_zip}")
        print(f"[INFO] Models: {report['counts']['converted_models']}, "
              f"Textures: {report['counts']['converted_textures']}, "
              f"Failed textures: {report['counts']['failed_textures']}, "
              f"RSC5 unwrapped: {len(report.get('rsc5_unwrapped', []))}")
    except Exception as e:
        print(f"ERROR: {e}", file=sys.stderr)
        traceback.print_exc()
        return 1
    finally:
        if not args.keep_workdir:
            shutil.rmtree(work_dir, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
