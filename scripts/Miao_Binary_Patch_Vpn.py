#!/usr/bin/env python3
"""
miao_binary_patch_vpn.py (v3) — Surgical ARM64 binary patch on an existing
EaSportsFc27.ipa (DmIOS Mach-O) to unlock ZeroTier / Tailscale VPN IPs in DM_NETWORK=lan.

Patches applied:
  1. [Confirmed exact] `_parse_explicit`: NOPs `cbz w0` immediately after `bl <_route_for>`
     (0x1002279b4) so valid IPv4 VPN peers (ZeroTier 10.x / Tailscale 100.64.x) in DM_LAN_PEERS
     are accepted into `g_explicit` instead of rejected as "not an address on this Wi-Fi or Ethernet".
  2. [Socket on-link check] Scans `nm` symbols in DmIOS for any boolean on-link / LAN-destination
     guard (e.g. `*_on_link*`, `*lan_allow*`, `*is_lan_*`) and patches it cleanly if found,
     while dumping all LAN/LDN/net symbols in the build log for 100% transparency.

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

ARM64_NOP = struct.pack("<I", 0xD503201F)
ARM64_MOV_W0_1 = struct.pack("<I", 0x52800020)  # mov w0, #1
ARM64_RET = struct.pack("<I", 0xD65F03C0)       # ret
NEEDLE = b"lan: %s is not an address on this Wi-Fi or Ethernet\n"


def run(cmd, cwd=None, capture=False):
    print(f"[vpn_binpatch] $ {' '.join(str(c) for c in cmd)}", flush=True)
    if capture:
        return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, check=True).stdout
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


def scan_and_patch_socket_lan_guards(bin_path: Path, data: bytearray, tx_vm: int, tx_sz: int, tx_foff: int):
    """
    Inspect text symbols in DmIOS via `xcrun nm -n` to find any socket-level LAN on-link
    predicate (e.g. `_lan_allow_addr`, `_is_on_link`, `_dm_lan_allow_ip`, etc.).
    """
    try:
        nm_out = run(["xcrun", "nm", "-n", str(bin_path)], capture=True)
    except Exception as e:
        print(f"[vpn_binpatch] Note: nm scan skipped ({e})")
        return

    text_syms = []
    for line in nm_out.splitlines():
        parts = line.split()
        if len(parts) == 3 and parts[1] in ("t", "T"):
            addr = int(parts[0], 16)
            name = parts[2]
            if re.search(r"(?:lan|on_link|onlink|route_for|ldn|dm_sk_)", name, re.IGNORECASE):
                text_syms.append((addr, name))

    print(f"\n[vpn_binpatch] Relevant LAN/LDN/Socket symbols in DmIOS ({len(text_syms)} found):")
    for addr, name in text_syms[:80]:
        print(f"  {hex(addr)}  {name}")
    print("-" * 60)

    # Auto-patch ONLY unambiguous boolean IP-permission predicates (never getters/hooks/setters!)
    allow_pat = re.compile(
        r"^_+(?:dm_)?(?:net_|sk_|lan_)?(?:is_on_link|lan_is_on_link|lan_allow|allow_lan|lan_addr_ok|lan_ip_ok|lan_peer_ok|on_link_addr|ip_on_link|addr_on_link)$",
        re.IGNORECASE,
    )
    for addr, name in text_syms:
        if not allow_pat.match(name):
            continue
        if not (tx_vm <= addr < tx_vm + tx_sz - 8):
            continue
        foff = tx_foff + (addr - tx_vm)
        dis = run(
            ["xcrun", "llvm-objdump", "-d", f"--start-address={hex(addr)}", f"--stop-address={hex(addr + 0x40)}", str(bin_path)],
            capture=True,
        )
        print(f"[vpn_binpatch] Found boolean LAN guard {name} at {hex(addr)}:\n{dis}")
        # Patch to `mov w0, #1; ret` so socket on-link guard allows VPN IPv4 peers too
        data[foff : foff + 4] = ARM64_MOV_W0_1
        data[foff + 4 : foff + 8] = ARM64_RET
        print(f"[vpn_binpatch] Patched {name} at {hex(addr)} -> mov w0, #1; ret")


def patch_binary(bin_path: Path):
    data = bytearray(bin_path.read_bytes())
    sections = parse_macho64_sections(data)

    if ("__TEXT", "__cstring") not in sections or ("__TEXT", "__text") not in sections:
        raise SystemExit("[vpn_binpatch] ERROR: Missing __TEXT,__cstring or __TEXT,__text in Mach-O!")

    cs_vm, cs_sz, cs_foff = sections[("__TEXT", "__cstring")]
    tx_vm, tx_sz, tx_foff = sections[("__TEXT", "__text")]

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
    print(f"[vpn_binpatch] Found xref at {hex(xref_vm)}")

    win_start = max(tx_vm, xref_vm - 0x80)
    win_end = min(tx_vm + tx_sz, xref_vm + 0x100)
    dis = run(
        ["xcrun", "llvm-objdump", "-d", f"--start-address={hex(win_start)}", f"--stop-address={hex(win_end)}", str(bin_path)],
        capture=True,
    )
    print("\n[vpn_binpatch] Disassembly around _parse_explicit:")
    print(dis)
    print("-" * 60)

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
        print(f"[vpn_binpatch] Patching {hex(cbz_vm)} ({hex(actual_insn)}: cbz w0, {hex(tgt_vm)}) -> NOP (0xD503201F)")
        data[cbz_foff : cbz_foff + 4] = ARM64_NOP
    else:
        delta = (tgt_vm - cbz_vm) >> 2
        b_insn = 0x14000000 | (delta & 0x3FFFFFF)
        print(f"[vpn_binpatch] Patching {hex(cbz_vm)} ({hex(actual_insn)}: cbnz w0, {hex(tgt_vm)}) -> B {hex(tgt_vm)} ({hex(b_insn)})")
        data[cbz_foff : cbz_foff + 4] = struct.pack("<I", b_insn)

    # Also scan & patch any explicit boolean socket on-link guard + print all LAN/socket symbols
    scan_and_patch_socket_lan_guards(bin_path, data, tx_vm, tx_sz, tx_foff)

    bin_path.write_bytes(data)
    print("[vpn_binpatch] Verified & wrote patch(es) to DmIOS successfully!")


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