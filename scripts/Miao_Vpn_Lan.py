#!/usr/bin/env python3
"""
miao_vpn_lan.py (v2) — Unlock ZeroTier / Tailscale / WireGuard VPN IPs for DM_NETWORK=lan
in seedds/nxnative (LNPANDY/NX2Apple).

Verified from Codemagic build log:
  dm/host/lan_discovery.m checks:
      if (inet_pton(AF_INET, tok, &a) != 1 || !route_for(a.s_addr)) {
          if (!g_logged_peer) fprintf(stderr, "lan: %s is not an address on this Wi-Fi or Ethernet\\n", tok);
          ...
      }
This script:
  1. Allows `utun*` VPN interfaces (ZeroTier / Tailscale / WireGuard on iOS) during on-link
     interface discovery in dm/host/lan_discovery.m (even with IFF_POINTOPOINT / no IFF_BROADCAST).
  2. Patches `route_for(...)` (and any `on_link` validator) so private/VPN IPv4 peers
     (10.0.0.0/8, 100.64.0.0/10, 172.16.0.0/12, 192.168.0.0/16) are accepted instead of
     rejected as "not an address on this Wi-Fi or Ethernet".
  3. Prints full diagnostic context of `route_for` and `lan: on-link` in the build log.
"""

import argparse
import os
import re
from pathlib import Path

MARKER = "/* [miao_vpn_lan] */"

VPN_HELPER_C = f"""
{MARKER}
static inline int miao_is_vpn_or_private_ipv4_raw(uint32_t ip_val) {{
    uint32_t h1 = ip_val;
    uint32_t h2 = ((ip_val & 0x000000FFu) << 24) |
                  ((ip_val & 0x0000FF00u) << 8)  |
                  ((ip_val & 0x00FF0000u) >> 8)  |
                  ((ip_val & 0xFF000000u) >> 24);
    uint32_t cands[2] = {{ h1, h2 }};
    for (int i = 0; i < 2; i++) {{
        uint32_t a = (cands[i] >> 24) & 0xFFu;
        uint32_t b = (cands[i] >> 16) & 0xFFu;
        if (a == 10u) return 1;                               /* 10.0.0.0/8 (ZeroTier) */
        if (a == 100u && (b >= 64u && b <= 127u)) return 1;   /* 100.64.0.0/10 (Tailscale) */
        if (a == 172u && (b >= 16u && b <= 31u)) return 1;    /* 172.16.0.0/12 (VPN/LAN) */
        if (a == 192u && b == 168u) return 1;                 /* 192.168.0.0/16 (LAN/VPN) */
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
    includes = list(re.finditer(r"^\s*#\s*(?:include|import)\s+[<\"][^>\"]+[>\"]\s*$", text, re.MULTILINE))
    if includes:
        pos = includes[-1].end()
        return text[:pos] + "\n" + VPN_HELPER_C + "\n" + text[pos:]
    return VPN_HELPER_C + "\n" + text


def extract_function_block(text: str, start_brace_idx: int) -> int:
    """Return index of matching closing '}' for brace at start_brace_idx, or -1."""
    depth = 0
    i = start_brace_idx
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def patch_route_for(text: str):
    """
    Find `route_for(...)` definition in dm/host/lan_discovery.m and patch it safely:
    - If return type is bool/int: fast-pass private/VPN IPv4 with `return 1;` / `return true;`
    - If return type is a pointer: before `return NULL;` / `return 0;`, if private/VPN IPv4,
      return the first active route/interface element (if array count > 0) so caller never gets NULL.
    """
    pat = re.compile(
        r"((?:static\s+|inline\s+|extern\s+|const\s+)*[A-Za-z_][A-Za-z0-9_\s\*]*?\broute_for\s*\(([^)]*)\)\s*\{)",
        re.MULTILINE,
    )
    m = pat.search(text)
    if not m:
        return text, False, "route_for() definition not found"

    sig = m.group(1)
    params = m.group(2).strip()
    brace_idx = m.end() - 1
    end_idx = extract_function_block(text, brace_idx)
    if end_idx == -1:
        return text, False, "could not find closing brace for route_for()"

    body = text[brace_idx + 1 : end_idx]
    print("\n[miao_vpn_lan] Found route_for() definition:")
    print(sig + body + "}")
    print("-" * 60)

    # Identify IP parameter name
    ip_var = None
    for part in params.split(","):
        part = part.strip()
        if not part or part == "void":
            continue
        nm = re.findall(r"([A-Za-z_][A-Za-z0-9_]*)\s*$", part)
        if nm:
            if "in_addr" in part and "in_addr_t" not in part:
                op = "->" if "*" in part else "."
                ip_var = f"(({nm[0]}){op}s_addr)"
            else:
                ip_var = f"((uint32_t)({nm[0]}))"
            break
    if not ip_var:
        return text, False, f"could not parse IP parameter from route_for({params})"

    is_pointer_ret = "*" in sig.split("route_for")[0]

    if not is_pointer_ret:
        ret_val = "true" if re.search(r"\bbool\b", sig.split("route_for")[0]) else "1"
        inject_line = f"\n    if (miao_is_vpn_or_private_ipv4_raw({ip_var})) return {ret_val}; {MARKER}\n"
        new_text = text[: brace_idx + 1] + inject_line + text[brace_idx + 1 :]
        new_text = inject_helper(new_text)
        return new_text, True, f"patched scalar route_for({params}) -> return {ret_val} for VPN/private IPv4"

    # Pointer return type: find what array & count it iterates over (e.g. `return &g_routes[i];` or `return &g_ifaces[i];`)
    ret_elem_m = re.search(r"return\s+(&?\s*[A-Za-z_][A-Za-z0-9_]*)\s*\[\s*[A-Za-z_][A-Za-z0-9_]*\s*\]\s*;", body)
    cnt_m = re.search(r"<\s*([A-Za-z_][A-Za-z0-9_]*)\s*;", body)
    if ret_elem_m and cnt_m:
        arr_expr = ret_elem_m.group(1).strip()
        cnt_var = cnt_m.group(1).strip()
        null_ret_pat = re.compile(r"return\s+(?:NULL|0)\s*;")
        if null_ret_pat.search(body):
            replacement = (
                f"if ({cnt_var} > 0 && miao_is_vpn_or_private_ipv4_raw({ip_var})) "
                f"return {arr_expr}[0]; {MARKER}\n    return NULL;"
            )
            new_body = null_ret_pat.sub(replacement, body, count=1)
            new_text = text[: brace_idx + 1] + new_body + text[end_idx:]
            new_text = inject_helper(new_text)
            return new_text, True, f"patched pointer route_for({params}) -> fallback {arr_expr}[0] when {cnt_var} > 0"

    return text, False, "pointer route_for() fallback pattern not matched"


def patch_utun_ifaddrs(text: str):
    """
    Allow utun* VPN interfaces (ZeroTier/Tailscale/WireGuard on iOS) alongside en* Wi-Fi/Ethernet
    in dm/host/lan_discovery.m so utun gets its own real on-link route entry!
    """
    if "lan: on-link" not in text and "getifaddrs" not in text:
        return text, False, "no interface discovery in file"

    # Print context around `lan: on-link` for visibility
    if "lan: on-link" in text:
        idx = text.find("lan: on-link")
        print("\n[miao_vpn_lan] Context around 'lan: on-link':")
        print(text[max(0, idx - 700) : min(len(text), idx + 300)])
        print("-" * 60)

    changed = False
    details = []

    # 1. strncmp(expr, "en", 2) != 0  --> also allow "utun"
    pat1 = re.compile(r'strncmp\s*\(\s*([A-Za-z0-9_>.\-]+)\s*,\s*"en"\s*,\s*2\s*\)\s*!=\s*0')
    if pat1.search(text):
        text = pat1.sub(
            r'(strncmp(\1, "en", 2) != 0 && strncmp(\1, "utun", 4) != 0)',
            text,
        )
        changed = True
        details.append('allowed utun* alongside en* in strncmp')

    # 2. strncmp(expr, "en", 2) == 0  --> also match "utun"
    pat1b = re.compile(r'strncmp\s*\(\s*([A-Za-z0-9_>.\-]+)\s*,\s*"en"\s*,\s*2\s*\)\s*==\s*0')
    if pat1b.search(text):
        text = pat1b.sub(
            r'(strncmp(\1, "en", 2) == 0 || strncmp(\1, "utun", 4) == 0)',
            text,
        )
        changed = True
        details.append('allowed utun* alongside en* in strncmp == 0')

    # 3. name[0] != 'e' || name[1] != 'n'
    pat2 = re.compile(r"([A-Za-z0-9_>.\-]+)\[0\]\s*!=\s*'e'\s*\|\|\s*\1\[1\]\s*!=\s*'n'")
    if pat2.search(text):
        text = pat2.sub(
            r"((\1[0] != 'e' || \1[1] != 'n') && strncmp(\1, \"utun\", 4) != 0)",
            text,
        )
        changed = True
        details.append("allowed utun* alongside en* in char check")

    # 4. If IFF_POINTOPOINT is skipped unconditionally: allow when interface is utun*
    pat_p2p = re.compile(r"if\s*\(\s*([A-Za-z0-9_>.\-]+)\s*&\s*IFF_POINTOPOINT\s*\)\s*continue\s*;")
    if pat_p2p.search(text):
        # Try to find ifa variable name from flags expr (e.g. ifa->ifa_flags -> ifa->ifa_name)
        def _repl_p2p(mm):
            expr = mm.group(1)
            if "ifa_flags" in expr:
                name_expr = expr.replace("ifa_flags", "ifa_name")
                return f'if (({expr} & IFF_POINTOPOINT) && strncmp({name_expr}, "utun", 4) != 0) continue; {MARKER}'
            return mm.group(0)
        new_text = pat_p2p.sub(_repl_p2p, text)
        if new_text != text:
            text = new_text
            changed = True
            details.append("allowed IFF_POINTOPOINT for utun*")

    # 5. If !(flags & IFF_BROADCAST) skips utun*: allow utun*
    pat_bcast = re.compile(r"!\s*\(\s*([A-Za-z0-9_>.\-]+)\s*&\s*IFF_BROADCAST\s*\)")
    if pat_bcast.search(text):
        def _repl_bcast(mm):
            expr = mm.group(1)
            if "ifa_flags" in expr:
                name_expr = expr.replace("ifa_flags", "ifa_name")
                return f'(!({expr} & IFF_BROADCAST) && strncmp({name_expr}, "utun", 4) != 0)'
            return mm.group(0)
        new_text = pat_bcast.sub(_repl_bcast, text)
        if new_text != text:
            text = new_text
            changed = True
            details.append("allowed missing IFF_BROADCAST for utun*")

    return text, changed, "; ".join(details) if details else "no strict en*/p2p filter found"


def patch_direct_rejection_block(text: str):
    """
    Direct guard on:
      if (inet_pton(AF_INET, tok, &a) != 1 || !route_for(a.s_addr))
    so valid private/VPN IPv4 addresses are never dropped from DM_LAN_PEERS.
    """
    pat = re.compile(
        r"if\s*\(\s*inet_pton\s*\(\s*AF_INET\s*,\s*([A-Za-z_][A-Za-z0-9_]*)\s*,\s*&([A-Za-z_][A-Za-z0-9_]*)\s*\)\s*!=\s*1\s*\|\|\s*!route_for\s*\(\s*\2\.s_addr\s*\)\s*\)"
    )
    m = pat.search(text)
    if not m:
        return text, False, "direct inet_pton/!route_for pattern not found"

    tok_var = m.group(1)
    a_var = m.group(2)
    repl = (
        f"if (inet_pton(AF_INET, {tok_var}, &{a_var}) != 1 || "
        f"(!route_for({a_var}.s_addr) && !miao_is_vpn_or_private_ipv4_raw({a_var}.s_addr))) {MARKER}"
    )
    new_text = text[: m.start()] + repl + text[m.end() :]
    new_text = inject_helper(new_text)
    return new_text, True, f"guarded DM_LAN_PEERS inet_pton/!route_for({a_var}.s_addr)"


def main():
    ap = argparse.ArgumentParser(description="Unlock VPN/ZeroTier/Tailscale IPs in nxnative DM_NETWORK=lan")
    ap.add_argument("--engine-dir", required=True, help="Path to NX2Apple/engine directory")
    args = ap.parse_args()

    engine_dir = Path(args.engine_dir).resolve()
    if not engine_dir.is_dir():
        raise SystemExit(f"[miao_vpn_lan] ERROR: engine dir not found: {engine_dir}")

    src_files = find_source_files(engine_dir)
    target_files = []
    for p in src_files:
        try:
            txt = p.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue
        if (
            "is not an address on this Wi-Fi or Ethernet" in txt
            or "lan: on-link" in txt
            or "route_for(" in txt
            or "DM_LAN_PEERS" in txt
        ):
            target_files.append((p, txt))

    if not target_files:
        raise SystemExit("[miao_vpn_lan] ERROR: Could not locate any LAN/on-link source files!")

    print(f"[miao_vpn_lan] Found {len(target_files)} LAN-related file(s):")
    for p, _ in target_files:
        print(f"  - {p.relative_to(engine_dir)}")

    patched_any = False

    for p, txt in target_files:
        cur = txt
        file_changed = False

        # 1. Patch route_for() definition (covers BOTH DM_LAN_PEERS and socket on-link checks!)
        cur2, ok_rf, detail_rf = patch_route_for(cur)
        if ok_rf:
            cur = cur2
            file_changed = True
            patched_any = True
            print(f"[miao_vpn_lan] OK ({p.relative_to(engine_dir)}): {detail_rf}")
        elif "route_for" in cur:
            print(f"[miao_vpn_lan] INFO ({p.relative_to(engine_dir)}): {detail_rf}")

        # 2. Allow utun* in getifaddrs() on-link enumeration
        cur2, ok_utun, detail_utun = patch_utun_ifaddrs(cur)
        if ok_utun:
            cur = cur2
            file_changed = True
            patched_any = True
            print(f"[miao_vpn_lan] OK ({p.relative_to(engine_dir)}): {detail_utun}")

        # 3. Also guard the direct DM_LAN_PEERS rejection check as defense-in-depth
        if "is not an address on this Wi-Fi or Ethernet" in cur:
            cur2, ok_dir, detail_dir = patch_direct_rejection_block(cur)
            if ok_dir:
                cur = cur2
                file_changed = True
                patched_any = True
                print(f"[miao_vpn_lan] OK ({p.relative_to(engine_dir)}): {detail_dir}")

        if file_changed:
            p.write_text(cur, encoding="utf-8")

    if not patched_any:
        raise SystemExit("[miao_vpn_lan] ERROR: No on-link/route_for check was patched!")

    print("[miao_vpn_lan] Done — ZeroTier / Tailscale / private VPN IPv4 peers unlocked for DM_NETWORK=lan!")


if __name__ == "__main__":
    main()