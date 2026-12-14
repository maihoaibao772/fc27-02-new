#!/usr/bin/env python3
"""
miao_inject_online.py — Fast (~2m) PlayOnline (Server MiaoVN) injector for EaSportsFc27.ipa.

1. Unpacks existing EaSportsFc27.ipa (works on both original IPA and EaSportsFc27_VPN.ipa).
2. Ensures the 7-layer ARM64 VPN/utun binary patches are present (auto-skips if already patched).
3. Compiles scripts/MiaoOnline.mm -> Payload/DmIOS.app/Frameworks/MiaoOnline.dylib (ARM64 iOS).
4. Safely injects LC_LOAD_DYLIB (@executable_path/Frameworks/MiaoOnline.dylib) into DmIOS Mach-O.
5. Re-signs MiaoOnline.dylib + DmIOS.app with entitlements and packs EaSportsFc27_PlayOnline.ipa.

Preserves 100% of main/sdk, 7,873 shaders, Glass UI, CustomTouch VN, PS5 Color/CAS,
Supabase Email Gate + 10-Min Trial, Vietnamese patch, romfs.id, and existing romfs.img.
"""

import argparse
import importlib.util
import plistlib
import shutil
import struct
import subprocess
import sys
from pathlib import Path

MH_MAGIC_64 = 0xFEEDFACF
LC_LOAD_DYLIB = 0x0000000C
LC_LOAD_WEAK_DYLIB = 0x80000018
LC_SEGMENT_64 = 0x00000019

DYLIB_INSTALL_NAME = "@executable_path/Frameworks/MiaoOnline.dylib"
# Marker from v8 22-insn utun scanner (movz w11, #0x7475; movk w11, #0x6e75, lsl #16)
V8_UTUN_MARKER = struct.pack("<2I", 0x528E8EAB, 0x72ADCEAB)


def run(cmd, cwd=None, capture=False):
    print(f"[miao_online] $ {' '.join(str(c) for c in cmd)}", flush=True)
    if capture:
        return subprocess.run(
            cmd,
            cwd=cwd,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            check=True,
        ).stdout
    subprocess.run(cmd, cwd=cwd, check=True)
    return ""


def find_app_dir(unpack_dir: Path) -> Path:
    apps = sorted((unpack_dir / "Payload").glob("*.app"))
    if not apps:
        raise SystemExit(f"[miao_online] ERROR: No .app found inside {unpack_dir}/Payload")
    return apps[0]


def ensure_vpn_utun_patches(bin_path: Path, script_dir: Path) -> None:
    raw = bin_path.read_bytes()
    if V8_UTUN_MARKER in raw:
        print("[miao_online] DmIOS already has v8 VPN/utun patches — keeping as-is.")
        return

    vpn_patcher = script_dir / "miao_binary_patch_vpn.py"
    if not vpn_patcher.is_file():
        raise SystemExit(
            "[miao_online] ERROR: Input IPA is unpatched and scripts/miao_binary_patch_vpn.py was not found! "
            "Either keep scripts/miao_binary_patch_vpn.py in scripts/ or set OLD_IPA_URL to EaSportsFc27_VPN.ipa."
        )

    print("[miao_online] Applying 7-layer VPN/utun ARM64 patches via miao_binary_patch_vpn.py...")
    spec = importlib.util.spec_from_file_location("miao_binary_patch_vpn", str(vpn_patcher))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.patch_binary(bin_path)
    print("[miao_online] 7-layer VPN/utun patches applied cleanly.")


def compile_miao_online_dylib(mm_src: Path, out_dylib: Path) -> None:
    if not mm_src.is_file():
        raise SystemExit(f"[miao_online] ERROR: Source file not found: {mm_src}")
    out_dylib.parent.mkdir(parents=True, exist_ok=True)
    run(
        [
            "xcrun",
            "-sdk",
            "iphoneos",
            "clang++",
            "-arch",
            "arm64",
            "-miphoneos-version-min=15.0",
            "-dynamiclib",
            "-fobjc-arc",
            "-O2",
            "-Wall",
            "-Wno-deprecated-declarations",
            "-framework",
            "UIKit",
            "-framework",
            "Foundation",
            "-framework",
            "QuartzCore",
            "-install_name",
            DYLIB_INSTALL_NAME,
            "-o",
            str(out_dylib),
            str(mm_src),
        ]
    )
    sz_kb = out_dylib.stat().st_size / 1024.0
    print(f"[miao_online] Compiled {out_dylib.name} ({sz_kb:.1f} KB)")


def inject_lc_load_dylib(macho_path: Path, install_name: str) -> None:
    data = bytearray(macho_path.read_bytes())
    magic = struct.unpack_from("<I", data, 0)[0]
    if magic != MH_MAGIC_64:
        raise SystemExit(f"[miao_online] ERROR: Expected 64-bit Mach-O (0xfeedfacf), got {hex(magic)}")

    ncmds, sizeofcmds = struct.unpack_from("<II", data, 16)
    off = 32
    min_sect_off = len(data)
    target_bytes = install_name.encode("utf-8")

    for _ in range(ncmds):
        cmd, cmdsize = struct.unpack_from("<II", data, off)
        if cmd in (LC_LOAD_DYLIB, LC_LOAD_WEAK_DYLIB):
            name_off = struct.unpack_from("<I", data, off + 8)[0]
            raw_name = bytes(data[off + name_off : off + cmdsize]).split(b"\x00", 1)[0]
            if raw_name == target_bytes:
                print(f"[miao_online] LC_LOAD_DYLIB already present: {install_name}")
                return
        elif cmd == LC_SEGMENT_64:
            nsects = struct.unpack_from("<I", data, off + 64)[0]
            sect_off = off + 72
            for _ in range(nsects):
                # section_64: offset is uint32 at +48
                s_foff = struct.unpack_from("<I", data, sect_off + 48)[0]
                if 0 < s_foff < min_sect_off:
                    min_sect_off = s_foff
                sect_off += 80
        off += cmdsize

    # Construct 8-byte aligned LC_LOAD_DYLIB command
    # struct dylib_command: cmd(4), cmdsize(4), name_offset(4), timestamp(4), current_version(4), compat_version(4) = 24 bytes
    name_with_nul = target_bytes + b"\x00"
    raw_len = 24 + len(name_with_nul)
    cmdsize = (raw_len + 7) & ~7
    pad = b"\x00" * (cmdsize - raw_len)

    dylib_cmd = (
        struct.pack("<6I", LC_LOAD_DYLIB, cmdsize, 24, 2, 0x00010000, 0x00010000)
        + name_with_nul
        + pad
    )

    insert_at = 32 + sizeofcmds
    if insert_at + cmdsize > min_sect_off:
        raise SystemExit(
            f"[miao_online] ERROR: Not enough Mach-O header padding "
            f"(need {insert_at + cmdsize}, first section starts at {min_sect_off})!"
        )

    existing_pad = data[insert_at : insert_at + cmdsize]
    if any(b != 0 for b in existing_pad):
        raise SystemExit(
            f"[miao_online] ERROR: Non-zero bytes found in Mach-O header padding at {hex(insert_at)}!"
        )

    data[insert_at : insert_at + cmdsize] = dylib_cmd
    struct.pack_into("<II", data, 16, ncmds + 1, sizeofcmds + cmdsize)

    macho_path.write_bytes(data)
    print(
        f"[miao_online] Injected LC_LOAD_DYLIB ({cmdsize}B at {hex(insert_at)}, "
        f"free padding left: {min_sect_off - (insert_at + cmdsize)}B): {install_name}"
    )


def main():
    ap = argparse.ArgumentParser(description="Inject PlayOnline (Server MiaoVN) dylib into EaSportsFc27.ipa")
    ap.add_argument("--old-ipa", required=True, help="Path to existing EaSportsFc27.ipa or EaSportsFc27_VPN.ipa")
    ap.add_argument("--out-ipa", required=True, help="Output IPA path")
    ap.add_argument("--mm-src", required=True, help="Path to MiaoOnline.mm")
    ap.add_argument("--entitlements", required=True, help="Path to iOS entitlements plist")
    ap.add_argument("--work-dir", required=True, help="Working directory")
    args = ap.parse_args()

    old_ipa = Path(args.old_ipa).resolve()
    out_ipa = Path(args.out_ipa).resolve()
    mm_src = Path(args.mm_src).resolve()
    entitlements = Path(args.entitlements).resolve()
    work_dir = Path(args.work_dir).resolve()
    script_dir = Path(__file__).resolve().parent

    unpack_dir = work_dir / "ipa_unpack"
    if unpack_dir.exists():
        shutil.rmtree(unpack_dir)
    unpack_dir.mkdir(parents=True, exist_ok=True)

    run(["unzip", "-qo", str(old_ipa), "-d", str(unpack_dir)])
    app_dir = find_app_dir(unpack_dir)

    with open(app_dir / "Info.plist", "rb") as f:
        info = plistlib.load(f)
    exec_name = info.get("CFBundleExecutable", "DmIOS")
    bin_path = app_dir / exec_name
    if not bin_path.is_file():
        raise SystemExit(f"[miao_online] ERROR: Executable not found: {bin_path}")

    print(f"[miao_online] Target app: {app_dir.name}, executable: {exec_name} ({bin_path.stat().st_size / 1048576:.2f} MB)")

    # 1. Ensure 7-layer VPN/utun ARM64 patches are present
    ensure_vpn_utun_patches(bin_path, script_dir)

    # 2. Compile MiaoOnline.mm -> Frameworks/MiaoOnline.dylib
    dylib_path = app_dir / "Frameworks" / "MiaoOnline.dylib"
    compile_miao_online_dylib(mm_src, dylib_path)

    # 3. Inject LC_LOAD_DYLIB into DmIOS
    inject_lc_load_dylib(bin_path, DYLIB_INSTALL_NAME)

    # 4. Verify with otool -L
    otool_out = run(["xcrun", "otool", "-L", str(bin_path)], capture=True)
    if DYLIB_INSTALL_NAME not in otool_out:
        raise SystemExit("[miao_online] ERROR: otool -L verification failed — MiaoOnline.dylib not listed!")
    print(f"[miao_online] Verified otool -L contains {DYLIB_INSTALL_NAME}")

    # 5. Re-sign dylib first, then app bundle
    run(["codesign", "--force", "--sign", "-", "--timestamp=none", str(dylib_path)])
    run(
        [
            "codesign",
            "--force",
            "--sign",
            "-",
            "--entitlements",
            str(entitlements),
            "--generate-entitlement-der",
            "--timestamp=none",
            str(app_dir),
        ]
    )

    # 6. Repack IPA
    out_ipa.parent.mkdir(parents=True, exist_ok=True)
    if out_ipa.exists():
        out_ipa.unlink()
    run(["zip", "-qry", str(out_ipa), "Payload"], cwd=str(unpack_dir))
    print(f"[miao_online] SUCCESS: {out_ipa} ({out_ipa.stat().st_size / 1048576:.1f} MB)")


if __name__ == "__main__":
    main()