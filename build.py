import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import NamedTuple


class Target(NamedTuple):
    host_os: str
    library: str
    clang_arch: str


ROOT = Path(__file__).resolve().parent
V8_URL = "https://chromium.googlesource.com/v8/v8.git"
DEPOT_TOOLS_URL = "https://chromium.googlesource.com/chromium/tools/depot_tools.git"
VS_YEARS = {"17": "2022", "18": "2026"}

TARGETS = {
    "windows-x64": Target("win32", "v8_monolith.lib", ""),
    "macos-arm64": Target("darwin", "libv8_monolith.a", "arm64"),
    "macos-x64": Target("darwin", "libv8_monolith.a", "x86_64"),
}

SKIPPED_DEPS = (
    "test/benchmarks/data",
    "test/mozilla/data",
    "test/test262/data",
)


def fail(message):
    sys.exit(f"error: {message}")


def run(command, cwd, env, **options):
    print(f"> {command if isinstance(command, str) else ' '.join(map(str, command))}", flush=True)
    return subprocess.run(command, cwd=cwd, env=env, check=True, **options)


def default_target():
    machine = platform.machine().lower()
    if sys.platform == "win32" and machine in ("amd64", "x86_64"):
        return "windows-x64"
    if sys.platform == "darwin":
        if machine == "arm64":
            return "macos-arm64"
        if machine == "x86_64":
            return "macos-x64"
    return None


def depot_tool(depot_tools, name):
    return depot_tools / (f"{name}.bat" if sys.platform == "win32" else name)


def find_visual_studio():
    vswhere = Path(os.environ["ProgramFiles(x86)"], "Microsoft Visual Studio/Installer/vswhere.exe")
    if not vswhere.exists():
        fail("Visual Studio is not installed.")
    output = subprocess.run(
        [vswhere, "-latest", "-products", "*", "-requires", "Microsoft.VisualStudio.Component.VC.Tools.x86.x64",
         "-format", "json", "-utf8"],
        check=True, capture_output=True, encoding="utf-8").stdout
    found = json.loads(output)
    if not found:
        fail("Visual Studio with the C++ x64 build tools is not installed.")
    year = VS_YEARS.get(found[0]["installationVersion"].split(".")[0])
    if not year:
        fail(f"Unsupported Visual Studio version: {found[0]['installationVersion']}.")
    return year, Path(found[0]["installationPath"])


def make_env(depot_tools, vs_info=None):
    env = os.environ.copy()
    env["PATH"] = f"{depot_tools}{os.pathsep}{env['PATH']}"
    env["DEPOT_TOOLS_UPDATE"] = "0"
    # 環境変数経由でビルド中のみ有効にするGit設定
    settings = {"core.autocrlf": "false"}
    if vs_info is not None:
        vs_year, vs_path = vs_info
        env["DEPOT_TOOLS_WIN_TOOLCHAIN"] = "0"
        env[f"vs{vs_year}_install"] = str(vs_path)
        settings["core.filemode"] = "false"
        settings["core.longpaths"] = "true"
    env["GIT_CONFIG_COUNT"] = str(len(settings))
    for i, (key, value) in enumerate(settings.items()):
        env[f"GIT_CONFIG_KEY_{i}"] = key
        env[f"GIT_CONFIG_VALUE_{i}"] = value
    return env


def fetch_depot_tools(path, commit, env):
    if not (path / ".git").exists():
        path.mkdir(parents=True, exist_ok=True)
        run(["git", "init", "-q"], path, env)
        run(["git", "remote", "add", "origin", DEPOT_TOOLS_URL], path, env)
    run(["git", "fetch", "-q", "--depth=1", "origin", commit], path, env)
    run(["git", "checkout", "-q", "--detach", commit], path, env)
    bootstrap = "bootstrap/win_tools.bat" if sys.platform == "win32" else "ensure_bootstrap"
    run([path / bootstrap], path, env)


def fetch_v8(work, depot_tools, commit, env):
    solution = {
        "name": "v8",
        "url": V8_URL,
        "deps_file": "DEPS",
        "managed": False,
        "custom_deps": {f"v8/{path}": None for path in SKIPPED_DEPS},
    }
    (work / ".gclient").write_text(f"solutions = [{solution!r}]\n", encoding="utf-8")
    run([depot_tool(depot_tools, "gclient"), "sync", "--reset", "--no-history", "--shallow", "-D", "--revision",
         f"v8@{commit}"],
        work, env)


def check_version(source, expected):
    header = (source / "include/v8-version.h").read_text(encoding="utf-8")
    parts = [re.search(rf"#define {name} (\d+)", header)[1]
             for name in ("V8_MAJOR_VERSION", "V8_MINOR_VERSION", "V8_BUILD_NUMBER", "V8_PATCH_LEVEL")]
    actual = ".".join(parts)
    if actual != expected:
        fail(f"version.json says {expected}, but the fetched source is {actual}.")


def check_windows_sdk(source):
    script = (source / "build/vs_toolchain.py").read_text(encoding="utf-8")
    version = re.search(r"^SDK_VERSION = '([\d.]+)'", script, re.M)[1]
    kits = Path(os.environ["ProgramFiles(x86)"], "Windows Kits/10")
    if not (kits / "Include" / version / "um/windows.h").exists():
        fail(f"Windows SDK {version} is required to build this V8 version.")


def version_key(version):
    parts = [int(x) for x in version.strip().split(".")]
    return tuple(parts + [0] * (3 - len(parts)))


def check_macos_sdk(source):
    overrides = (source / "build/config/mac/mac_sdk_overrides.gni").read_text(encoding="utf-8")
    required = re.search(r'mac_sdk_min\s*=\s*"([\d.]+)"', overrides)[1]
    try:
        result = subprocess.run(["xcrun", "--sdk", "macosx", "--show-sdk-version"],
                                capture_output=True, encoding="utf-8")
    except FileNotFoundError:
        fail("xcrun is not available; install Xcode.")
    if result.returncode != 0 or not result.stdout.strip():
        fail("Xcode with the macOS SDK is not installed.")
    actual = result.stdout.strip()
    if version_key(actual) < version_key(required):
        fail(f"macOS SDK {required} or newer is required to build this V8 version, but found {actual}.")


def build(source, out, target_name, depot_tools, env):
    out.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(ROOT / "args" / f"{target_name}.gn", out / "args.gn")
    run([depot_tool(depot_tools, "gn"), "gen", out], source, env)
    run([depot_tool(depot_tools, "autoninja"), "-C", out, "v8_monolith"], source, env)


def make_dist(out, target, version, target_name):
    dist = ROOT / "dist"
    if dist.exists():
        shutil.rmtree(dist)
    dist.mkdir()
    suffix = Path(target.library).suffix
    library = dist / f"v8-{version}-{target_name}{suffix}"
    gn_header = dist / f"v8-{version}-{target_name}-gn.h"
    shutil.copyfile(out / "obj" / target.library, library)
    shutil.copyfile(out / "gen/include/v8-gn.h", gn_header)
    for asset in (library, gn_header):
        with asset.open("rb") as file:
            digest = hashlib.file_digest(file, "sha256").hexdigest()
        asset.with_name(asset.name + ".sha256").write_text(f"{digest}  {asset.name}\n", encoding="utf-8", newline="\n")
        print(f"{asset}\nsha256: {digest}")
    return library, gn_header


# Clang専用のpreserve_most呼び出し規約が残るとMSVCからcppgcをリンクできない
def disable_preserve_most(source):
    build_gn = source / "BUILD.gn"
    target = "enabled_external_defines =\n    enabled_external_v8_defines + enabled_external_cppgc_defines"
    text = build_gn.read_text(encoding="utf-8")
    if text.count(target) != 1:
        fail("Failed to locate enabled_external_defines in BUILD.gn.")
    replacement = f'{target} + [ "V8_DISABLE_PRESERVE_MOST=1" ]'
    build_gn.write_text(text.replace(target, replacement, 1), encoding="utf-8")


def check_dist(source, library, gn_header, work, target, vs_info, env):
    folder = work / "check"
    if folder.exists():
        shutil.rmtree(folder)
    folder.mkdir()
    shutil.copyfile(gn_header, folder / "v8-gn.h")
    sample = ROOT / "check.cc"
    include = source / "include"
    if vs_info is not None:
        _, vs_path = vs_info
        vcvars = vs_path / "VC/Auxiliary/Build/vcvars64.bat"
        executable = folder / "check.exe"
        run(f'call "{vcvars}" >nul && cl /nologo /std:c++20 /Zc:__cplusplus /EHsc /O2 /MT /DV8_GN_HEADER'
            f' /I"{include}" /I"{folder}" "{sample}" /Fe:"{executable}"'
            f' /link /WHOLEARCHIVE:"{library}" dbghelp.lib winmm.lib ws2_32.lib advapi32.lib bcrypt.lib',
            folder, env, shell=True)
    else:
        executable = folder / "check"
        run(["xcrun", "clang++", "-arch", target.clang_arch, "-std=c++20", "-O2", "-DV8_GN_HEADER",
             f"-I{include}", f"-I{folder}", sample, f"-Wl,-force_load,{library}",
             "-framework", "CoreFoundation", "-o", executable],
            folder, env)
    output = run([executable], folder, env, capture_output=True, encoding="utf-8").stdout
    if output.strip() != "OK":
        fail(f"The verification binary linked against the library printed unexpected output: {output!r}")


def main():
    parser = argparse.ArgumentParser(description="Builds V8 as a static library from the official source.")
    parser.add_argument("--target", choices=tuple(TARGETS), default=default_target(),
                        help="target platform to build")
    parser.add_argument("--work", type=Path, default=ROOT / "work", help="folder for the source and build output")
    parser.add_argument("--fetch-only", action="store_true", help="fetch the source without building it")
    options = parser.parse_args()
    if sys.platform not in ("win32", "darwin"):
        fail("Only Windows and macOS hosts are supported.")
    if options.target is None:
        fail("Unsupported host architecture; specify --target explicitly.")
    target = TARGETS[options.target]
    if sys.platform != target.host_os:
        host_label = "Windows" if target.host_os == "win32" else "macOS"
        fail(f"Target {options.target} requires a {host_label} host.")

    pinned = json.loads((ROOT / "version.json").read_text(encoding="utf-8"))
    work = options.work.resolve()
    work.mkdir(parents=True, exist_ok=True)
    depot_tools = work / "depot_tools"
    source = work / "v8"
    out = source / "out" / options.target

    vs_info = find_visual_studio() if sys.platform == "win32" else None
    env = make_env(depot_tools, vs_info)
    fetch_depot_tools(depot_tools, pinned["depot_tools"], env)
    fetch_v8(work, depot_tools, pinned["commit"], env)
    check_version(source, pinned["version"])
    disable_preserve_most(source)
    if options.fetch_only:
        return
    if sys.platform == "win32":
        check_windows_sdk(source)
    else:
        check_macos_sdk(source)
    build(source, out, options.target, depot_tools, env)
    library, gn_header = make_dist(out, target, pinned["version"], options.target)
    check_dist(source, library, gn_header, work, target, vs_info, env)


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as error:
        fail(f"A command failed with exit code {error.returncode}.\n{error.stderr or ''}")
