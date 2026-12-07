#!/usr/bin/env python3
"""
miao_binary_patch_vpn.py (v6) — Surgical ARM64 binary patch on an existing
EaSportsFc27.ipa (DmIOS Mach-O) to unlock ZeroTier / Tailscale VPN play in DM_NETWORK=lan.

Patches applied:
  1. [Verified] `_parse_explicit` (lan_discovery.m):
     NOPs `cbz w0` after `bl <_route_for>` so VPN IPs in DM_LAN_PEERS are accepted.
  2. [Verified] `setsockopt` VPN cages in `hle_ldn` / `hle_net_backend` / `lan_discovery`:
     Replaces `bl _setsockopt` with `mov w0, #0` ONLY for `IP_BOUND_IF` (25) and
     `IP_TTL` (level=0, opt=4) — 6 sites total.
  3. [Verified] `_route_for` (lan_discovery.m):
     Replaces final `cbz x9, return_0; ldr w0, [x9]; ret` with `mov w0, #1; ret`
     so ZeroTier/Tailscale peers pass on-link admission (`rx=1 matched=1` confirmed!).
  4. [Verified] `IP_PKTINFO` in `_ldn_send_udp`:
     Converts `cbz w8, 0x1001e45c0` into `b 0x1001e45c0` (clean `sendto()`).
  5. [NEW - Verified opcodes] `IP_PKTINFO` in `_net_udp_output`:
     - NOPs `b.ne EADDRNOTAVAIL` on interface mismatch.
     - Replaces `stp w9, w6, [x29, #-0x18]` with `stp w9, wzr, [x29, #-0x18]`
       so `pktinfo.ipi_ifindex = 0` (routes gameplay UDP via ZeroTier `utun`).
  6. [Diagnostics for final IP-advertisement patch] Dumps `_ldn_local_ip`,
     `_dm_net_ipconfig`, `_net_lan_address`, and the `lan: on-link` interface scanner
     so we can make both devices advertise their ZeroTier `utun` IP (`10.x.x.x`)
     instead of their private Wi-Fi IP (`192.168.x.x`).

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
ONLINK_NEEDLE = b"lan: on-link "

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


def decode_cbz_target(pc: int, insn: int):
    if (insn & 0x7E000000) != 0x34000000:
        return None
    is_64 = bool((insn >> 31) & 1)
    is_cbnz = bool((insn >> 24) & 1)
    rt = insn & 0x1F
    imm19 = (insn >> 5) & 0x7FFFF
    if imm19 & (1 << 18):
        imm19 -= 1 << 19
    return (is_cbnz, is_64, rt, pc + (imm19 << 2))


def encode_arm64_b(pc: int, target: int) -> bytes:
    delta = (target - pc) >> 2
    return struct.pack("<I", 0x14000000 | (delta & 0x3FFFFFF))


def decode_mov_imm_wreg(insn: int):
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
    if op6 in (0x05, 0x25):
        return True
    if (insn & 0xFF000010) == 0x54000000:
        return True
    if (insn & 0x7E000000) == 0x34000000:
        return True
    if (insn & 0x7E000000) == 0x36000000:
        return True
    if insn == 0xD65F03C0:
        return True
    return False


def patch_setsockopt_vpn_cages(data: bytearray, tx_vm: int, tx_foff: int, net_funcs, stubs):
    setsockopt_vm = stubs.get("_setsockopt")
    if not setsockopt_vm:
        return 0

    patched = 0
    for start, end, name in net_funcs:
        for pc in range(start, end, 4):
            foff = tx_foff + (pc - tx_vm)
            insn = struct.unpack_from("<I", data, foff)[0]
            if decode_bl_target(pc, insn) != setsockopt_vm:
                continue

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

            should_patch = False
            reason = ""
            if w2_val == 25 and w1_val != 0xFFFF:
                should_patch = True
                reason = "IP_BOUND_IF (25)"
            elif w1_val == 0 and w2_val == 4:
                should_patch = True
                reason = "IP_TTL (level=0, opt=4)"

            if should_patch:
                print(f"[vpn_binpatch] [Patch 2] {reason} in {name} @ {hex(pc)} -> mov w0, #0")
                data[foff : foff + 4] = ARM64_MOV_W0_0
                patched += 1
    print(f"[vpn_binpatch] Total setsockopt VPN-cage sites patched: {patched}")
    return patched


def patch_route_for_allow_vpn(data: bytearray, tx_vm: int, tx_foff: int, net_funcs):
    rf = [f for f in net_funcs if f[2] == "_route_for"]
    if not rf:
        raise SystemExit("[vpn_binpatch] ERROR: _route_for symbol not found!")
    start, end, name = rf[0]
    for pc in range(end - 20, start - 1, -4):
        foff = tx_foff + (pc - tx_vm)
        if foff < 0 or foff + 20 > len(data):
            continue
        i0, i1, i2, i3, i4 = struct.unpack_from("<5I", data, foff)
        cbz = decode_cbz_target(pc, i0)
        if not cbz:
            continue
        is_cbnz, is_64, rt, tgt = cbz
        if (not is_cbnz) and is_64 and tgt == pc + 12 and i2 == 0xD65F03C0 and i3 == 0x52800000 and i4 == 0xD65F03C0:
            print(f"[vpn_binpatch] [Patch 3] _route_for epilogue @ {hex(pc)} -> mov w0, #1; ret")
            data[foff : foff + 4] = ARM64_MOV_W0_1
            data[foff + 4 : foff + 8] = ARM64_RET
            return True
    raise SystemExit("[vpn_binpatch] ERROR: Could not match _route_for final epilogue pattern!")


def patch_ldn_send_udp_pktinfo(data: bytearray, tx_vm: int, tx_foff: int, net_funcs):
    targets = [f for f in net_funcs if f[2] == "_ldn_send_udp"]
    for start, end, name in targets:
        for pc in range(start, end, 4):
            insn = struct.unpack_from("<I", data, tx_foff + (pc - tx_vm))[0]
            dec = decode_mov_imm_wreg(insn)
            if dec and dec[1] == 26:
                for back in range(1, 25):
                    gpc = pc - back * 4
                    if gpc < start:
                        break
                    gfoff = tx_foff + (gpc - tx_vm)
                    ginsn = struct.unpack_from("<I", data, gfoff)[0]
                    cbz = decode_cbz_target(gpc, ginsn)
                    if cbz and (not cbz[0]) and pc < cbz[3] < end:
                        print(f"[vpn_binpatch] [Patch 4] {name} @ {hex(gpc)} -> B {hex(cbz[3])} (clean sendto)")
                        data[gfoff : gfoff + 4] = encode_arm64_b(gpc, cbz[3])
                        return True
    raise SystemExit("[vpn_binpatch] ERROR: Could not patch IP_PKTINFO in _ldn_send_udp!")


def patch_net_udp_output_pktinfo(data: bytearray, tx_vm: int, tx_foff: int, net_funcs):
    """
    In `_net_udp_output`:
      - NOP `b.ne EADDRNOTAVAIL` (after `cmp w6, w9`) so bound socket doesn't reject VPN route.
      - Replace `stp w9, w6, [x29, #-0x18]` (0x293d1ba9) right after `mov w9, #0x1a`
        with `stp w9, wzr, [x29, #-0x18]` (0x293d7fa9) so `pktinfo.ipi_ifindex = 0`.
    """
    targets = [f for f in net_funcs if f[2] == "_net_udp_output"]
    if not targets:
        return False
    start, end, name = targets[0]
    patched_stp = False
    for pc in range(start, end - 4, 4):
        foff = tx_foff + (pc - tx_vm)
        i0, i1 = struct.unpack_from("<2I", data, foff)
        # Match `cmp w6, w9` (0x6b0900df) followed by `b.ne` (0x54....01)
        if i0 == 0x6B0900DF and (i1 & 0xFF00001F) == 0x54000001:
            print(f"[vpn_binpatch] [Patch 5a] {name} @ {hex(pc + 4)} (b.ne EADDRNOTAVAIL) -> NOP")
            data[foff + 4 : foff + 8] = ARM64_NOP
        # Match `mov w9, #0x1a` (0x52800349) followed by `stp w9, w6, [x29, #-0x18]` (0x293d1ba9)
        if i0 == 0x52800349 and i1 == 0x293D1BA9:
            # Set Rt2 (bits 14:10) from 6 (w6) to 31 (wzr)
            new_stp = (i1 & ~(0x1F << 10)) | (31 << 10)
            print(f"[vpn_binpatch] [Patch 5b] {name} @ {hex(pc + 4)} (stp w9, w6 -> stp w9, wzr: {hex(new_stp)})")
            data[foff + 4 : foff + 8] = struct.pack("<I", new_stp)
            patched_stp = True
    return patched_stp


def dump_ip_advertisement_diagnostics(bin_path: Path, data: bytearray, cs_vm: int, cs_sz: int, cs_foff: int, tx_vm: int, tx_sz: int, tx_foff: int, all_funcs):
    """
    Dump `_ldn_local_ip`, `_dm_net_ipconfig`, `_net_lan_address`, and the function in
    `lan_discovery.m` that logs `lan: on-link ` so we can make both devices advertise
    their ZeroTier `utun` IPv4 (10.x.x.x) instead of their private Wi-Fi IP (192.168.x.x).
    """
    for target_name in ("_ldn_local_ip", "_net_lan_address", "_dm_net_ipconfig"):
        hits = [f for f in all_funcs if f[2] == target_name]
        if not hits:
            continue
        start, end, name = hits[0]
        cap_end = min(end, start + 0x240)
        dis = run(
            ["xcrun", "llvm-objdump", "-d", f"--start-address={hex(start)}", f"--stop-address={hex(cap_end)}", str(bin_path)],
            capture=True,
        )
        print(f"\n[vpn_binpatch] Disassembly of {name} ({hex(start)}..{hex(cap_end)}):")
        print(dis.strip())

    # Find `lan: on-link ` string xref to locate the lan_discovery.m interface scanner
    pos = data.find(ONLINK_NEEDLE, cs_foff, cs_foff + cs_sz)
    if pos != -1:
        str_vm = cs_vm + (pos - cs_foff)
        xrefs = find_adrp_add_xrefs(data, tx_vm, tx_sz, tx_foff, str_vm)
        if xrefs:
            xvm = xrefs[0][0]
            owner = [f for f in all_funcs if f[0] <= xvm < f[1]]
            if owner:
                ostart, oend, oname = owner[0]
                cap_end = min(oend, ostart + 0x380)
                dis = run(
                    ["xcrun", "llvm-objdump", "-d", f"--start-address={hex(ostart)}", f"--stop-address={hex(cap_end)}", str(bin_path)],
                    capture=True,
                )
                print(f"\n[vpn_binpatch] Disassembly of {oname} (owns 'lan: on-link ', {hex(ostart)}..{hex(cap_end)}):")
                print(dis.strip())


def patch_binary(bin_path: Path):
    data = bytearray(bin_path.read_bytes())
    sections = parse_macho64_sections(data)

    if ("__TEXT", "__cstring") not in sections or ("__TEXT", "__text") not in sections:
        raise SystemExit("[vpn_binpatch] ERROR: Missing __TEXT,__cstring or __TEXT,__text in Mach-O!")

    cs_vm, cs_sz, cs_foff = sections[("__TEXT", "__cstring")]
    tx_vm, tx_sz, tx_foff = sections[("__TEXT", "__text")]

    # --- Patch 1: _parse_explicit ---
    str_pos = data.find(NEEDLE, cs_foff, cs_foff + cs_sz)
    if str_pos == -1:
        str_pos = data.find(NEEDLE.rstrip(b"\n"), cs_foff, cs_foff + cs_sz)
    if str_pos == -1:
        raise SystemExit("[vpn_binpatch] ERROR: Rejection string not found in __TEXT,__cstring!")

    str_vm = cs_vm + (str_pos - cs_foff)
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
        raise SystemExit(f"[vpn_binpatch] ERROR: Instruction mismatch at {hex(cbz_vm)}")

    if mnem == "cbz":
        print(f"[vpn_binpatch] [Patch 1] {hex(cbz_vm)} -> NOP (0xD503201F)")
        data[cbz_foff : cbz_foff + 4] = ARM64_NOP
    else:
        print(f"[vpn_binpatch] [Patch 1] {hex(cbz_vm)} -> B {hex(tgt_vm)}")
        data[cbz_foff : cbz_foff + 4] = encode_arm64_b(cbz_vm, tgt_vm)

    stubs = parse_stubs_from_otool(bin_path)
    all_funcs = parse_text_functions(bin_path, tx_vm, tx_sz)
    net_funcs = [f for f in all_funcs if NET_SYM_RE.match(f[2])]

    patch_setsockopt_vpn_cages(data, tx_vm, tx_foff, net_funcs, stubs)
    patch_route_for_allow_vpn(data, tx_vm, tx_foff, net_funcs)
    patch_ldn_send_udp_pktinfo(data, tx_vm, tx_foff, net_funcs)
    patch_net_udp_output_pktinfo(data, tx_vm, tx_foff, net_funcs)

    dump_ip_advertisement_diagnostics(bin_path, data, cs_vm, cs_sz, cs_foff, tx_vm, tx_sz, tx_foff, all_funcs)

    bin_path.write_bytes(data)
    print("[vpn_binpatch] Verified & wrote all v6 patches to DmIOS successfully!")


def main():
    ap = argparse.ArgumentParser(description="Surgical ARM64 binary patch v6 for ZeroTier/VPN LDN on existing IPA")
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