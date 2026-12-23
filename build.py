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
LICENSE_NAMES = ("LICENSE*", "LICENCE*", "COPYING*", "NOTICE*")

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


def copy_licenses(source, out, depot_tools, destination, env):
    labels = run([depot_tool(depot_tools, "gn"), "desc", out, "//:v8_monolith", "deps", "--all"],
                 source, env, capture_output=True, encoding="utf-8").stdout
    folders = {source}
    for path in re.findall(r"^\s*//([^:\s]+)", labels, re.M):
        folder = source / path
        while folder != source:
            folders.add(folder)
            # サブフォルダに置かれたライセンスの探索
            if folder.parent.name == "third_party" and folder.is_dir():
                folders.update(child for child in folder.iterdir() if child.is_dir())
            folder = folder.parent
    files = {file for folder in folders for name in LICENSE_NAMES for file in folder.glob(name)}
    files.update(file for name in LICENSE_NAMES for file in (source / "src").rglob(name))
    for file in sorted(files):
        if file.is_file():
            target = destination / file.relative_to(source)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(file, target)


def make_package(source, out, target, depot_tools, package, env):
    if package.exists():
        shutil.rmtree(package)
    for header in (source / "include").rglob("*.h"):
        dest = package / "include" / header.relative_to(source / "include")
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(header, dest)
    shutil.copyfile(out / "gen/include/v8-gn.h", package / "include/v8-gn.h")
    (package / "lib").mkdir()
    shutil.copyfile(out / "obj" / target.library, package / "lib" / target.library)
    shutil.copyfile(out / "args.gn", package / "args.gn")
    shutil.copyfile(ROOT / "version.json", package / "version.json")
    copy_licenses(source, out, depot_tools, package / "licenses", env)


# Clang専用のpreserve_most呼び出し規約が残るとMSVCからcppgcをリンクできない
def disable_preserve_most(source):
    build_gn = source / "BUILD.gn"
    target = "enabled_external_defines =\n    enabled_external_v8_defines + enabled_external_cppgc_defines"
    text = build_gn.read_text(encoding="utf-8")
    if text.count(target) != 1:
        fail("Failed to locate enabled_external_defines in BUILD.gn.")
    replacement = f'{target} + [ "V8_DISABLE_PRESERVE_MOST=1" ]'
    build_gn.write_text(text.replace(target, replacement, 1), encoding="utf-8")


def check_package(package, work, target, vs_info, env):
    folder = work / "check"
    folder.mkdir(exist_ok=True)
    sample = ROOT / "check.cc"
    library = package / "lib" / target.library
    if vs_info is not None:
        _, vs_path = vs_info
        vcvars = vs_path / "VC/Auxiliary/Build/vcvars64.bat"
        executable = folder / "check.exe"
        run(f'call "{vcvars}" >nul && cl /nologo /std:c++20 /Zc:__cplusplus /EHsc /O2 /MT /DV8_GN_HEADER'
            f' /I"{package / "include"}" "{sample}" /Fe:"{executable}"'
            f' /link /WHOLEARCHIVE:"{library}" dbghelp.lib winmm.lib ws2_32.lib advapi32.lib bcrypt.lib',
            folder, env, shell=True)
    else:
        executable = folder / "check"
        run(["xcrun", "clang++", "-arch", target.clang_arch, "-std=c++20", "-O2", "-DV8_GN_HEADER",
             f"-I{package / 'include'}", sample, f"-Wl,-force_load,{library}",
             "-framework", "CoreFoundation", "-o", executable],
            folder, env)
    output = run([executable], folder, env, capture_output=True, encoding="utf-8").stdout
    if output.strip() != "OK":
        fail(f"The verification binary linked against the package printed unexpected output: {output!r}")


def make_archive(package, version, target_name):
    dist = ROOT / "dist"
    dist.mkdir(exist_ok=True)
    archive = Path(shutil.make_archive(str(dist / f"v8-{version}-{target_name}"), "zip", package))
    with archive.open("rb") as file:
        digest = hashlib.file_digest(file, "sha256").hexdigest()
    archive.with_name(archive.name + ".sha256").write_text(f"{digest}  {archive.name}\n", encoding="utf-8", newline="\n")
    print(f"{archive}\nsha256: {digest}")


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
    package = work / "package"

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
    make_package(source, out, target, depot_tools, package, env)
    check_package(package, work, target, vs_info, env)
    make_archive(package, pinned["version"], options.target)


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as error:
        fail(f"A command failed with exit code {error.returncode}.\n{error.stderr or ''}")
