#!/usr/bin/env python3
"""
miao_vpn_lan.py — Unlock ZeroTier / Tailscale / WireGuard VPN IPs for DM_NETWORK=lan
in seedds/nxnative (LNPANDY/NX2Apple).

Root cause fixed:
  Under DM_NETWORK=lan, nxnative enforces strict on-link isolation to physical Wi-Fi/Ethernet
  (en0) and rejects VPN IPs (e.g. ZeroTier 10.73.237.47 on utun) with:
      lan: 10.73.237.47 is not an address on this Wi-Fi or Ethernet
      lan: explicit peers 0
  This script patches the C/ObjC host on-link check so private/VPN IPv4 ranges
  (10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16, 100.64.0.0/10) are accepted for both
  DM_LAN_PEERS and LAN/LDN sockets while preserving normal Wi-Fi en0 discovery.
"""

import argparse
import os
import re
import sys
from pathlib import Path

MARKER = "/* [miao_vpn_lan] */"

VPN_HELPER_MACRO = f"""
{MARKER}
static inline int miao_is_vpn_or_private_ipv4_raw(uint32_t ip_val) {{
    /* Check both host byte order and network byte order so caller convention never breaks */
    uint32_t h1 = ip_val;
    uint32_t h2 = ((ip_val & 0x000000FFu) << 24) |
                  ((ip_val & 0x0000FF00u) << 8)  |
                  ((ip_val & 0x00FF0000u) >> 8)  |
                  ((ip_val & 0xFF000000u) >> 24);
    uint32_t cands[2] = {{ h1, h2 }};
    for (int i = 0; i < 2; i++) {{
        uint32_t a = (cands[i] >> 24) & 0xFFu;
        uint32_t b = (cands[i] >> 16) & 0xFFu;
        /* 10.0.0.0/8 (ZeroTier, private VPN) */
        if (a == 10u) return 1;
        /* 100.64.0.0/10 (Tailscale CGNAT) */
        if (a == 100u && (b >= 64u && b <= 127u)) return 1;
        /* 172.16.0.0/12 (ZeroTier / WireGuard / private) */
        if (a == 172u && (b >= 16u && b <= 31u)) return 1;
        /* 192.168.0.0/16 (LAN / ZeroTier / WireGuard) */
        if (a == 192u && b == 168u) return 1;
    }}
    return 0;
}}
"""


def find_source_files(engine_dir: Path):
    exts = {".c", ".h", ".m", ".mm"}
    out = []
    for sub in ("dm/host", "dm/ios"):
        base = engine_dir / sub
        if not base.is_dir():
            continue
        for root, _, files in os.walk(base):
            for fn in files:
                p = Path(root) / fn
                if p.suffix in exts:
                    out.append(p)
    return sorted(out)


def inject_helper(text: str) -> str:
    if MARKER in text:
        return text
    # Place after last #include near top of file
    includes = list(re.finditer(r"^\s*#\s*include\s+[<\"][^>\"]+[>\"]\s*$", text, re.MULTILINE))
    if includes:
        pos = includes[-1].end()
        return text[:pos] + "\n" + VPN_HELPER_MACRO + "\n" + text[pos:]
    return VPN_HELPER_MACRO + "\n" + text


def patch_on_link_function(text: str, func_name: str):
    """
    Locate definition of `func_name(...)` and inject a VPN/private IPv4 fast-pass
    at the start of its function body.
    Returns (new_text, patched_bool, detail_str).
    """
    # Match C function definition (not prototype ending with ';')
    pat = re.compile(
        r"((?:static\s+|inline\s+|extern\s+|const\s+)*(?:bool|int|_Bool)\s+"
        + re.escape(func_name)
        + r"\s*\(([^)]*)\)\s*\{)",
        re.MULTILINE,
    )
    m = pat.search(text)
    if not m:
        return text, False, f"definition of {func_name}() not found"

    params = m.group(2).strip()
    # Find the IPv4 parameter name and how to extract a uint32_t from it
    extract_expr = None
    for part in params.split(","):
        part = part.strip()
        if not part or part == "void":
            continue
        # e.g. "uint32_t ip", "in_addr_t addr", "struct in_addr ip", "const struct sockaddr_in *sin"
        if "sockaddr_in" in part:
            nm = re.findall(r"([A-Za-z_][A-Za-z0-9_]*)\s*$", part)
            if nm:
                op = "->" if "*" in part else "."
                extract_expr = f"(({nm[0]}){op}sin_addr.s_addr)"
                break
        elif "in_addr" in part and "in_addr_t" not in part:
            nm = re.findall(r"([A-Za-z_][A-Za-z0-9_]*)\s*$", part)
            if nm:
                op = "->" if "*" in part else "."
                extract_expr = f"(({nm[0]}){op}s_addr)"
                break
        elif any(t in part for t in ("uint32_t", "in_addr_t", "unsigned int", "u32")):
            nm = re.findall(r"([A-Za-z_][A-Za-z0-9_]*)\s*$", part)
            if nm:
                extract_expr = f"((uint32_t)({nm[0]}))"
                break

    if not extract_expr:
        return text, False, f"could not determine IPv4 parameter in {func_name}({params})"

    ret_val = "true" if re.search(r"\bbool\b", m.group(1)) else "1"
    snippet = (
        f"\n    if (miao_is_vpn_or_private_ipv4_raw({extract_expr})) return {ret_val}; {MARKER}\n"
    )
    text = inject_helper(text)
    # Re-search after helper injection
    m2 = pat.search(text)
    if not m2:
        return text, False, f"lost match for {func_name}()"
    new_text = text[: m2.end()] + snippet + text[m2.end() :]
    return new_text, True, f"patched {func_name}({params}) via {extract_expr}"


def patch_direct_rejection_block(text: str):
    """
    Fallback: directly guard the `if (!check(...)) { ... "is not an address on this Wi-Fi or Ethernet" ... continue; }`
    block so private/VPN IPv4 addresses are not rejected.
    """
    needle = "is not an address on this Wi-Fi or Ethernet"
    idx = text.find(needle)
    if idx == -1:
        return text, False, "rejection string not found"

    # Look backwards up to 400 chars for the enclosing `if (...)`
    window_start = max(0, idx - 400)
    window = text[window_start:idx]
    ifs = list(re.finditer(r"\bif\s*\(([^;{}]+)\)\s*\{", window))
    if not ifs:
        return text, False, "enclosing if() not found before rejection string"

    last_if = ifs[-1]
    cond = last_if.group(1).strip()
    # Try to find a likely IP variable in the condition, e.g. `!dm_lan_on_link(ip)` or `!on_link(addr)`
    call_m = re.search(r"!\s*([A-Za-z_][A-Za-z0-9_]*)\s*\(([^)]+)\)", cond)
    if not call_m:
        return text, False, f"unrecognized if condition: {cond}"

    arg = call_m.group(2).split(",")[0].strip()
    abs_cond_start = window_start + last_if.start(1)
    abs_cond_end = window_start + last_if.end(1)

    new_cond = f"({cond}) && !miao_is_vpn_or_private_ipv4_raw((uint32_t)({arg}))"
    patched = text[:abs_cond_start] + new_cond + text[abs_cond_end:]
    patched = inject_helper(patched)
    return patched, True, f"guarded rejection if({cond}) with arg={arg}"


def patch_utun_ifaddrs(text: str):
    """
    If the file enumerates interfaces near `lan: on-link` and skips non-en* interfaces
    or requires IFF_BROADCAST, allow utun* interfaces as well (ZeroTier/Tailscale on iOS).
    """
    if "lan: on-link" not in text:
        return text, False, "no lan: on-link in file"
    changed = False
    details = []

    # Common pattern 1: strncmp(ifa->ifa_name, "en", 2) != 0
    pat1 = re.compile(r'strncmp\s*\(\s*([A-Za-z0-9_->.]+)\s*,\s*"en"\s*,\s*2\s*\)\s*!=\s*0')
    if pat1.search(text):
        text = pat1.sub(
            r'(strncmp(\1, "en", 2) != 0 && strncmp(\1, "utun", 4) != 0)',
            text,
        )
        changed = True
        details.append('allowed utun* alongside en* in strncmp')

    # Common pattern 2: name[0] != 'e' || name[1] != 'n'
    pat2 = re.compile(r"([A-Za-z0-9_->.]+)\[0\]\s*!=\s*'e'\s*\|\|\s*\1\[1\]\s*!=\s*'n'")
    if pat2.search(text):
        text = pat2.sub(
            r"((\1[0] != 'e' || \1[1] != 'n') && strncmp(\1, \"utun\", 4) != 0)",
            text,
        )
        changed = True
        details.append("allowed utun* alongside en* in char check")

    return text, changed, "; ".join(details) if details else "no strict en* filter found"


def main():
    ap = argparse.ArgumentParser(description="Unlock VPN/ZeroTier/Tailscale IPs in nxnative DM_NETWORK=lan")
    ap.add_argument("--engine-dir", required=True, help="Path to NX2Apple/engine directory")
    args = ap.parse_args()

    engine_dir = Path(args.engine_dir).resolve()
    if not engine_dir.is_dir():
        raise SystemExit(f"[miao_vpn_lan] ERROR: engine dir not found: {engine_dir}")

    src_files = find_source_files(engine_dir)
    needle = "is not an address on this Wi-Fi or Ethernet"

    target_files = []
    for p in src_files:
        try:
            txt = p.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue
        if needle in txt or "lan: on-link" in txt or "DM_LAN_PEERS" in txt:
            target_files.append((p, txt))

    if not target_files:
        raise SystemExit("[miao_vpn_lan] ERROR: Could not locate any LAN/on-link source files in dm/host or dm/ios!")

    print(f"[miao_vpn_lan] Found {len(target_files)} LAN-related file(s):")
    for p, _ in target_files:
        print(f"  - {p.relative_to(engine_dir)}")

    # Step 1: Find the exact on-link validator function name called before the rejection string
    validator_funcs = set()
    for p, txt in target_files:
        if needle in txt:
            idx = txt.find(needle)
            ctx_start = max(0, idx - 350)
            ctx_end = min(len(txt), idx + 200)
            print(f"\n[miao_vpn_lan] Context in {p.relative_to(engine_dir)}:")
            print(txt[ctx_start:ctx_end])
            print("-" * 60)

            before = txt[max(0, idx - 300) : idx]
            for fm in re.finditer(r"!\s*([A-Za-z_][A-Za-z0-9_]*on_link[A-Za-z0-9_]*|[A-Za-z_][A-Za-z0-9_]*lan[A-Za-z0-9_]*)\s*\(", before, re.IGNORECASE):
                validator_funcs.add(fm.group(1))
            # Also catch generic `if (!func(ip))` immediately preceding
            ifs = list(re.finditer(r"\bif\s*\(\s*!\s*([A-Za-z_][A-Za-z0-9_]*)\s*\(", before))
            if ifs:
                validator_funcs.add(ifs[-1].group(1))

    # Also scan for any function whose name contains `on_link` across all LAN files
    for p, txt in target_files:
        for fm in re.finditer(r"\b(?:bool|int|_Bool)\s+([A-Za-z_][A-Za-z0-9_]*on_link[A-Za-z0-9_]*)\s*\(", txt):
            validator_funcs.add(fm.group(1))

    print(f"[miao_vpn_lan] Candidate on-link validator functions: {sorted(validator_funcs)}")

    patched_any = False
    patched_validator = False

    # Step 2: Patch every validator function definition across all candidate files
    for p, txt in target_files:
        cur = txt
        file_changed = False

        for fn in sorted(validator_funcs):
            cur2, ok, detail = patch_on_link_function(cur, fn)
            if ok:
                cur = cur2
                file_changed = True
                patched_validator = True
                patched_any = True
                print(f"[miao_vpn_lan] OK ({p.relative_to(engine_dir)}): {detail}")

        cur2, ok_utun, detail_utun = patch_utun_ifaddrs(cur)
        if ok_utun:
            cur = cur2
            file_changed = True
            patched_any = True
            print(f"[miao_vpn_lan] OK ({p.relative_to(engine_dir)}): {detail_utun}")

        if file_changed:
            p.write_text(cur, encoding="utf-8")

    # Step 3: If no validator function was patched directly, apply fallback guard at rejection block
    if not patched_validator:
        for p, _ in target_files:
            cur = p.read_text(encoding="utf-8", errors="replace")
            if needle in cur:
                cur2, ok, detail = patch_direct_rejection_block(cur)
                if ok:
                    p.write_text(cur2, encoding="utf-8")
                    patched_any = True
                    print(f"[miao_vpn_lan] OK fallback ({p.relative_to(engine_dir)}): {detail}")

    if not patched_any:
        raise SystemExit(
            "[miao_vpn_lan] ERROR: Failed to patch on-link check! Inspect the printed context above."
        )

    print("[miao_vpn_lan] Done — ZeroTier / Tailscale / private VPN IPv4 peers unlocked for DM_NETWORK=lan!")


if __name__ == "__main__":
    main()