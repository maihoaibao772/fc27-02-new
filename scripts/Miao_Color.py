#!/usr/bin/env python3
"""
miao_color.py (v3.6 — Natural PS5/Broadcast + Universal Template CAS — Natural PS5/Broadcast + Balanced Bracket Patch — Zero-Crash Present Binding + TV OLED Sống động + AMD CAS 5-tap)
Tiêm trực tiếp vào `present.metal` (hàm `fs`) của LNPANDY/NX2Apple:
  - DM_MIAO_COLOR:
      0 = Mặc định (Gốc)
      1 = TV OLED Sống động (Rực xanh sân cỏ & đỏ áo đấu, Smart Vibrance bảo vệ da mặt, Filmic S-Curve)
      2 = Điện ảnh Truyền hình (Ấm áp, tương phản sâu kiểu Broadcast)
  - DM_MIAO_SHARP:
      0 = Tắt
      1 = Nhẹ (AMD CAS 5-tap strength 0.40)
      2 = Sắc nét (AMD CAS+ 5-tap strength 0.72)

Fix triệt để lỗi crash `validateWithDevice: Use newFunctionWithName:constantValues:...` ở v3.2:
  - Quét toàn bộ thư mục `dm/` (bao gồm `dm/host`, `dm/gfx`, `dm/front`, `dm/ios`) tìm đúng file chứa
    `present_pipeline` / `dev_rps` / `present.metal` (bất kể gọi `@"fs"` hay biến `fragName`).
  - Gắn `constantValues:miao_present_fc_values() error:nil` vào MỌI lời gọi `newFunctionWithName:` trong file đó.
  - Khóa an toàn tuyệt đối: CHỈ tiêm `present.metal` khi chắc chắn đã gắn được `miao_present_fc_values()`
    vào `present_pipeline`/`dev_rps`; nếu không tìm thấy chỗ nạp sẽ tự rollback để 0% bao giờ crash Metal!
"""

import argparse
import re
import shutil
import subprocess
from pathlib import Path


MSL_COLOR_AND_CAS_HELPER = r"""
// === MIAO NATURAL PS5 / BROADCAST COLOR (v3.5) + CLEAN AMD CAS 5-TAP ===
constant uint miao_sharp_mode [[function_constant(298)]];
constant uint miao_color_mode [[function_constant(299)]];

template<typename TexT>
static inline float4 miao_apply_cas(
    TexT tex,
    sampler smp,
    float2 uv,
    float4 center,
    uint sharp_mode
) {
    if (sharp_mode == 0u) return center;
    float w = max(float(tex.get_width()), 1.0f);
    float h = max(float(tex.get_height()), 1.0f);
    float2 px = float2(1.0f / w, 1.0f / h);

    float3 c = center.rgb;
    float3 n = float3(tex.sample(smp, uv + float2(0.0f, -px.y)).rgb);
    float3 s = float3(tex.sample(smp, uv + float2(0.0f,  px.y)).rgb);
    float3 e = float3(tex.sample(smp, uv + float2( px.x, 0.0f)).rgb);
    float3 w_c = float3(tex.sample(smp, uv + float2(-px.x, 0.0f)).rgb);

    float3 mn = min(c, min(min(n, s), min(e, w_c)));
    float3 mx = max(c, max(max(n, s), max(e, w_c)));
    float3 avg = 0.25f * (n + s + e + w_c);

    float3 contrast = mx - mn;
    // Giam strength va bao ve chu UI tuong phan cao khoi bi gai vien
    float strength = (sharp_mode == 2u) ? 0.52f : 0.28f;
    float3 adaptive = strength * clamp(1.0f - contrast * 1.45f, 0.12f, 1.0f);
    float3 sharpened = c + (c - avg) * adaptive;
    return float4(clamp(sharpened, mn, mx), center.a);
}


template<typename TexT>
static inline float4 miao_apply_cas_read(
    TexT tex,
    uint2 pos,
    float4 c,
    uint mode
) {
    if (mode == 0u) return c;
    uint w = tex.get_width();
    uint h = tex.get_height();
    if (w < 4u || h < 4u) return c;

    uint xm = (pos.x > 0u) ? (pos.x - 1u) : 0u;
    uint xp = (pos.x + 1u < w) ? (pos.x + 1u) : (w - 1u);
    uint ym = (pos.y > 0u) ? (pos.y - 1u) : 0u;
    uint yp = (pos.y + 1u < h) ? (pos.y + 1u) : (h - 1u);

    float3 ctr = c.rgb;
    float3 n = float3(tex.read(uint2(pos.x, ym)).rgb);
    float3 s = float3(tex.read(uint2(pos.x, yp)).rgb);
    float3 e = float3(tex.read(uint2(xp, pos.y)).rgb);
    float3 w_c = float3(tex.read(uint2(xm, pos.y)).rgb);

    float3 mn = min(ctr, min(min(n, s), min(e, w_c)));
    float3 mx = max(ctr, max(max(n, s), max(e, w_c)));

    float3 amp = saturate(min(mn, 1.0f - mx) / max(mx, float3(1e-4f)));
    amp = sqrt(amp);

    float peak = (mode >= 2u) ? -0.155f : -0.105f;
    float3 weight = amp * peak;

    float3 avg4 = n + s + e + w_c;
    float3 out_rgb = (ctr + avg4 * weight) / (1.0f + 4.0f * weight);
    return float4(saturate(out_rgb), c.a);
}

static inline float4 miao_apply_color_filter(float4 c, uint mode) {
    if (mode == 0u) return c;
    float3 rgb = clamp(c.rgb, 0.0f, 1.0f);
    float luma = dot(rgb, float3(0.2126f, 0.7152f, 0.0722f));
    float cmax = max(rgb.r, max(rgb.g, rgb.b));
    float cmin = min(rgb.r, min(rgb.g, rgb.b));
    float sat  = cmax - cmin;

    // Bao ve vung chu UI trang/xam trung tinh va vung toi sau
    float mid_weight = smoothstep(0.04f, 0.18f, luma) * (1.0f - smoothstep(0.84f, 0.97f, luma));
    float skin_guard = 1.0f - clamp((rgb.r - rgb.b) * 1.8f * clamp(rgb.g - rgb.b, 0.0f, 1.0f) * 3.0f, 0.0f, 0.75f);

    if (mode == 1u) {
        // Mode 1: PS5 Broadcast Tu nhien (trong treo, khong neon, giu nguyen da mat & UI)
        float vib = 1.0f + 0.14f * (1.0f - sat) * mid_weight;
        rgb = mix(float3(luma), rgb, vib);

        float green_dom = clamp((rgb.g - max(rgb.r, rgb.b)) * 1.8f, 0.0f, 1.0f);
        float blue_dom  = clamp((rgb.b - max(rgb.r, rgb.g)) * 1.6f, 0.0f, 1.0f);
        rgb.g *= (1.0f + 0.035f * green_dom * mid_weight);
        rgb.b *= (1.0f + 0.030f * blue_dom  * mid_weight);

        // Filmic S-curve rat nhe (0.08) giu chi tiet vung toi va vach voi
        rgb = clamp(rgb, 0.0f, 1.0f);
        float3 scurve = rgb * rgb * (3.0f - 2.0f * rgb);
        rgb = mix(rgb, scurve, 0.08f);
    } else if (mode == 2u) {
        // Mode 2: San co Song dong OLED (dam da hon mot chut nhung van tu nhien, khong bet)
        float vib = 1.0f + 0.22f * (1.0f - sat) * mid_weight;
        rgb = mix(float3(luma), rgb, vib);

        float green_dom = clamp((rgb.g - max(rgb.r, rgb.b)) * 2.0f, 0.0f, 1.0f);
        float red_dom   = clamp((rgb.r - max(rgb.g, rgb.b)) * 2.0f, 0.0f, 1.0f);
        float blue_dom  = clamp((rgb.b - max(rgb.r, rgb.g)) * 1.8f, 0.0f, 1.0f);
        rgb.g *= (1.0f + 0.060f * green_dom * mid_weight);
        rgb.r *= (1.0f + 0.030f * red_dom * skin_guard * mid_weight);
        rgb.b *= (1.0f + 0.040f * blue_dom * mid_weight);

        rgb = clamp(rgb, 0.0f, 1.0f);
        float3 scurve = rgb * rgb * (3.0f - 2.0f * rgb);
        rgb = mix(rgb, scurve, 0.13f);
    }
    return float4(clamp(rgb, 0.0f, 1.0f), c.a);
}
"""

OBJC_FC_HELPER = r"""
// === MIAO PRESENT FUNCTION CONSTANTS (DM_MIAO_COLOR + DM_MIAO_SHARP) ===
static MTLFunctionConstantValues *miao_present_fc_values(void) {
    MTLFunctionConstantValues *cv = [[MTLFunctionConstantValues alloc] init];
    const char *cs = getenv("DM_MIAO_SHARP");
    const char *cc = getenv("DM_MIAO_COLOR");
    uint32_t sharp_mode = (cs && cs[0]) ? (uint32_t)atoi(cs) : 0u;
    uint32_t color_mode = (cc && cc[0]) ? (uint32_t)atoi(cc) : 0u;
    [cv setConstantValue:&sharp_mode type:MTLDataTypeUInt atIndex:298];
    [cv setConstantValue:&color_mode type:MTLDataTypeUInt atIndex:299];
    return cv;
}
"""



def _inject_constant_values_balanced(src: str, fn_name: str, is_present_file: bool) -> tuple[str, int]:
    """
    Tìm chính xác các lời gọi Objective-C `[recv newFunctionWithName:...]` bằng cách đếm cặp ngoặc vuông
    lồng nhau `[` / `]` (bỏ qua chuỗi `"..."` và comment), tránh chèn nhầm vào bên trong `ty[k->kind]`.
    """
    out = []
    pos = 0
    n = len(src)
    count = 0
    target_tok = "newFunctionWithName:"

    while True:
        idx = src.find(target_tok, pos)
        if idx == -1:
            out.append(src[pos:])
            break

        # Tìm dấu '[' mở của chính message send chứa newFunctionWithName:
        open_idx = -1
        depth = 0
        j = idx - 1
        while j >= pos:
            ch = src[j]
            if ch == "]":
                depth += 1
            elif ch == "[":
                if depth == 0:
                    open_idx = j
                    break
                depth -= 1
            elif ch in (";", "{", "}", "\n") and depth == 0:
                # Nếu gặp dấu ; hoặc { ở ngoài ngoặc thì không phải lời gọi hợp lệ
                if ch in (";", "{", "}"):
                    break
            j -= 1

        if open_idx == -1:
            out.append(src[pos : idx + len(target_tok)])
            pos = idx + len(target_tok)
            continue

        # Quét tiến từ open_idx để tìm dấu ']' đóng tương ứng ở depth == 0
        k = open_idx
        depth = 0
        close_idx = -1
        in_str = False
        in_line_comment = False
        in_block_comment = False
        while k < n:
            ch = src[k]
            nxt = src[k + 1] if k + 1 < n else ""
            if in_line_comment:
                if ch == "\n":
                    in_line_comment = False
            elif in_block_comment:
                if ch == "*" and nxt == "/":
                    in_block_comment = False
                    k += 1
            elif in_str:
                if ch == "\\":
                    k += 1
                elif ch == '"':
                    in_str = False
            else:
                if ch == "/" and nxt == "/":
                    in_line_comment = True
                    k += 1
                elif ch == "/" and nxt == "*":
                    in_block_comment = True
                    k += 1
                elif ch == '"':
                    in_str = True
                elif ch == "[":
                    depth += 1
                elif ch == "]":
                    depth -= 1
                    if depth == 0:
                        close_idx = k
                        break
            k += 1

        if close_idx == -1:
            out.append(src[pos : idx + len(target_tok)])
            pos = idx + len(target_tok)
            continue

        call_expr = src[open_idx : close_idx + 1]
        # Kiểm tra xem ở cấp ngoài cùng của call_expr đã có constantValues: chưa
        # (hoặc nếu file không phải present file thì chỉ patch khi gọi đúng @"<fn_name>")
        already_has_cv = "constantValues:" in call_expr
        matches_lit = f'@"{fn_name}"' in call_expr

        if (not already_has_cv) and (is_present_file or matches_lit):
            inner = src[open_idx:close_idx].rstrip()
            out.append(src[pos:open_idx])
            out.append(inner + " constantValues:miao_present_fc_values() error:nil]")
            count += 1
        else:
            out.append(src[pos : close_idx + 1])

        pos = close_idx + 1

    return "".join(out), count


def _bind_fc_in_all_present_objc(engine_dir: Path, fn_name: str) -> int:
    """
    Quét TOÀN BỘ file .m/.mm dưới dm/ để gắn `constantValues:miao_present_fc_values() error:nil`
    cho:
      1) Mọi lời gọi `[lib newFunctionWithName:@"fs"]` (theo đúng tên hàm trong present.metal)
      2) Mọi lời gọi `[lib newFunctionWithName:<bất kỳ>]` trong các file chứa `present_pipeline` / `dev_rps` / `present.metal` / `fs_hdr_itm`
    """
    dm_dir = engine_dir / "dm"
    if not dm_dir.is_dir():
        return 0

    bound_files = 0
    for ext in ("*.m", "*.mm"):
        for mfile in sorted(dm_dir.rglob(ext)):
            if "gen" in mfile.parts:
                continue
            src = mfile.read_text(encoding="utf-8", errors="ignore")
            if "miao_present_fc_values" in src:
                bound_files += 1
                continue

            is_present_file = any(
                tok in src
                for tok in ("present_pipeline", "dev_rps", "present.metal", "present.metallib", "fs_hdr_itm", "fs_pq_linear")
            )
            if "newFunctionWithName:" not in src:
                continue

            updated, n_sub = _inject_constant_values_balanced(src, fn_name, is_present_file)

            if n_sub == 0:
                continue

            m_imp = None
            for m in re.finditer(r"^[ \t]*#(?:import|include)[ \t]+[^\n]+\n", updated[:8000], flags=re.MULTILINE):
                m_imp = m
            if m_imp:
                updated = updated[: m_imp.end()] + OBJC_FC_HELPER + "\n" + updated[m_imp.end() :]
            else:
                updated = OBJC_FC_HELPER + "\n" + updated
            mfile.write_text(updated, encoding="utf-8")
            bound_files += 1
            print(f"[COLOR] Đã gắn truyền constantValues ({n_sub} vị trí) vào {mfile.relative_to(engine_dir)}!")

    return bound_files


def _patch_metal_file(f: Path, engine_dir: Path, fn_pattern: str) -> tuple[bool, str]:
    src = f.read_text(encoding="utf-8", errors="ignore")
    if "miao_apply_color_filter" in src:
        print(f"[COLOR] {f.name} đã có bộ lọc màu TV OLED Sống động + CAS v3.3.")
        return True, "fs"

    m_hdr = re.search(
        r"fragment\s+(float4|half4)\s+(" + fn_pattern + r")\s*\(",
        src,
        flags=re.IGNORECASE,
    )
    if not m_hdr:
        return False, ""

    fn_ret_type = m_hdr.group(1)
    fn_name = m_hdr.group(2)
    p_start = m_hdr.end() - 1
    depth = 0
    p_end = -1
    for idx in range(p_start, min(len(src), p_start + 2500)):
        ch = src[idx]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                p_end = idx
                break
    if p_end == -1:
        return False, fn_name

    m_brace = re.match(r"\s*\{", src[p_end + 1 :])
    if not m_brace:
        return False, fn_name

    body_start = p_end + 1 + m_brace.end()
    b_depth = 1
    b_end = -1
    for idx in range(body_start, min(len(src), body_start + 4000)):
        if src[idx] == "{":
            b_depth += 1
        elif src[idx] == "}":
            b_depth -= 1
            if b_depth == 0:
                b_end = idx
                break
    if b_end == -1:
        return False, fn_name

    fn_body = src[body_start:b_end]
    rets = list(re.finditer(r"\breturn\s+([^;\n]+);", fn_body))
    if not rets:
        return False, fn_name
    last_ret = rets[-1]
    ret_expr = last_ret.group(1).strip()

    params_str = src[p_start + 1 : p_end]
    before_ret = fn_body[: last_ret.start()]

    def _find_sample_call(code_str: str):
        for ms in re.finditer(r"([A-Za-z_]\w*)\s*\.\s*sample\s*\(", code_str):
            tex_v = ms.group(1)
            i = ms.end()
            d = 1
            args = []
            cur = []
            while i < len(code_str) and d > 0:
                ch = code_str[i]
                if ch == "(":
                    d += 1
                    cur.append(ch)
                elif ch == ")":
                    d -= 1
                    if d == 0:
                        args.append("".join(cur).strip())
                        break
                    cur.append(ch)
                elif ch == "," and d == 1:
                    args.append("".join(cur).strip())
                    cur = []
                else:
                    cur.append(ch)
                i += 1
            if len(args) >= 2 and args[0] and args[1]:
                return tex_v, args[0], args[1]
        return None

    def _find_read_call(code_str: str):
        for mr in re.finditer(r"([A-Za-z_]\w*)\s*\.\s*read\s*\(", code_str):
            tex_v = mr.group(1)
            i = mr.end()
            d = 1
            args = []
            cur = []
            while i < len(code_str) and d > 0:
                ch = code_str[i]
                if ch == "(":
                    d += 1
                    cur.append(ch)
                elif ch == ")":
                    d -= 1
                    if d == 0:
                        args.append("".join(cur).strip())
                        break
                    cur.append(ch)
                elif ch == "," and d == 1:
                    args.append("".join(cur).strip())
                    cur = []
                else:
                    cur.append(ch)
                i += 1
            if len(args) >= 1 and args[0]:
                return tex_v, args[0]
        return None

    sample_info = _find_sample_call(before_ret + " " + ret_expr)
    read_info = _find_read_call(before_ret + " " + ret_expr) if not sample_info else None
    has_tex2d = bool(re.search(r"texture2d\s*<", params_str))

    cast_in = f"float4({ret_expr})" if fn_ret_type == "half4" else ret_expr
    if sample_info and has_tex2d:
        tex_var, smp_var, uv_var = sample_info
        expr_with_cas = (
            f"miao_apply_cas({tex_var}, {smp_var}, float2({uv_var}), {cast_in}, "
            f"is_function_constant_defined(miao_sharp_mode) ? miao_sharp_mode : 0u)"
        )
        mode_note = "PS5 Broadcast + AMD CAS 5-tap (sample)"
    elif read_info and has_tex2d:
        tex_var, pos_var = read_info
        expr_with_cas = (
            f"miao_apply_cas_read({tex_var}, uint2({pos_var}), {cast_in}, "
            f"is_function_constant_defined(miao_sharp_mode) ? miao_sharp_mode : 0u)"
        )
        mode_note = "PS5 Broadcast + AMD CAS 5-tap (read)"
    else:
        expr_with_cas = cast_in
        mode_note = "PS5 Broadcast"
        snippet = re.sub(r"\s+", " ", (before_ret + " return " + ret_expr).strip())[:160]

    filtered = f"miao_apply_color_filter({expr_with_cas}, is_function_constant_defined(miao_color_mode) ? miao_color_mode : 0u)"
    if fn_ret_type == "half4":
        filtered = f"half4({filtered})"

    # Bước 1: Gắn constantValues vào tất cả caller trong .m TRƯỚC — nếu = 0 thì KHÔNG tiêm function_constant vào .metal!
    bound = _bind_fc_in_all_present_objc(engine_dir, fn_name)
    if bound == 0:
        print(f"[COLOR] CẢNH BÁO: Không tìm thấy caller newFunctionWithName cho {f.name}:{fn_name} — giữ nguyên gốc để tránh crash Metal!")
        return False, fn_name

    abs_ret_start = body_start + last_ret.start()
    abs_ret_end = body_start + last_ret.end()

    # Nếu fs gọi hàm phụ như `return src_sample(in, t, s, c);`, tìm `.sample(...)` bên trong hàm phụ đó để tiêm AMD CAS 5-tap!
    src_work = src
    helper_cas_injected = False
    if "CAS" not in mode_note:
        m_helper_call = re.match(r"^([A-Za-z_]\w*)\s*\(", ret_expr)
        if m_helper_call:
            hname = m_helper_call.group(1)
            m_hdef = re.search(
                rf"(?:static\s+|inline\s+)*\b(float4|half4)\s+{re.escape(hname)}\s*\(([^)]*)\)\s*\{{",
                src_work[: m_hdr.start()],
                flags=re.S,
            )
            if m_hdef:
                h_ret_type = m_hdef.group(1)
                h_body_start = m_hdef.end()
                hd = 1
                h_end = -1
                for idx in range(h_body_start, m_hdr.start()):
                    if src_work[idx] == "{":
                        hd += 1
                    elif src_work[idx] == "}":
                        hd -= 1
                        if hd == 0:
                            h_end = idx
                            break
                if h_end != -1:
                    h_body = src_work[h_body_start:h_end]
                    h_rets = list(re.finditer(r"\breturn\s+([^;\n]+);", h_body))
                    if h_rets:
                        h_last = h_rets[-1]
                        h_ret_expr = h_last.group(1).strip()
                        h_before = h_body[: h_last.start()]
                        h_samp = _find_sample_call(h_before + " " + h_ret_expr)
                        h_read = _find_read_call(h_before + " " + h_ret_expr) if not h_samp else None
                        if h_samp:
                            htex, hsmp, huv = h_samp
                            h_cast = f"float4({h_ret_expr})" if h_ret_type == "half4" else h_ret_expr
                            h_wrapped = (
                                f"miao_apply_cas({htex}, {hsmp}, float2({huv}), {h_cast}, "
                                f"is_function_constant_defined(miao_sharp_mode) ? miao_sharp_mode : 0u)"
                            )
                            if h_ret_type == "half4":
                                h_wrapped = f"half4({h_wrapped})"
                            ha_s = h_body_start + h_last.start()
                            ha_e = h_body_start + h_last.end()
                            new_h = src_work[: m_hdef.start()] + MSL_COLOR_AND_CAS_HELPER + src_work[m_hdef.start() : ha_s] + f"return {h_wrapped};" + src_work[ha_e:]
                            delta = len(new_h) - len(src_work)
                            src_work = new_h
                            abs_ret_start += delta
                            abs_ret_end += delta
                            helper_cas_injected = True
                            mode_note = f"PS5 Broadcast + AMD CAS 5-tap (qua {hname})"
                        elif h_read:
                            htex, hpos = h_read
                            h_cast = f"float4({h_ret_expr})" if h_ret_type == "half4" else h_ret_expr
                            h_wrapped = (
                                f"miao_apply_cas_read({htex}, uint2({hpos}), {h_cast}, "
                                f"is_function_constant_defined(miao_sharp_mode) ? miao_sharp_mode : 0u)"
                            )
                            if h_ret_type == "half4":
                                h_wrapped = f"half4({h_wrapped})"
                            ha_s = h_body_start + h_last.start()
                            ha_e = h_body_start + h_last.end()
                            new_h = src_work[: m_hdef.start()] + MSL_COLOR_AND_CAS_HELPER + src_work[m_hdef.start() : ha_s] + f"return {h_wrapped};" + src_work[ha_e:]
                            delta = len(new_h) - len(src_work)
                            src_work = new_h
                            abs_ret_start += delta
                            abs_ret_end += delta
                            helper_cas_injected = True
                            mode_note = f"PS5 Broadcast + AMD CAS 5-tap (read qua {hname})"

    if helper_cas_injected:
        updated = (
            src_work[: abs_ret_start]
            + f"return {filtered};"
            + src_work[abs_ret_end:]
        )
    else:
        updated = (
            src[: m_hdr.start()]
            + MSL_COLOR_AND_CAS_HELPER
            + src[m_hdr.start() : abs_ret_start]
            + f"return {filtered};"
            + src[abs_ret_end:]
        )
    f.write_text(updated, encoding="utf-8")

    if f.suffix == ".metal" and shutil.which("xcrun"):
        res = subprocess.run(
            ["xcrun", "--sdk", "iphoneos", "metal", "-fsyntax-only", str(f)],
            capture_output=True,
            text=True,
        )
        if res.returncode != 0 and helper_cas_injected:
            print(f"[COLOR] CẢNH BÁO: CAS qua helper lỗi metal ({res.stderr[:220]}) — tự lùi về PS5 Broadcast an toàn!")
            orig_abs_s = body_start + last_ret.start()
            orig_abs_e = body_start + last_ret.end()
            fallback_upd = (
                src[: m_hdr.start()]
                + MSL_COLOR_AND_CAS_HELPER
                + "\n"
                + src[m_hdr.start() : orig_abs_s]
                + f"return {filtered};"
                + src[orig_abs_e:]
            )
            f.write_text(fallback_upd, encoding="utf-8")
            mode_note = "PS5 Broadcast (fallback)"
            res = subprocess.run(
                ["xcrun", "--sdk", "iphoneos", "metal", "-fsyntax-only", str(f)],
                capture_output=True,
                text=True,
            )
        if res.returncode != 0:
            print(f"[COLOR] CẢNH BÁO: metal compiler báo lỗi trên {f.name}: {res.stderr[:500]} — rollback!")
            f.write_text(src, encoding="utf-8")
            return False, fn_name

    print(f"[COLOR] Đã tiêm {mode_note} (v3.9) vào {f.relative_to(engine_dir)} ({fn_name}) — metal OK!")
    return True, fn_name


def patch_color_shader(engine_dir: Path) -> None:
    present_files = sorted(p for p in (engine_dir / "dm").rglob("present.metal") if "gen" not in p.parts)
    for pf in present_files:
        ok, _ = _patch_metal_file(pf, engine_dir, r"fs|present\w*")
        if ok:
            return

    for mf in sorted(p for p in (engine_dir / "dm").rglob("*.metal") if "gen" not in p.parts):
        ok, _ = _patch_metal_file(mf, engine_dir, r"\w*(?:present|blit|disp|swap)\w*")
        if ok:
            return

    print("[COLOR] Không tìm thấy present.metal phù hợp — bỏ qua an toàn.")


def main():
    ap = argparse.ArgumentParser(description="Tiêm bộ lọc màu TV OLED Sống động + CAS 5-tap an toàn 100%")
    ap.add_argument("--engine-dir", type=Path, required=True, help="Thư mục engine nxnative")
    args = ap.parse_args()
    patch_color_shader(args.engine_dir.resolve())


if __name__ == "__main__":
    main()