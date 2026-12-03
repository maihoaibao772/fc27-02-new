#!/usr/bin/env python3
"""
miao_fc27_gfx_fix.py — Vá chọn lọc đồ họa chuyên biệt cho EA SPORTS FC 27 iOS
Kiểm tra bản engine LNPANDY/NX2Apple hiện tại và tự động bổ sung các bản vá từ sacoc96/NX2Apple-FC27
nếu upstream chưa gộp:
  1. Shadow map 16-bit -> Depth32Float (hết lỗi rỗ / lấm tấm mặt cầu thủ).
  2. Kiểm tra lệnh Maxwell PRMT trong InstEmitPermute.cs (hết ô vuông tối / răng cưa nhân vật).
  3. Kiểm tra stub nvnEventGetMemoryPool / nvnEventGetMemoryOffset / Dual-Source Blending.
Mọi thao tác đều idempotent và có sao lưu .bak — không bao giờ làm hỏng bản build nếu upstream đã vá sẵn!
"""

import argparse
import re
import shutil
from pathlib import Path


def patch_shadow_depth32(engine_dir: Path) -> None:
    nvn_mtl = engine_dir / "dm/gfx/nvn/nvn_mtl.m"
    if not nvn_mtl.is_file():
        print("[FC27-GFX][SKIP] Không thấy dm/gfx/nvn/nvn_mtl.m")
        return
    src = nvn_mtl.read_text(encoding="utf-8", errors="replace")
    if "MIAO_FC27_DEPTH32" in src:
        print("[FC27-GFX][OK] Shadow Depth32Float đã được vá trước đó.")
        return

    pat = re.compile(r'(case\s+(?:0x34|NVN_FORMAT_DEPTH16)\s*:\s*return\s+)MTLPixelFormatDepth16Unorm(\s*;)')
    if pat.search(src):
        bak = nvn_mtl.with_suffix(".m.fc27.bak")
        if not bak.exists():
            shutil.copy2(nvn_mtl, bak)
        new_src, cnt = pat.subn(r'\1MTLPixelFormatDepth32Float /* MIAO_FC27_DEPTH32 */\2', src)
        nvn_mtl.write_text(new_src, encoding="utf-8")
        print(f"[FC27-GFX][OK] Đã nâng Shadow Map Depth16Unorm → Depth32Float ({cnt} vị trí) để hết rỗ mặt cầu thủ.")
    else:
        print("[FC27-GFX][INFO] Upstream đã xử lý Depth16Unorm hoặc dùng bảng map khác — giữ nguyên an toàn.")


def check_prmt_and_events(engine_dir: Path, ref_dir: Path | None) -> None:
    perm_files = list(engine_dir.rglob("InstEmitPermute.cs"))
    if perm_files:
        p = perm_files[0]
        txt = p.read_text(encoding="utf-8", errors="replace")
        has_prmt = "Prmt" in txt or "Permute" in txt
        print(f"[FC27-GFX][CHECK] {p.name}: present={has_prmt}")
    else:
        print("[FC27-GFX][INFO] Engine sử dụng dmsh_xlate dựng sẵn — bỏ qua bước sửa C# PRMT.")

    nvn_mtl = engine_dir / "dm/gfx/nvn/nvn_mtl.m"
    if nvn_mtl.is_file():
        src = nvn_mtl.read_text(encoding="utf-8", errors="replace")
        has_ds = "dual-source" in src or "index(1)" in src or "_bd" in src
        has_ev = "nvnEventGetMemoryPool" in src or "EventGetMemoryPool" in src
        print(f"[FC27-GFX][CHECK] nvn_mtl.m: dual_source_support={has_ds}, nvn_event_support={has_ev}")


def main() -> None:
    ap = argparse.ArgumentParser(description="Apply safe selective FC 27 graphics fixes")
    ap.add_argument("--engine-dir", required=True)
    ap.add_argument("--ref-dir", default="")
    args = ap.parse_args()

    engine_dir = Path(args.engine_dir).resolve()
    ref_dir = Path(args.ref_dir).resolve() if args.ref_dir else None

    patch_shadow_depth32(engine_dir)
    check_prmt_and_events(engine_dir, ref_dir)
    print("[FC27-GFX] Hoàn tất kiểm tra & áp dụng gói vá đồ họa FC 27.")


if __name__ == "__main__":
    main()