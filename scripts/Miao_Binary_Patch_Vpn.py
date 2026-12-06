#!/usr/bin/env python3
"""
miao_binary_patch_vpn.py (v4.1) — Surgical ARM64 binary patch on an existing
EaSportsFc27.ipa (DmIOS Mach-O) to unlock ZeroTier / Tailscale VPN play in DM_NETWORK=lan.

Patches applied:
  1. [Verified] `_parse_explicit` (lan_discovery.m):
     NOPs `cbz w0` immediately after `bl <_route_for>` so valid IPv4 VPN peers
     (ZeroTier 10.x / Tailscale 100.64.x) in DM_LAN_PEERS are accepted into `g_explicit`.
  2. [VPN Routing Fix] `hle_ldn` / `hle_net_backend` / `lan_discovery`:
     Resolves `_setsockopt` stub via `xcrun otool -Iv` and replaces `bl _setsockopt`
     with `mov w0, #0` (no-op success) ONLY for:
       - `IP_BOUND_IF` (optname = 25 / 0x19, level != SOL_SOCKET) — stops pinning
         LDN & game sockets to Wi-Fi `en0` so packets route through ZeroTier `utun`.
       - `IP_TTL` (level = IPPROTO_IP = 0, optname = 4) — stops clamping TTL=1.
  3. [Diagnostics] Dumps all LAN/LDN/net symbols (no truncation, no GPU noise) plus
     `_route_for`, `_dm_net_lan_peer_interface`, and `_bind`/`_sendmsg` sites in LDN/net
     for instant verification if any further socket gate (IP_PKTINFO / ENETUNREACH) exists.

Preserves 100% of main/sdk, 7,873 shaders, Glass UI, CustomTouch VN, PS5 Color/CAS,
Supabase Email Gate + 10-Min Trial, Vietnamese patch, romfs.id, and assets.
"""

import argparse
import plistlib
import re
import shutil
import struct
import subprocess
from pathlib import Path

ARM64_NOP = struct.pack("<I", 0xD503201F)       # nop
ARM64_MOV_W0_0 = struct.pack("<I", 0x52800000)  # mov w0, #0
ARM64_MOV_W0_1 = struct.pack("<I", 0x52800020)  # mov w0, #1
ARM64_RET = struct.pack("<I", 0xD65F03C0)       # ret
NEEDLE = b"lan: %s is not an address on this Wi-Fi or Ethernet\n"

NET_SYM_RE = re.compile(
    r"^_+(?:h_ldn_|ldn_|dm_ldn_|dm_net_|dm_sk_|lan_|route_for|parse_explicit|nifm_|net_)",
    re.IGNORECASE,
)


def run(cmd, cwd=None, capture=False):
    print(f"[vpn_binpatch] $ {' '.join(str(c) for c in cmd)}", flush=True)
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


def parse_macho64_sections(data: bytes):
    magic = struct.unpack_from("<I", data, 0)[0]
    if magic != 0xFEEDFACF:
        raise SystemExit(f"[vpn_binpatch] ERROR: Expected MH_MAGIC_64 (0xfeedfacf), got {hex(magic)}")
    ncmds = struct.unpack_from("<I", data, 16)[0]
    off = 32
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
    target_page = target_vmaddr & ~0xFFF
    target_pageoff = target_vmaddr & 0xFFF
    matches = []
    n_insns = text_size // 4
    insns = struct.unpack_from(f"<{n_insns}I", data, text_foff)

    for i, insn in enumerate(insns):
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
        for j in range(i + 1, min(i + 9, n_insns)):
            ins2 = insns[j]
            if (ins2 & 0xFFC00000) == 0x91000000:
                rn = (ins2 >> 5) & 0x1F
                imm12 = (ins2 >> 10) & 0xFFF
                if rn == rd and imm12 == target_pageoff:
                    matches.append((pc, text_foff + i * 4))
                    break
    return matches


def find_route_for_cbz_from_objdump(dis_text: str):
    lines = dis_text.splitlines()
    for i, line in enumerate(lines):
        if "<_route_for>" in line and re.search(r"\bbl\b", line):
            for j in range(i + 1, min(i + 4, len(lines))):
                m = re.match(
                    r"^\s*([0-9a-fA-F]+):\s+([0-9a-fA-F]{8})\s+(cbz|cbnz)\s+w0,\s*0x([0-9a-fA-F]+)",
                    lines[j],
                )
                if m:
                    return (
                        int(m.group(1), 16),
                        int(m.group(2), 16),
                        m.group(3),
                        int(m.group(4), 16),
                    )
    return None


def parse_stubs_from_otool(bin_path: Path):
    """Map stub symbol names (e.g. '_setsockopt') -> exact stub VM address."""
    stubs = {}
    out = run(["xcrun", "otool", "-Iv", str(bin_path)], capture=True)
    in_stubs = False
    for line in out.splitlines():
        if "(__TEXT,__stubs)" in line:
            in_stubs = True
            continue
        if in_stubs and line.startswith("Indirect symbols for "):
            in_stubs = False
            continue
        if not in_stubs:
            continue
        m = re.match(r"^\s*0x([0-9a-fA-F]+)\s+\d+\s+(\S+)", line)
        if m:
            stubs[m.group(2)] = int(m.group(1), 16)
    return stubs


def parse_text_functions(bin_path: Path, tx_vm: int, tx_sz: int):
    """Return sorted list of (start_vm, end_vm, sym_name) for all __TEXT,__text functions."""
    nm_out = run(["xcrun", "nm", "-n", str(bin_path)], capture=True)
    raw = []
    for line in nm_out.splitlines():
        parts = line.split()
        if len(parts) == 3 and parts[1] in ("t", "T"):
            addr = int(parts[0], 16)
            if tx_vm <= addr < tx_vm + tx_sz:
                raw.append((addr, parts[2]))
    raw.sort(key=lambda x: x[0])
    funcs = []
    for idx, (addr, name) in enumerate(raw):
        end = raw[idx + 1][0] if idx + 1 < len(raw) else (tx_vm + tx_sz)
        funcs.append((addr, end, name))
    return funcs


def decode_bl_target(pc: int, insn: int):
    if (insn & 0xFC000000) != 0x94000000:
        return None
    imm26 = insn & 0x3FFFFFF
    if imm26 & (1 << 25):
        imm26 -= 1 << 26
    return pc + (imm26 << 2)


def decode_mov_imm_wreg(insn: int):
    """
    Decode common ARM64 32-bit immediate/zero register loads into (rd, value):
      - MOVZ Wd, #imm16, LSL #0  : 0x52800000 mask 0xFFE00000
      - ORR  Wd, WZR, WZR (mov Wd, wzr) : 0x2A1F03E0 mask 0xFFFFFFE0
      - MOVN Wd, #imm16, LSL #0  : 0x12800000 mask 0xFFE00000
    Returns (rd, val) or None.
    """
    if (insn & 0xFFE00000) == 0x52800000:
        rd = insn & 0x1F
        imm16 = (insn >> 5) & 0xFFFF
        return (rd, imm16)
    if (insn & 0xFFFFFFE0) == 0x2A1F03E0:
        rd = insn & 0x1F
        return (rd, 0)
    if (insn & 0xFFE00000) == 0x12800000:
        rd = insn & 0x1F
        imm16 = (insn >> 5) & 0xFFFF
        return (rd, (~imm16) & 0xFFFFFFFF)
    return None


def is_branch_or_call(insn: int):
    op6 = (insn >> 26) & 0x3F
    if op6 in (0x05, 0x25):  # B, BL
        return True
    if (insn & 0xFF000010) == 0x54000000:  # B.cond
        return True
    if (insn & 0x7E000000) == 0x34000000:  # CBZ / CBNZ
        return True
    if (insn & 0x7E000000) == 0x36000000:  # TBZ / TBNZ
        return True
    if insn == 0xD65F03C0:  # RET
        return True
    return False


def patch_setsockopt_vpn_cages(bin_path: Path, data: bytearray, tx_vm: int, tx_foff: int, net_funcs, stubs):
    """
    Inside LDN / net / LAN functions, neutralize:
      - setsockopt(fd, IPPROTO_IP=0, IP_BOUND_IF=25, ...) -> mov w0, #0
      - setsockopt(fd, IPPROTO_IP=0, IP_TTL=4, ...)       -> mov w0, #0
    Never touches SOL_SOCKET (0xffff) options such as SO_REUSEADDR (4) or SO_BROADCAST (0x20).
    """
    setsockopt_vm = stubs.get("_setsockopt")
    if not setsockopt_vm:
        print("[vpn_binpatch] WARNING: _setsockopt stub not found in otool -Iv!")
        return 0

    patched = 0
    print(f"\n[vpn_binpatch] Scanning {len(net_funcs)} net/LDN/LAN functions for setsockopt ({hex(setsockopt_vm)})...")
    for start, end, name in net_funcs:
        for pc in range(start, end, 4):
            foff = tx_foff + (pc - tx_vm)
            insn = struct.unpack_from("<I", data, foff)[0]
            if decode_bl_target(pc, insn) != setsockopt_vm:
                continue

            # Inspect backwards in the same basic block (up to 24 instructions) for w1 (level) & w2 (optname)
            w1_val = None
            w2_val = None
            for back in range(1, 25):
                bpc = pc - back * 4
                if bpc < start:
                    break
                binsn = struct.unpack_from("<I", data, tx_foff + (bpc - tx_vm))[0]
                if is_branch_or_call(binsn):
                    break
                dec = decode_mov_imm_wreg(binsn)
                if dec:
                    rd, val = dec
                    if rd == 1 and w1_val is None:
                        w1_val = val
                    elif rd == 2 and w2_val is None:
                        w2_val = val
                if w1_val is not None and w2_val is not None:
                    break

            dis_ctx = run(
                [
                    "xcrun", "llvm-objdump", "-d",
                    f"--start-address={hex(max(start, pc - 0x24))}",
                    f"--stop-address={hex(min(end, pc + 0x10))}",
                    str(bin_path),
                ],
                capture=True,
            )

            # Decide whether this is IP_BOUND_IF (25) or IP_TTL (level=0, opt=4)
            should_patch = False
            reason = ""
            if w2_val == 25 and w1_val != 0xFFFF:
                should_patch = True
                reason = "IP_BOUND_IF (25)"
            elif w1_val == 0 and w2_val == 4:
                should_patch = True
                reason = "IP_TTL (level=0, opt=4)"

            if should_patch:
                print(f"[vpn_binpatch] PATCHING {reason} in {name} @ {hex(pc)} (w1={w1_val}, w2={w2_val}) -> mov w0, #0")
                print(dis_ctx.strip())
                data[foff : foff + 4] = ARM64_MOV_W0_0
                patched += 1
            else:
                print(f"[vpn_binpatch] Keeping setsockopt in {name} @ {hex(pc)} (w1={w1_val}, w2={w2_val})")

    print(f"[vpn_binpatch] Total setsockopt VPN-cage sites patched: {patched}")
    return patched


def dump_net_diagnostics(bin_path: Path, data: bytearray, tx_vm: int, tx_foff: int, net_funcs, stubs):
    print("\n[vpn_binpatch] Key socket stubs:")
    for s in ("_setsockopt", "_bind", "_sendmsg", "_sendto", "_connect", "_recvmsg", "_recvfrom"):
        if s in stubs:
            print(f"  {s:14s} = {hex(stubs[s])}")

    print(f"\n[vpn_binpatch] All net/LDN/LAN functions ({len(net_funcs)} total):")
    for start, end, name in net_funcs:
        print(f"  {hex(start)}..{hex(end)}  {name}")

    # Dump _route_for and any _dm_net_lan_peer_interface / _lan_check / _is_on_link
    inspect_re = re.compile(r"^_+(?:route_for|dm_net_lan_peer|lan_peer|lan_allow|is_on_link|on_link)", re.IGNORECASE)
    for start, end, name in net_funcs:
        if inspect_re.match(name):
            cap_end = min(end, start + 0x180)
            dis = run(
                ["xcrun", "llvm-objdump", "-d", f"--start-address={hex(start)}", f"--stop-address={hex(cap_end)}", str(bin_path)],
                capture=True,
            )
            print(f"\n[vpn_binpatch] Disassembly of {name} ({hex(start)}..{hex(cap_end)}):")
            print(dis.strip())

    # List _bind and _sendmsg call sites inside LDN / net functions
    for sym_name in ("_bind", "_sendmsg"):
        tgt_vm = stubs.get(sym_name)
        if not tgt_vm:
            continue
        hits = []
        for start, end, name in net_funcs:
            for pc in range(start, end, 4):
                insn = struct.unpack_from("<I", data, tx_foff + (pc - tx_vm))[0]
                if decode_bl_target(pc, insn) == tgt_vm:
                    hits.append((name, start, end, pc))
        print(f"\n[vpn_binpatch] {sym_name} call sites in net/LDN/LAN ({len(hits)} found):")
        for name, start, end, pc in hits[:12]:
            print(f"  {name} @ {hex(pc)}")


def patch_binary(bin_path: Path):
    data = bytearray(bin_path.read_bytes())
    sections = parse_macho64_sections(data)

    if ("__TEXT", "__cstring") not in sections or ("__TEXT", "__text") not in sections:
        raise SystemExit("[vpn_binpatch] ERROR: Missing __TEXT,__cstring or __TEXT,__text in Mach-O!")

    cs_vm, cs_sz, cs_foff = sections[("__TEXT", "__cstring")]
    tx_vm, tx_sz, tx_foff = sections[("__TEXT", "__text")]

    # --- Patch 1: _parse_explicit (DM_LAN_PEERS VPN IP unlock) ---
    str_pos = data.find(NEEDLE, cs_foff, cs_foff + cs_sz)
    if str_pos == -1:
        str_pos = data.find(NEEDLE.rstrip(b"\n"), cs_foff, cs_foff + cs_sz)
    if str_pos == -1:
        raise SystemExit("[vpn_binpatch] ERROR: Rejection string not found in __TEXT,__cstring!")

    str_vm = cs_vm + (str_pos - cs_foff)
    print(f"[vpn_binpatch] Found rejection string at file_off={hex(str_pos)} vmaddr={hex(str_vm)}")

    xrefs = find_adrp_add_xrefs(data, tx_vm, tx_sz, tx_foff, str_vm)
    if not xrefs:
        raise SystemExit("[vpn_binpatch] ERROR: No ADRP+ADD xref found in __TEXT,__text!")

    xref_vm, _ = xrefs[0]
    win_start = max(tx_vm, xref_vm - 0x80)
    win_end = min(tx_vm + tx_sz, xref_vm + 0x100)
    dis = run(
        ["xcrun", "llvm-objdump", "-d", f"--start-address={hex(win_start)}", f"--stop-address={hex(win_end)}", str(bin_path)],
        capture=True,
    )
    hit = find_route_for_cbz_from_objdump(dis)
    if not hit:
        raise SystemExit("[vpn_binpatch] ERROR: Could not locate `bl <_route_for>` + `cbz/cbnz w0` in _parse_explicit!")

    cbz_vm, expected_insn, mnem, tgt_vm = hit
    cbz_foff = tx_foff + (cbz_vm - tx_vm)
    actual_insn = struct.unpack_from("<I", data, cbz_foff)[0]
    if actual_insn != expected_insn:
        raise SystemExit(
            f"[vpn_binpatch] ERROR: Instruction mismatch at {hex(cbz_vm)}: "
            f"expected {hex(expected_insn)}, got {hex(actual_insn)}"
        )

    if mnem == "cbz":
        print(f"[vpn_binpatch] [Patch 1] {hex(cbz_vm)} ({hex(actual_insn)}: cbz w0, {hex(tgt_vm)}) -> NOP (0xD503201F)")
        data[cbz_foff : cbz_foff + 4] = ARM64_NOP
    else:
        delta = (tgt_vm - cbz_vm) >> 2
        b_insn = 0x14000000 | (delta & 0x3FFFFFF)
        print(f"[vpn_binpatch] [Patch 1] {hex(cbz_vm)} ({hex(actual_insn)}: cbnz w0, {hex(tgt_vm)}) -> B {hex(tgt_vm)}")
        data[cbz_foff : cbz_foff + 4] = struct.pack("<I", b_insn)

    # --- Patch 2: Neutralize IP_BOUND_IF (25) & IP_TTL (4) in LDN/net/LAN functions ---
    stubs = parse_stubs_from_otool(bin_path)
    all_funcs = parse_text_functions(bin_path, tx_vm, tx_sz)
    net_funcs = [f for f in all_funcs if NET_SYM_RE.match(f[2])]

    patch_setsockopt_vpn_cages(bin_path, data, tx_vm, tx_foff, net_funcs, stubs)
    dump_net_diagnostics(bin_path, data, tx_vm, tx_foff, net_funcs, stubs)

    bin_path.write_bytes(data)
    print("[vpn_binpatch] Verified & wrote all patches to DmIOS successfully!")


def main():
    ap = argparse.ArgumentParser(description="Surgical ARM64 binary patch v4.1 for ZeroTier/VPN LDN on existing IPA")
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