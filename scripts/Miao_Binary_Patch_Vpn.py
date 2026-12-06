#!/usr/bin/env python3
"""
miao_binary_patch_vpn.py — Surgical 4-byte ARM64 binary patch on an existing
EaSportsFc27.ipa (DmIOS Mach-O) to unlock ZeroTier / Tailscale VPN IPs in DM_LAN_PEERS.

Why binary patch instead of recompiling DmIOS?
  In NX2Apple iOS single-game IPAs, the rewritten game binaries (main + sdk, ~238 MB)
  are statically linked inside Payload/DmIOS.app/DmIOS (242.5 MB). Rebuilding DmIOS
  from scratch requires the full 45-min NSP rewrite + shader pipeline.
  Patching the single `!route_for(a.s_addr)` rejection branch inside DmIOS takes ~5 seconds
  and preserves 100% of main/sdk, 7,873 shaders, Glass UI, CustomTouch VN, PS5 Color/CAS,
  Supabase Email Gate + 10-Min Trial, Vietnamese patch, romfs.id, and assets!

Target C code in dm/host/lan_discovery.m (verified from engine source):
    struct in_addr a;
    if (inet_pton(AF_INET, tok, &a) != 1 || !route_for(a.s_addr)) {
        if (!g_logged_peer) fprintf(stderr, "lan: %s is not an address on this Wi-Fi or Ethernet\\n", tok);
        g_logged_peer = 1;
        continue;
    }
"""

import argparse
import os
import plistlib
import re
import shutil
import struct
import subprocess
import sys
from pathlib import Path

ARM64_NOP = struct.pack("<I", 0xD503201F)
NEEDLE = b"lan: %s is not an address on this Wi-Fi or Ethernet\n"


def run(cmd, cwd=None, capture=False):
    print(f"[vpn_binpatch] $ {' '.join(str(c) for c in cmd)}", flush=True)
    if capture:
        return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, check=True).stdout
    subprocess.run(cmd, cwd=cwd, check=True)
    return ""


def parse_macho64_sections(data: bytes):
    """Parse 64-bit little-endian Mach-O header and return dict of (seg, sect) -> (vmaddr, size, fileoff)."""
    magic = struct.unpack_from("<I", data, 0)[0]
    if magic != 0xFEEDFACF:
        raise SystemExit(f"[vpn_binpatch] ERROR: Expected MH_MAGIC_64 (0xfeedfacf), got {hex(magic)}")
    ncmds = struct.unpack_from("<I", data, 16)[0]
    off = 32  # sizeof(mach_header_64)
    sections = {}
    for _ in range(ncmds):
        cmd, cmdsize = struct.unpack_from("<II", data, off)
        if cmd == 0x19:  # LC_SEGMENT_64
            nsects = struct.unpack_from("<I", data, off + 64)[0]
            sect_off = off + 72
            for _ in range(nsects):
                sectname = data[sect_off : sect_off + 16].split(b"\x00", 1)[0].decode("ascii", "ignore")
                segname = data[sect_off + 16 : sect_off + 32].split(b"\x00", 1)[0].decode("ascii", "ignore")
                addr, size, foff = struct.unpack_from("<QQI", data, sect_off + 32)
                sections[(segname, sectname)] = (addr, size, foff)
                sect_off += 80
        off += cmdsize
    return sections


def find_adrp_add_xrefs(data: bytes, text_vmaddr: int, text_size: int, text_foff: int, target_vmaddr: int):
    """
    Scan ARM64 __TEXT,__text for ADRP Xd, #page followed within 8 instructions by ADD Xd, Xd, #pageoff
    computing target_vmaddr. Returns list of (adrp_vmaddr, adrp_foff).
    """
    target_page = target_vmaddr & ~0xFFF
    target_pageoff = target_vmaddr & 0xFFF
    matches = []

    text_end = text_foff + text_size
    # Unpack in chunks for speed
    n_insns = text_size // 4
    insns = struct.unpack_from(f"<{n_insns}I", data, text_foff)

    for i, insn in enumerate(insns):
        # ADRP: (insn & 0x9F000000) == 0x90000000
        if (insn & 0x9F000000) != 0x90000000:
            continue
        immlo = (insn >> 29) & 0x3
        immhi = (insn >> 5) & 0x7FFFF
        imm = (immhi << 2) | immlo
        if imm & (1 << 20):
            imm -= 1 << 21
        pc = text_vmaddr + i * 4
        page = (pc & ~0xFFF) + (imm << 12)
        if page != target_page:
            continue
        rd = insn & 0x1F
        # Look ahead up to 8 instructions for ADD (immediate, 64-bit) with rn==rd and imm12==target_pageoff
        for j in range(i + 1, min(i + 9, n_insns)):
            ins2 = insns[j]
            # ADD Xd, Xn, #imm12 (no shift): (ins2 & 0xFFC00000) == 0x91000000
            if (ins2 & 0xFFC00000) == 0x91000000:
                rn = (ins2 >> 5) & 0x1F
                imm12 = (ins2 >> 10) & 0xFFF
                if rn == rd and imm12 == target_pageoff:
                    matches.append((pc, text_foff + i * 4))
                    break
    return matches


def decode_branch_target(pc: int, insn: int):
    """
    Decode conditional / CBZ / CBNZ / TBZ / TBNZ branch instructions.
    Returns (mnemonic, target_pc) or (None, None).
    """
    # CBZ / CBNZ (32-bit or 64-bit): (insn & 0x7E000000) == 0x34000000
    if (insn & 0x7E000000) == 0x34000000:
        op = (insn >> 24) & 1
        imm19 = (insn >> 5) & 0x7FFFF
        if imm19 & (1 << 18):
            imm19 -= 1 << 19
        mnem = "cbnz" if op else "cbz"
        return mnem, pc + (imm19 << 2)

    # B.cond: (insn & 0xFF000010) == 0x54000000
    if (insn & 0xFF000010) == 0x54000000:
        cond = insn & 0xF
        imm19 = (insn >> 5) & 0x7FFFF
        if imm19 & (1 << 18):
            imm19 -= 1 << 19
        conds = ["eq", "ne", "cs", "cc", "mi", "pl", "vs", "vc", "hi", "ls", "ge", "lt", "gt", "le", "al", "nv"]
        return f"b.{conds[cond]}", pc + (imm19 << 2)

    # TBZ / TBNZ: (insn & 0x7E000000) == 0x36000000
    if (insn & 0x7E000000) == 0x36000000:
        op = (insn >> 24) & 1
        imm14 = (insn >> 5) & 0x3FFF
        if imm14 & (1 << 13):
            imm14 -= 1 << 14
        mnem = "tbnz" if op else "tbz"
        return mnem, pc + (imm14 << 2)

    # B (unconditional): (insn & 0xFC000000) == 0x14000000
    if (insn & 0xFC000000) == 0x14000000:
        imm26 = insn & 0x3FFFFFF
        if imm26 & (1 << 25):
            imm26 -= 1 << 26
        return "b", pc + (imm26 << 2)

    # BL: (insn & 0xFC000000) == 0x94000000
    if (insn & 0xFC000000) == 0x94000000:
        imm26 = insn & 0x3FFFFFF
        if imm26 & (1 << 25):
            imm26 -= 1 << 26
        return "bl", pc + (imm26 << 2)

    return None, None


def disassemble_window(bin_path: Path, start_vm: int, end_vm: int):
    try:
        out = run(
            ["xcrun", "llvm-objdump", "-d", f"--start-address={hex(start_vm)}", f"--stop-address={hex(end_vm)}", str(bin_path)],
            capture=True,
        )
        return out
    except Exception:
        return ""


def patch_binary(bin_path: Path):
    data = bytearray(bin_path.read_bytes())
    sections = parse_macho64_sections(data)

    if ("__TEXT", "__cstring") not in sections or ("__TEXT", "__text") not in sections:
        raise SystemExit("[vpn_binpatch] ERROR: Missing __TEXT,__cstring or __TEXT,__text in Mach-O!")

    cs_vm, cs_sz, cs_foff = sections[("__TEXT", "__cstring")]
    tx_vm, tx_sz, tx_foff = sections[("__TEXT", "__text")]

    str_pos = data.find(NEEDLE, cs_foff, cs_foff + cs_sz)
    if str_pos == -1:
        # Try without trailing newline
        str_pos = data.find(NEEDLE.rstrip(b"\n"), cs_foff, cs_foff + cs_sz)
    if str_pos == -1:
        raise SystemExit("[vpn_binpatch] ERROR: Rejection string not found in __TEXT,__cstring!")

    str_vm = cs_vm + (str_pos - cs_foff)
    print(f"[vpn_binpatch] Found rejection string at file_off={hex(str_pos)} vmaddr={hex(str_vm)}")

    xrefs = find_adrp_add_xrefs(data, tx_vm, tx_sz, tx_foff, str_vm)
    if not xrefs:
        raise SystemExit("[vpn_binpatch] ERROR: No ADRP+ADD xref found to rejection string in __TEXT,__text!")

    print(f"[vpn_binpatch] Found {len(xrefs)} xref(s): {[hex(x[0]) for x in xrefs]}")
    xref_vm, xref_foff = xrefs[0]

    # Print disassembly window around the xref for full transparency in Codemagic logs
    dis = disassemble_window(bin_path, max(tx_vm, xref_vm - 0x120), min(tx_vm + tx_sz, xref_vm + 0x60))
    if dis:
        print("\n[vpn_binpatch] Disassembly around rejection site:")
        print(dis)
        print("-" * 60)

    # Strategy:
    # Look backwards up to 64 instructions (256 bytes) before xref_vm.
    # In `if (inet_pton(AF_INET, tok, &a) != 1 || !route_for(a.s_addr)) { if (!g_logged_peer) fprintf(...); ... }`:
    #   Case 1 (fall-through to reject, branch-over on success):
    #     BL inet_pton
    #     CMP W0, #1
    #     B.NE <reject_block>   (or falls into route_for if == 1)
    #     BL route_for
    #     CBNZ W0, <accept_block>  <-- if route_for != 0, jump PAST reject_block to accept_block!
    #     <reject_block> (where xref_vm lives!)
    #   Case 2 (jump-to-reject on failure):
    #     BL inet_pton
    #     CMP W0, #1
    #     B.NE <reject_block>
    #     BL route_for
    #     CBZ W0, <reject_block>   <-- if route_for == 0, jump TO reject_block!
    #
    # Let's inspect all branches in [xref_vm - 0x100, xref_vm] and also check if there's a `BL route_for`!

    win_start_foff = max(tx_foff, xref_foff - 0x100)
    win_insns = []
    for foff in range(win_start_foff, xref_foff, 4):
        pc = tx_vm + (foff - tx_foff)
        insn = struct.unpack_from("<I", data, foff)[0]
        mnem, tgt = decode_branch_target(pc, insn)
        win_insns.append((pc, foff, insn, mnem, tgt))

    # Look for the LAST BL before xref_vm that is NOT inside the reject block itself
    # Typically there are two BLs before the reject block:
    #   1) BL _inet_pton
    #   2) BL route_for  (immediately followed within 1-3 insns by CBZ/CBNZ W0)
    # Let's check for a `BL` followed within 1..3 instructions by `cbz` or `cbnz`!
    bl_route_for = None
    branch_after_route_for = None

    for idx in range(len(win_insns) - 1, -1, -1):
        pc, foff, insn, mnem, tgt = win_insns[idx]
        if mnem == "bl":
            # Check next 1..3 instructions for cbz / cbnz / b.eq / b.ne
            for k in range(idx + 1, min(idx + 4, len(win_insns))):
                pc2, foff2, insn2, mnem2, tgt2 = win_insns[k]
                if mnem2 in ("cbz", "cbnz"):
                    # Verify it tests W0 (rd == 0)
                    if (insn2 & 0x1F) == 0:
                        bl_route_for = (pc, foff, tgt)
                        branch_after_route_for = (pc2, foff2, insn2, mnem2, tgt2)
                        break
            if branch_after_route_for:
                break

    if branch_after_route_for:
        pc2, foff2, insn2, mnem2, tgt2 = branch_after_route_for
        print(f"[vpn_binpatch] Matched BL route_for at {hex(bl_route_for[0])} (target={hex(bl_route_for[2])})")
        print(f"[vpn_binpatch] Matched test branch at {hex(pc2)}: {mnem2} w0, {hex(tgt2)}")

        if mnem2 == "cbz":
            # CBZ W0, <reject_block> -> NOP it so route_for()==0 does NOT jump to reject!
            print(f"[vpn_binpatch] Patching {hex(pc2)} (cbz w0 -> reject) to NOP (0xD503201F)")
            data[foff2 : foff2 + 4] = ARM64_NOP
        elif mnem2 == "cbnz":
            # CBNZ W0, <accept_block> -> unconditional B <accept_block> so route_for()==0 ALWAYS jumps to accept!
            delta = (tgt2 - pc2) >> 2
            b_insn = 0x14000000 | (delta & 0x3FFFFFF)
            print(f"[vpn_binpatch] Patching {hex(pc2)} (cbnz w0 -> accept {hex(tgt2)}) to unconditional B ({hex(b_insn)})")
            data[foff2 : foff2 + 4] = struct.pack("<I", b_insn)

        bin_path.write_bytes(data)
        print("[vpn_binpatch] Binary patch applied successfully!")
        return

    # Fallback: If route_for() was INLINED, look for the closest `cbnz` jumping PAST xref_vm (into accept block)
    # or `cbz` jumping INTO [xref_vm - 0x20, xref_vm] (reject block), right before xref_vm.
    for pc2, foff2, insn2, mnem2, tgt2 in reversed(win_insns[-12:]):
        if mnem2 == "cbnz" and tgt2 > xref_vm + 8 and (tgt2 - xref_vm) < 0x100:
            delta = (tgt2 - pc2) >> 2
            b_insn = 0x14000000 | (delta & 0x3FFFFFF)
            print(f"[vpn_binpatch] Inlined fallback: patching {hex(pc2)} (cbnz -> accept {hex(tgt2)}) to unconditional B ({hex(b_insn)})")
            data[foff2 : foff2 + 4] = struct.pack("<I", b_insn)
            bin_path.write_bytes(data)
            print("[vpn_binpatch] Binary patch applied successfully (inlined fallback)!")
            return
        if mnem2 == "cbz" and abs(tgt2 - xref_vm) <= 0x24:
            print(f"[vpn_binpatch] Inlined fallback: patching {hex(pc2)} (cbz -> reject {hex(tgt2)}) to NOP")
            data[foff2 : foff2 + 4] = ARM64_NOP
            bin_path.write_bytes(data)
            print("[vpn_binpatch] Binary patch applied successfully (inlined fallback)!")
            return

    raise SystemExit(
        "[vpn_binpatch] ERROR: Could not safely identify the !route_for() branch instruction! "
        "Inspect the printed disassembly above."
    )


def main():
    ap = argparse.ArgumentParser(description="Surgical ARM64 binary patch for ZeroTier/VPN DM_LAN_PEERS on existing IPA")
    ap.add_argument("--old-ipa", required=True, help="Path to existing EaSportsFc27.ipa")
    ap.add_argument("--out-ipa", required=True, help="Path to output patched .ipa")
    ap.add_argument("--entitlements", required=True, help="Path to ios_entitlements.plist")
    ap.add_argument("--work-dir", required=True, help="Temporary working directory")
    args = ap.parse_args()

    old_ipa = Path(args.old_ipa).resolve()
    out_ipa = Path(args.out_ipa).resolve()
    entitlements = Path(args.entitlements).resolve()
    work_dir = Path(args.work_dir).resolve()

    unpack = work_dir / "ipa_unpack"
    if unpack.exists():
        shutil.rmtree(unpack)
    unpack.mkdir(parents=True)

    run(["unzip", "-qo", str(old_ipa), "-d", str(unpack)])
    apps = sorted((unpack / "Payload").glob("*.app"))
    if not apps:
        raise SystemExit("[vpn_binpatch] ERROR: No .app found inside Payload/")
    app_dir = apps[0]

    with open(app_dir / "Info.plist", "rb") as f:
        info = plistlib.load(f)
    exec_name = info.get("CFBundleExecutable", "DmIOS")
    bin_path = app_dir / exec_name
    print(f"[vpn_binpatch] Target binary: {bin_path} ({bin_path.stat().st_size / 1048576:.2f} MB)")

    patch_binary(bin_path)

    # Re-sign ad-hoc with full RAM entitlements (preserving 100% of Info.plist, shaders, romfs.id, Supabase, assets)
    run([
        "codesign", "--force", "--sign", "-",
        "--entitlements", str(entitlements),
        "--generate-entitlement-der",
        "--timestamp=none",
        str(app_dir),
    ])

    out_ipa.parent.mkdir(parents=True, exist_ok=True)
    if out_ipa.exists():
        out_ipa.unlink()
    run(["zip", "-qry", str(out_ipa), "Payload"], cwd=str(unpack))
    print(f"[vpn_binpatch] SUCCESS: {out_ipa} ({out_ipa.stat().st_size / 1048576:.1f} MB)")


if __name__ == "__main__":
    main()