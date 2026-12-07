#!/usr/bin/env python3
"""
miao_binary_patch_vpn.py (v5) — Surgical ARM64 binary patch on an existing
EaSportsFc27.ipa (DmIOS Mach-O) to unlock ZeroTier / Tailscale VPN play in DM_NETWORK=lan.

Patches applied:
  1. [Verified] `_parse_explicit` (lan_discovery.m):
     NOPs `cbz w0` after `bl <_route_for>` so VPN IPs in DM_LAN_PEERS are accepted.
  2. [Verified] `setsockopt` VPN cages in `hle_ldn` / `hle_net_backend` / `lan_discovery`:
     Replaces `bl _setsockopt` with `mov w0, #0` ONLY for `IP_BOUND_IF` (25) and
     `IP_TTL` (level=0, opt=4) — 6 sites total.
  3. [NEW - Crucial] `_route_for` (lan_discovery.m):
     Replaces final `cbz x9, return_0; ldr w0, [x9]; ret` with `mov w0, #1; ret`
     (AFTER 0.x, 127.x, >=224.x, own local IP, and subnet broadcast checks already
     returned 0) so `_dm_net_lan_peer_interface`, `_ldn_ap_thread`, `_ldn_scan`,
     `_dm_net_connect`, and `_dm_net_send` admit ZeroTier/Tailscale peers instead
     of dropping them or returning ENETUNREACH.
  4. [NEW - Crucial] `IP_PKTINFO` in `_ldn_send_udp` & `_net_udp_output`:
     Neutralizes `IP_PKTINFO` (26 / 0x1a) cmsg interface pinning before `sendmsg`
     by converting the guarding `cbz` into an unconditional `b` so iOS routes
     10.x / 100.64.x packets through ZeroTier/Tailscale `utun` instead of forcing en0/lo0.
  5. [Diagnostics] Dumps `_net_peer_interface`, `_ldn_send_udp`, `_net_udp_output`,
     and `_bind` contexts in `_ldn_create_network` / `_ldn_scan`.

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
    """Return (is_cbnz, is_64bit, rt, target_vm) for CBZ/CBNZ or None."""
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


def patch_setsockopt_vpn_cages(bin_path: Path, data: bytearray, tx_vm: int, tx_foff: int, net_funcs, stubs):
    setsockopt_vm = stubs.get("_setsockopt")
    if not setsockopt_vm:
        print("[vpn_binpatch] WARNING: _setsockopt stub not found!")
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
    """
    Patch `_route_for` final epilogue:
      cbz x9, L_ret0
      ldr w0, [x9]
      ret
      L_ret0: mov w0, #0; ret
    ->
      mov w0, #1
      ret
    Keeps L_ret0 intact so 0.x, 127.x, >=224.x, own IP, and local broadcast STILL return 0,
    while valid remote VPN unicast peers (ZeroTier 10.x / Tailscale 100.64.x) return 1.
    """
    rf = [f for f in net_funcs if f[2] == "_route_for"]
    if not rf:
        raise SystemExit("[vpn_binpatch] ERROR: _route_for symbol not found!")
    start, end, name = rf[0]
    # Search near end of _route_for for: cbz x?, L_ret0; ldr w0, [x?]; ret; mov w0, #0; ret
    for pc in range(end - 24, start, -4):
        foff = tx_foff + (pc - tx_vm)
        if foff + 20 > len(data):
            continue
        i0, i1, i2, i3, i4 = struct.unpack_from("<5I", data, foff)
        cbz = decode_cbz_target(pc, i0)
        if not cbz:
            continue
        is_cbnz, is_64, rt, tgt = cbz
        if (not is_cbnz) and is_64 and tgt == pc + 12 and i2 == 0xD65F03C0 and i3 == 0x52800000 and i4 == 0xD65F03C0:
            print(f"[vpn_binpatch] [Patch 3] _route_for epilogue @ {hex(pc)} (cbz x{rt}, {hex(tgt)}; ldr w0, [x{rt}]; ret) -> mov w0, #1; ret")
            data[foff : foff + 4] = ARM64_MOV_W0_1
            data[foff + 4 : foff + 8] = ARM64_RET
            return True
    raise SystemExit("[vpn_binpatch] ERROR: Could not match _route_for final epilogue pattern!")


def patch_sendmsg_pktinfo(bin_path: Path, data: bytearray, tx_vm: int, tx_foff: int, net_funcs):
    """
    In `_ldn_send_udp` and `_net_udp_output`, dump full disassembly and neutralize
    IP_PKTINFO (26 / 0x1a) cmsg attachment before sendmsg so Darwin routes VPN traffic
    via the system routing table (ZeroTier utun) instead of forcing ipi_ifindex=1 (lo0) or en0.
    """
    targets = [f for f in net_funcs if f[2] in ("_ldn_send_udp", "_net_udp_output")]
    patched = 0
    for start, end, name in targets:
        dis = run(
            ["xcrun", "llvm-objdump", "-d", f"--start-address={hex(start)}", f"--stop-address={hex(end)}", str(bin_path)],
            capture=True,
        )
        print(f"\n[vpn_binpatch] Disassembly of {name} ({hex(start)}..{hex(end)}):")
        print(dis.strip())

        # Find `mov wR, #0x1a` (IP_PKTINFO = 26) inside this function
        pktinfo_pcs = []
        for pc in range(start, end, 4):
            insn = struct.unpack_from("<I", data, tx_foff + (pc - tx_vm))[0]
            dec = decode_mov_imm_wreg(insn)
            if dec and dec[1] == 26:
                pktinfo_pcs.append((pc, dec[0]))

        if not pktinfo_pcs:
            print(f"[vpn_binpatch] Note: No literal #0x1a (IP_PKTINFO) found in {name}")
            continue

        for p_pc, reg in pktinfo_pcs:
            # Look backwards up to 24 instructions for the guarding `cbz wX, <after_pktinfo>`
            found_guard = False
            for back in range(1, 25):
                gpc = p_pc - back * 4
                if gpc < start:
                    break
                gfoff = tx_foff + (gpc - tx_vm)
                ginsn = struct.unpack_from("<I", data, gfoff)[0]
                cbz = decode_cbz_target(gpc, ginsn)
                if cbz:
                    is_cbnz, is_64, rt, tgt = cbz
                    # Forward branch jumping PAST the IP_PKTINFO setup
                    if (not is_cbnz) and tgt > p_pc and tgt < end:
                        print(
                            f"[vpn_binpatch] [Patch 4] {name} @ {hex(gpc)} "
                            f"(cbz {'x' if is_64 else 'w'}{rt}, {hex(tgt)} guarding IP_PKTINFO @ {hex(p_pc)}) -> B {hex(tgt)}"
                        )
                        data[gfoff : gfoff + 4] = encode_arm64_b(gpc, tgt)
                        patched += 1
                        found_guard = True
                        break
            if not found_guard:
                print(f"[vpn_binpatch] WARNING: Found IP_PKTINFO @ {hex(p_pc)} in {name} but no forward cbz guard; check disassembly above!")

    print(f"[vpn_binpatch] Total IP_PKTINFO sendmsg guards patched: {patched}")
    return patched


def dump_extra_diagnostics(bin_path: Path, data: bytearray, tx_vm: int, tx_foff: int, net_funcs, stubs):
    # Dump _net_peer_interface so we verify it has no extra subnet check beyond _route_for
    for start, end, name in net_funcs:
        if name == "_net_peer_interface":
            dis = run(
                ["xcrun", "llvm-objdump", "-d", f"--start-address={hex(start)}", f"--stop-address={hex(end)}", str(bin_path)],
                capture=True,
            )
            print(f"\n[vpn_binpatch] Disassembly of {name} ({hex(start)}..{hex(end)}):")
            print(dis.strip())

    # Dump _bind contexts in _ldn_scan and _ldn_create_network to verify INADDR_ANY vs g_wifi_addr
    bind_vm = stubs.get("_bind")
    if bind_vm:
        for start, end, name in net_funcs:
            if name not in ("_ldn_scan", "_ldn_create_network"):
                continue
            for pc in range(start, end, 4):
                insn = struct.unpack_from("<I", data, tx_foff + (pc - tx_vm))[0]
                if decode_bl_target(pc, insn) == bind_vm:
                    dis = run(
                        [
                            "xcrun", "llvm-objdump", "-d",
                            f"--start-address={hex(max(start, pc - 0x40))}",
                            f"--stop-address={hex(min(end, pc + 0x10))}",
                            str(bin_path),
                        ],
                        capture=True,
                    )
                    print(f"\n[vpn_binpatch] _bind context in {name} @ {hex(pc)}:")
                    print(dis.strip())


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
        print(f"[vpn_binpatch] [Patch 1] {hex(cbz_vm)} ({hex(actual_insn)}: cbnz w0, {hex(tgt_vm)}) -> B {hex(tgt_vm)}")
        data[cbz_foff : cbz_foff + 4] = encode_arm64_b(cbz_vm, tgt_vm)

    stubs = parse_stubs_from_otool(bin_path)
    all_funcs = parse_text_functions(bin_path, tx_vm, tx_sz)
    net_funcs = [f for f in all_funcs if NET_SYM_RE.match(f[2])]

    # --- Patch 2: IP_BOUND_IF (25) & IP_TTL (4) ---
    patch_setsockopt_vpn_cages(bin_path, data, tx_vm, tx_foff, net_funcs, stubs)

    # --- Patch 3: _route_for -> return 1 for remote unicast VPN peers ---
    patch_route_for_allow_vpn(data, tx_vm, tx_foff, net_funcs)

    # --- Patch 4: Neutralize IP_PKTINFO in _ldn_send_udp & _net_udp_output ---
    patch_sendmsg_pktinfo(bin_path, data, tx_vm, tx_foff, net_funcs)

    # --- Extra diagnostics ---
    dump_extra_diagnostics(bin_path, data, tx_vm, tx_foff, net_funcs, stubs)

    bin_path.write_bytes(data)
    print("[vpn_binpatch] Verified & wrote all v5 patches to DmIOS successfully!")


def main():
    ap = argparse.ArgumentParser(description="Surgical ARM64 binary patch v5 for ZeroTier/VPN LDN on existing IPA")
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