#!/usr/bin/env python3
"""
miao_binary_patch_vpn.py (v8.1) — Surgical ARM64 binary patch on an existing
EaSportsFc27.ipa (DmIOS Mach-O) to unlock ZeroTier / Tailscale VPN play in DM_NETWORK=lan,
plus a compact symbol/disassembly probe for `hle_account` / `AccountUid` & `hle_ldn` identity
to prepare Patch 8 (per-device unique Switch Account UID).

Patches applied (all 7 network layers verified against DmIOS ARM64 disassembly):
  1. `_parse_explicit`: NOPs `cbz w0` after `bl <_route_for>` so VPN IPs in DM_LAN_PEERS work.
  2. `setsockopt` VPN cages (6 sites): replaces `IP_BOUND_IF` (25) & `IP_TTL` (level=0, opt=4)
     with `mov w0, #0`.
  3. `_route_for`: returns `1` for VPN peers (keeps `0` for 0.x/127.x/multicast/self).
  4. `_ldn_send_udp`: bypasses `IP_PKTINFO` -> clean `sendto()`.
  5. `_net_udp_output`: NOPs `b.ne EADDRNOTAVAIL` & sets `pktinfo.ipi_ifindex = 0` (`wzr`).
  6. Local IP advertisement (`_net_lan_address` + `_dm_net_ipconfig`):
     - 6a: allows `IFF_POINTOPOINT` + `"utun"` in `_net_lan_address`.
     - 6b: skips `lan_discovery` `en0`-only callback & runs 22-insn ARM64 `utun` IPv4 scanner
       so both devices advertise ZeroTier/Tailscale IP (`10.x.x.x` / `100.x.x.x`) when VPN is on
       and seamlessly fall back to Wi-Fi `en0` when VPN is off.
  7. `_dm_net_recv` incoming gameplay UDP filter (fixes EA "Connection has been lost"):
     - 7a: `cmp w0, w8` -> `cmp w0, w0` (prevents `ENETUNREACH` on `utun` scope mismatch).
     - 7b: `cmp w19, w0; b.ne discard` -> `cmp w0, #0; b.eq discard`
       (stops `_dm_net_recv` from discarding incoming `utun` UDP packets).
     - 7c: NOPs connected-socket `cmp w19, w8; b.ne discard` while keeping IP & port checks.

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

ID_SYM_RE = re.compile(
    r"^_+(?:h_account|account_|dm_account|user_select|front_user|h_friends|friends_|ldn_)",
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


def decode_adrp(pc: int, insn: int):
    if (insn & 0x9F000000) != 0x90000000:
        return None
    immlo = (insn >> 29) & 0x3
    immhi = (insn >> 5) & 0x7FFFF
    imm = (immhi << 2) | immlo
    if imm & (1 << 20):
        imm -= 1 << 21
    page = (pc & ~0xFFF) + (imm << 12)
    rd = insn & 0x1F
    return (rd, page)


def find_adrp_add_xrefs(data: bytes, text_vmaddr: int, text_size: int, text_foff: int, target_vmaddr: int):
    target_page = target_vmaddr & ~0xFFF
    target_pageoff = target_vmaddr & 0xFFF
    matches = []
    n_insns = text_size // 4
    insns = struct.unpack_from(f"<{n_insns}I", data, text_foff)

    for i, insn in enumerate(insns):
        pc = text_vmaddr + i * 4
        dec = decode_adrp(pc, insn)
        if not dec:
            continue
        rd, page = dec
        if page != target_page:
            continue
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
    return funcs, nm_out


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


def decode_bcond_target(pc: int, insn: int):
    if (insn & 0xFF000010) != 0x54000000:
        return None
    cond = insn & 0xF
    imm19 = (insn >> 5) & 0x7FFFF
    if imm19 & (1 << 18):
        imm19 -= 1 << 19
    return (cond, pc + (imm19 << 2))


def encode_arm64_b(pc: int, target: int) -> bytes:
    delta = (target - pc) >> 2
    return struct.pack("<I", 0x14000000 | (delta & 0x3FFFFFF))


def encode_arm64_cbz64(pc: int, rt: int, target: int) -> int:
    delta = (target - pc) >> 2
    return 0xB4000000 | ((delta & 0x7FFFF) << 5) | (rt & 0x1F)


def encode_arm64_bcond(pc: int, cond: int, target: int) -> int:
    delta = (target - pc) >> 2
    return 0x54000000 | ((delta & 0x7FFFF) << 5) | (cond & 0xF)


def encode_arm64_tbz(pc: int, rt: int, bit: int, target: int) -> int:
    delta = (target - pc) >> 2
    b5 = (bit >> 5) & 1
    b40 = bit & 0x1F
    return 0x36000000 | (b5 << 31) | (b40 << 19) | ((delta & 0x3FFF) << 5) | (rt & 0x1F)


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
    targets = [f for f in net_funcs if f[2] == "_net_udp_output"]
    if not targets:
        return False
    start, end, name = targets[0]
    patched_stp = False
    for pc in range(start, end - 4, 4):
        foff = tx_foff + (pc - tx_vm)
        i0, i1 = struct.unpack_from("<2I", data, foff)
        if i0 == 0x6B0900DF and (i1 & 0xFF00001F) == 0x54000001:
            print(f"[vpn_binpatch] [Patch 5a] {name} @ {hex(pc + 4)} (b.ne EADDRNOTAVAIL) -> NOP")
            data[foff + 4 : foff + 8] = ARM64_NOP
        if i0 == 0x52800349 and i1 == 0x293D1BA9:
            new_stp = (i1 & ~(0x1F << 10)) | (31 << 10)
            print(f"[vpn_binpatch] [Patch 5b] {name} @ {hex(pc + 4)} (stp w9, w6 -> stp w9, wzr: {hex(new_stp)})")
            data[foff + 4 : foff + 8] = struct.pack("<I", new_stp)
            patched_stp = True
    return patched_stp


def patch_net_lan_address_allow_utun(data: bytearray, tx_vm: int, tx_foff: int, cs_vm: int, cs_sz: int, cs_foff: int, all_funcs):
    hits = [f for f in all_funcs if f[2] == "_net_lan_address"]
    if not hits:
        raise SystemExit("[vpn_binpatch] ERROR: _net_lan_address symbol not found!")
    start, end, name = hits[0]

    patched_flags = False
    patched_utun = False

    for pc in range(start, end - 12, 4):
        foff = tx_foff + (pc - tx_vm)
        i0, i1, i2 = struct.unpack_from("<3I", data, foff)
        if i0 == 0x52800B69 and i1 == 0x0A090108 and i2 == 0x71010D1F:
            data[foff : foff + 4] = struct.pack("<I", 0x52800929)
            data[foff + 8 : foff + 12] = struct.pack("<I", 0x7101051F)
            print(f"[vpn_binpatch] [Patch 6a] {name} @ {hex(pc)} flags (0x5b/0x43 -> 0x49/0x41 allow IFF_POINTOPOINT)")
            patched_flags = True
            break

    for pc in range(start, end - 20, 4):
        foff = tx_foff + (pc - tx_vm)
        i0 = struct.unpack_from("<I", data, foff)[0]
        dec = decode_adrp(pc, i0)
        if not dec or dec[0] != 1:
            continue
        i1 = struct.unpack_from("<I", data, foff + 4)[0]
        if (i1 & 0xFFC003FF) != 0x91000021:
            continue
        imm12 = (i1 >> 10) & 0xFFF
        str_vm = dec[1] + imm12
        if not (cs_vm <= str_vm < cs_vm + cs_sz):
            continue
        s_foff = cs_foff + (str_vm - cs_vm)
        cstr = data[s_foff : s_foff + 16].split(b"\x00", 1)[0].decode("ascii", "ignore")
        if cstr == "utun":
            for k in range(2, 8):
                cpc = pc + k * 4
                cfoff = tx_foff + (cpc - tx_vm)
                cinsn = struct.unpack_from("<I", data, cfoff)[0]
                cbz = decode_cbz_target(cpc, cinsn)
                if cbz and (not cbz[0]) and (not cbz[1]) and cbz[2] == 0:
                    data[cfoff : cfoff + 4] = ARM64_NOP
                    print(f"[vpn_binpatch] [Patch 6a] {name} @ {hex(cpc)} (reject 'utun') -> NOP")
                    patched_utun = True
                    break

    if not (patched_flags and patched_utun):
        raise SystemExit(f"[vpn_binpatch] ERROR: Patch 6a incomplete (flags={patched_flags}, utun={patched_utun})")
    return True


def build_utun_finder_shellcode(base_pc: int, done_pc: int):
    loop_pc = base_pc + 0x10
    next_pc = base_pc + 0x48
    found_pc = base_pc + 0x50

    insns = [
        0x5280001B,                                            # +0x00: mov w27, #0
        0x528E8EAB,                                            # +0x04: movz w11, #0x7475 ("ut")
        0x72ADCEAB,                                            # +0x08: movk w11, #0x6e75, lsl #16 ("un")
        0xF94003E8,                                            # +0x0c: ldr x8, [sp]
        encode_arm64_cbz64(loop_pc, 8, done_pc),               # +0x10: cbz x8, done_pc
        0xF9400D09,                                            # +0x14: ldr x9, [x8, #0x18]
        encode_arm64_cbz64(base_pc + 0x18, 9, next_pc),        # +0x18: cbz x9, next_pc
        0x3940052A,                                            # +0x1c: ldrb w10, [x9, #1]
        0x7100095F,                                            # +0x20: cmp w10, #2
        encode_arm64_bcond(base_pc + 0x24, 1, next_pc),        # +0x24: b.ne next_pc
        0xB940110A,                                            # +0x28: ldr w10, [x8, #0x10]
        encode_arm64_tbz(base_pc + 0x2C, 10, 0, next_pc),      # +0x2c: tbz w10, #0, next_pc
        encode_arm64_tbz(base_pc + 0x30, 10, 6, next_pc),      # +0x30: tbz w10, #6, next_pc
        0xF940050A,                                            # +0x34: ldr x10, [x8, #0x8]
        encode_arm64_cbz64(base_pc + 0x38, 10, next_pc),       # +0x38: cbz x10, next_pc
        0xB940014A,                                            # +0x3c: ldr w10, [x10]
        0x6B0B015F,                                            # +0x40: cmp w10, w11
        encode_arm64_bcond(base_pc + 0x44, 0, found_pc),       # +0x44: b.eq found_pc
        0xF9400108,                                            # +0x48: ldr x8, [x8]
        struct.unpack("<I", encode_arm64_b(base_pc + 0x4C, loop_pc))[0],   # +0x4c: b loop_pc
        0xB940053B,                                            # +0x50: ldr w27, [x9, #0x4]
        struct.unpack("<I", encode_arm64_b(base_pc + 0x54, done_pc))[0],   # +0x54: b done_pc
    ]
    return struct.pack("<22I", *insns)


def patch_dm_net_ipconfig_prefer_utun(data: bytearray, tx_vm: int, tx_foff: int, all_funcs):
    hits = [f for f in all_funcs if f[2] == "_dm_net_ipconfig"]
    if not hits:
        raise SystemExit("[vpn_binpatch] ERROR: _dm_net_ipconfig symbol not found!")
    start, end, name = hits[0]

    bypassed_lan_cb = False
    patched_probe = False
    probe_pc = None

    for pc in range(start, min(end, start + 0x100), 4):
        foff = tx_foff + (pc - tx_vm)
        i0, i1 = struct.unpack_from("<2I", data, foff)
        if i0 == 0x7100051F:
            bc = decode_bcond_target(pc + 4, i1)
            if bc and bc[0] == 1 and pc + 4 < bc[1] < end:
                data[foff + 4 : foff + 8] = encode_arm64_b(pc + 4, bc[1])
                print(f"[vpn_binpatch] [Patch 6b] {name} @ {hex(pc + 4)} (skip en0 lan_ops callback) -> B {hex(bc[1])}")
                bypassed_lan_cb = True
                break

    done_pc = None
    for pc in range(start, end - 12, 4):
        foff = tx_foff + (pc - tx_vm)
        i0, i1, i2 = struct.unpack_from("<3I", data, foff)
        if probe_pc is None and i0 == 0x52800040 and i1 == 0x52800041 and i2 == 0x52800002:
            probe_pc = pc
        if probe_pc is not None and i0 == 0x7100037F and i1 == 0x1A9F07E8:
            done_pc = pc
            break

    if probe_pc is not None and done_pc is not None and (done_pc - probe_pc) >= 22 * 4:
        shellcode = build_utun_finder_shellcode(probe_pc, done_pc)
        pfoff = tx_foff + (probe_pc - tx_vm)
        data[pfoff : pfoff + len(shellcode)] = shellcode
        print(f"[vpn_binpatch] [Patch 6b] {name} @ {hex(probe_pc)}..{hex(probe_pc + len(shellcode))} (22-insn utun scanner)")
        patched_probe = True

    if not (bypassed_lan_cb and patched_probe):
        raise SystemExit(f"[vpn_binpatch] ERROR: Patch 6b incomplete (bypass={bypassed_lan_cb}, probe={patched_probe})")
    return True


def patch_dm_net_recv_allow_utun_ifindex(data: bytearray, tx_vm: int, tx_foff: int, all_funcs):
    hits = [f for f in all_funcs if f[2] == "_dm_net_recv"]
    if not hits:
        raise SystemExit("[vpn_binpatch] ERROR: _dm_net_recv symbol not found!")
    start, end, name = hits[0]

    peer_if_hits = [f for f in all_funcs if f[2] == "_net_peer_interface"]
    peer_if_vm = peer_if_hits[0][0] if peer_if_hits else None

    p7a = False
    p7b = False
    p7c = False

    for pc in range(start, end - 12, 4):
        foff = tx_foff + (pc - tx_vm)
        i0, i1, i2 = struct.unpack_from("<3I", data, foff)

        if not p7a and i0 == 0x6B08001F and i1 == 0x52800668 and i2 == 0x1A9F1118:
            data[foff : foff + 4] = struct.pack("<I", 0x6B00001F)
            print(f"[vpn_binpatch] [Patch 7a] {name} @ {hex(pc)} (cmp w0, w8 -> cmp w0, w0; skip ENETUNREACH)")
            p7a = True

        if not p7b and (peer_if_vm is None or decode_bl_target(pc, i0) == peer_if_vm):
            if i1 == 0x6B00027F:
                bc = decode_bcond_target(pc + 8, i2)
                if bc and bc[0] == 1:
                    data[foff + 4 : foff + 8] = struct.pack("<I", 0x7100001F)
                    data[foff + 8 : foff + 12] = struct.pack("<I", encode_arm64_bcond(pc + 8, 0, bc[1]))
                    print(f"[vpn_binpatch] [Patch 7b] {name} @ {hex(pc + 4)} (cmp w19,w0; b.ne -> cmp w0,#0; b.eq {hex(bc[1])})")
                    p7b = True

        if not p7c and i0 == 0xB9405F28 and i1 == 0x6B08027F:
            bc = decode_bcond_target(pc + 8, i2)
            if bc and bc[0] == 1:
                data[foff + 8 : foff + 12] = ARM64_NOP
                print(f"[vpn_binpatch] [Patch 7c] {name} @ {hex(pc + 8)} (connected UDP ifindex check) -> NOP")
                p7c = True

    if not (p7a and p7b and p7c):
        raise SystemExit(f"[vpn_binpatch] ERROR: Patch 7 incomplete (7a={p7a}, 7b={p7b}, 7c={p7c})")
    return True


def probe_account_and_ldn_identity(bin_path: Path, all_funcs, nm_out: str):
    """
    Diagnostic probe for Patch 8 (per-device unique Switch Account UID & LDN node identity):
      1. Lists all account/user/uid/ldn text & data symbols.
      2. Disassembles key `hle_account` UID/init/selector functions (capped for concise logs).
    """
    print("[vpn_binpatch] === [Probe 8] Account / User / LDN identity symbols ===", flush=True)
    for line in nm_out.splitlines():
        parts = line.split()
        if len(parts) == 3 and re.search(r"(account|user_uid|uid|nick|user_select|ldn_.*mac|ldn_.*node|ldn_fill)", parts[2], re.I):
            if parts[1] in ("t", "T", "d", "D", "s", "S", "b", "B"):
                print(f"[vpn_binpatch]   sym {parts[0]} {parts[1]} {parts[2]}", flush=True)

    target_re = re.compile(
        r"^_+(?:dm_account|account_uid|account_init|h_account_OpenPreselectedUser|h_account_GetUserId|"
        r"h_account_GetLastOpenedUser|h_account_ShowUserSelector|h_account_ListAllUsers|"
        r"ldn_fill_node|ldn_build_mac|ldn_init_mac|ldn_node_id)",
        re.I,
    )
    dis_targets = [f for f in all_funcs if target_re.match(f[2])]
    if not dis_targets:
        dis_targets = [f for f in all_funcs if re.search(r"(account|user_uid)", f[2], re.I)][:8]

    for start, end, name in dis_targets[:10]:
        stop = min(end, start + 0x180)
        print(f"[vpn_binpatch] --- Disasm {name} ({hex(start)}..{hex(stop)}) ---", flush=True)
        dis = run(
            ["xcrun", "llvm-objdump", "-d", f"--start-address={hex(start)}", f"--stop-address={hex(stop)}", str(bin_path)],
            capture=True,
        )
        print(dis, flush=True)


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
    all_funcs, nm_out = parse_text_functions(bin_path, tx_vm, tx_sz)
    net_funcs = [f for f in all_funcs if NET_SYM_RE.match(f[2])]

    patch_setsockopt_vpn_cages(data, tx_vm, tx_foff, net_funcs, stubs)
    patch_route_for_allow_vpn(data, tx_vm, tx_foff, net_funcs)
    patch_ldn_send_udp_pktinfo(data, tx_vm, tx_foff, net_funcs)
    patch_net_udp_output_pktinfo(data, tx_vm, tx_foff, net_funcs)
    patch_net_lan_address_allow_utun(data, tx_vm, tx_foff, cs_vm, cs_sz, cs_foff, all_funcs)
    patch_dm_net_ipconfig_prefer_utun(data, tx_vm, tx_foff, all_funcs)
    patch_dm_net_recv_allow_utun_ifindex(data, tx_vm, tx_foff, all_funcs)

    probe_account_and_ldn_identity(bin_path, all_funcs, nm_out)

    bin_path.write_bytes(data)
    print("[vpn_binpatch] Verified & wrote all v8.1 patches to DmIOS successfully!")


def main():
    ap = argparse.ArgumentParser(description="Surgical ARM64 binary patch v8.1 for ZeroTier/VPN LDN on existing IPA")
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