#!/usr/bin/env python3
"""
miao_fast_repack_ipa.py — Rebuild ONLY the iOS host executable (DmIOS) from patched
LNPANDY/NX2Apple engine sources and transplant it into an existing EaSportsFc27.ipa!

Zero NSP downloads, zero 32 GB RomFS downloads, zero NSO rewrite, zero 7,873 shader recompiles.
Preserves 100% of the existing IPA's game modules, compiled shaders (msl/b-*.img), romfs.id,
Info.plist (Supabase Email Gate + copyright), custom background, and bundled squad save.
"""

import argparse
import os
import plistlib
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path


def run(cmd, cwd=None, env=None):
    print(f"[fast_repack] $ {' '.join(str(c) for c in cmd)}", flush=True)
    subprocess.run(cmd, cwd=cwd, env=env, check=True)


def find_app_dir(root: Path) -> Path:
    apps = sorted((root / "Payload").glob("*.app"))
    if not apps:
        raise SystemExit(f"[fast_repack] ERROR: No .app found inside {root}/Payload")
    return apps[0]


def inspect_app(app_dir: Path):
    plist_path = app_dir / "Info.plist"
    with open(plist_path, "rb") as f:
        info = plistlib.load(f)
    exec_name = info.get("CFBundleExecutable", "DmIOS")
    bundle_id = info.get("CFBundleIdentifier", "org.nxnative.0100c49025d3e000")
    print(f"[fast_repack] Existing app: {app_dir.name}, executable={exec_name}, bundle_id={bundle_id}")
    print("[fast_repack] Top-level contents of existing .app:")
    for item in sorted(app_dir.iterdir()):
        kind = "DIR " if item.is_dir() else "FILE"
        size = "" if item.is_dir() else f" ({item.stat().st_size / 1048576:.2f} MB)"
        print(f"  {kind} {item.name}{size}")
    return info, exec_name, bundle_id


def build_fresh_host_app(engine_dir: Path, game_id: str, work_dir: Path) -> Path:
    """
    Compile only the iOS host app (DmIOS) using the engine's own project generator + xcodebuild.
    """
    build_dir = work_dir / "host_build"
    build_dir.mkdir(parents=True, exist_ok=True)

    ios_dir = engine_dir / "dm" / "ios"
    gen_build = ios_dir / "tools" / "gen_build.py"
    game_py = engine_dir / "dm" / "games" / "game.py"

    # 1. Generate game_profile.h for 0100C49025D3E000
    gen_game_dir = engine_dir / "gen" / game_id
    gen_game_dir.mkdir(parents=True, exist_ok=True)
    if game_py.is_file():
        run(
            [sys.executable, str(game_py), "header", game_id, "-o", str(gen_game_dir / "game_profile.h")],
            cwd=str(engine_dir),
        )

    # 2. Build host MSL libraries (includes miao_color.py's present.metal!)
    host_msl_py = engine_dir / "dm" / "gfx" / "tools" / "host_msl.py"
    if host_msl_py.is_file():
        try:
            run([sys.executable, str(host_msl_py), "--platform", "ios"], cwd=str(engine_dir))
        except subprocess.CalledProcessError:
            print("[fast_repack] Note: host_msl.py direct call skipped (will let gen_build/xcodebuild handle it)")

    # 3. Generate Xcode project via gen_build.py or xcodegen
    env = os.environ.copy()
    env["GAME"] = game_id
    env["DM_GAME"] = game_id
    env["DM_COPY_ROMFS"] = "NO"

    xcodeproj = None
    if gen_build.is_file():
        # Inspect gen_build.py --help to pass compatible flags
        help_out = subprocess.run(
            [sys.executable, str(gen_build), "--help"],
            cwd=str(engine_dir),
            capture_output=True,
            text=True,
        ).stdout
        print(f"[fast_repack] gen_build.py --help:\n{help_out[:800]}")

        cmd = [sys.executable, str(gen_build)]
        if "--game" in help_out:
            cmd += ["--game", game_id]
        else:
            cmd += [game_id]
        if "--out" in help_out:
            cmd += ["--out", str(build_dir)]
        elif "--build-dir" in help_out:
            cmd += ["--build-dir", str(build_dir)]
        try:
            run(cmd, cwd=str(engine_dir), env=env)
        except subprocess.CalledProcessError:
            print("[fast_repack] gen_build.py direct invocation differed; falling back to xcodegen on dm/ios/project.yml")

    # Find or generate DmIOS.xcodeproj
    for cand in list(build_dir.rglob("*.xcodeproj")) + list(ios_dir.rglob("*.xcodeproj")):
        xcodeproj = cand
        break

    if xcodeproj is None:
        proj_yml = ios_dir / "project.yml"
        if not proj_yml.is_file():
            raise SystemExit(f"[fast_repack] ERROR: Neither DmIOS.xcodeproj nor {proj_yml} found!")
        run(["xcodegen", "generate", "--spec", str(proj_yml), "--project", str(build_dir)], cwd=str(ios_dir), env=env)
        cands = list(build_dir.glob("*.xcodeproj"))
        if not cands:
            raise SystemExit("[fast_repack] ERROR: xcodegen did not produce an .xcodeproj!")
        xcodeproj = cands[0]

    print(f"[fast_repack] Using Xcode project: {xcodeproj}")

    # 4. Run xcodebuild (Release, iphoneos, unsigned, no RomFS copy)
    symroot = build_dir / "sym"
    objroot = build_dir / "obj"
    scheme = xcodeproj.stem  # typically DmIOS

    # Discover actual scheme name via xcodebuild -list
    list_res = subprocess.run(
        ["xcodebuild", "-list", "-project", str(xcodeproj)],
        capture_output=True,
        text=True,
    )
    if list_res.returncode == 0:
        in_schemes = False
        for line in list_res.stdout.splitlines():
            s = line.strip()
            if s == "Schemes:":
                in_schemes = True
                continue
            if in_schemes and s:
                scheme = s
                break

    run(
        [
            "xcodebuild",
            "-project", str(xcodeproj),
            "-scheme", scheme,
            "-configuration", "Release",
            "-sdk", "iphoneos",
            "ARCHS=arm64",
            "ONLY_ACTIVE_ARCH=NO",
            "CODE_SIGNING_ALLOWED=NO",
            "CODE_SIGNING_REQUIRED=NO",
            "CODE_SIGN_IDENTITY=",
            f"SYMROOT={symroot}",
            f"OBJROOT={objroot}",
            f"DM_GAME={game_id}",
            "DM_COPY_ROMFS=NO",
            "build",
        ],
        cwd=str(engine_dir),
        env=env,
    )

    built_apps = list(symroot.rglob("*.app"))
    if not built_apps:
        raise SystemExit(f"[fast_repack] ERROR: No compiled .app found in {symroot}")
    return built_apps[0]


def main():
    ap = argparse.ArgumentParser(description="Fast-repack existing IPA with freshly compiled patched DmIOS host")
    ap.add_argument("--engine-dir", required=True, help="Path to patched NX2Apple/engine")
    ap.add_argument("--old-ipa", required=True, help="Path to existing EaSportsFc27.ipa")
    ap.add_argument("--out-ipa", required=True, help="Path for output patched .ipa")
    ap.add_argument("--entitlements", required=True, help="Path to ios_entitlements.plist")
    ap.add_argument("--game-id", default="0100C49025D3E000", help="Title ID (default: 0100C49025D3E000)")
    ap.add_argument("--work-dir", required=True, help="Temporary working directory")
    args = ap.parse_args()

    engine_dir = Path(args.engine_dir).resolve()
    old_ipa = Path(args.old_ipa).resolve()
    out_ipa = Path(args.out_ipa).resolve()
    entitlements = Path(args.entitlements).resolve()
    work_dir = Path(args.work_dir).resolve()
    work_dir.mkdir(parents=True, exist_ok=True)

    # 1. Unzip old IPA
    old_unpack = work_dir / "old_ipa"
    if old_unpack.exists():
        shutil.rmtree(old_unpack)
    old_unpack.mkdir(parents=True)
    run(["unzip", "-qo", str(old_ipa), "-d", str(old_unpack)])

    old_app = find_app_dir(old_unpack)
    _, old_exec_name, _ = inspect_app(old_app)
    old_bin = old_app / old_exec_name
    if not old_bin.is_file():
        raise SystemExit(f"[fast_repack] ERROR: Existing executable not found: {old_bin}")

    # 2. Build fresh host app from patched engine
    new_app = build_fresh_host_app(engine_dir, args.game_id, work_dir)
    with open(new_app / "Info.plist", "rb") as f:
        new_info = plistlib.load(f)
    new_exec_name = new_info.get("CFBundleExecutable", "DmIOS")
    new_bin = new_app / new_exec_name
    if not new_bin.is_file():
        raise SystemExit(f"[fast_repack] ERROR: Newly compiled executable not found: {new_bin}")

    # Verify architecture is arm64 Mach-O
    file_out = subprocess.run(["file", str(new_bin)], capture_output=True, text=True, check=True).stdout.strip()
    print(f"[fast_repack] New binary: {file_out}")
    if "arm64" not in file_out:
        raise SystemExit(f"[fast_repack] ERROR: Built binary is not arm64: {file_out}")

    # 3. Transplant ONLY the host executable (and host default.metallib if rebuilt)
    old_size_mb = old_bin.stat().st_size / 1048576
    new_size_mb = new_bin.stat().st_size / 1048576
    print(f"[fast_repack] Swapping host executable: {old_exec_name} ({old_size_mb:.2f} MB -> {new_size_mb:.2f} MB)")
    shutil.copy2(new_bin, old_bin)
    os.chmod(old_bin, 0o755)

    for metallib in new_app.glob("*.metallib"):
        dst_ml = old_app / metallib.name
        print(f"[fast_repack] Updating host metallib: {metallib.name}")
        shutil.copy2(metallib, dst_ml)

    # 4. Re-sign ad-hoc with full RAM entitlements (preserving all game data, shaders, romfs.id, Info.plist)
    run([
        "codesign", "--force", "--sign", "-",
        "--entitlements", str(entitlements),
        "--generate-entitlement-der",
        "--timestamp=none",
        str(old_app),
    ])

    # 5. Pack final IPA
    out_ipa.parent.mkdir(parents=True, exist_ok=True)
    if out_ipa.exists():
        out_ipa.unlink()
    run(["zip", "-qry", str(out_ipa), "Payload"], cwd=str(old_unpack))
    print(f"[fast_repack] SUCCESS: {out_ipa} ({out_ipa.stat().st_size / 1048576:.1f} MB)")


if __name__ == "__main__":
    main()