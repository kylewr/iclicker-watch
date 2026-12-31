#!/usr/bin/env python3
"""Build the x86_64 Flatpak using only Python, Flatpak, and the GNOME runtime."""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import platform
import shutil
import subprocess
import sys
import urllib.request
import zipfile
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent


def run(*command: str) -> None:
    print("+", " ".join(command), flush=True)
    subprocess.run(command, cwd=ROOT, check=True)


def app_version() -> str:
    tree = ast.parse((ROOT / "iclicker_watch.py").read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "VERSION" for target in node.targets
        ):
            return str(ast.literal_eval(node.value))
    raise ValueError("Application VERSION was not found")


def digest(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def dependency_wheel(item: dict[str, str], cache: Path, offline: bool) -> Path:
    destination = cache / item["filename"]
    if destination.exists():
        if digest(destination) != item["sha256"]:
            raise ValueError(f"Cached wheel has an incorrect checksum: {destination}")
        return destination
    if offline:
        raise ValueError(f"Missing cached dependency in offline mode: {destination.name}")
    print(f"Downloading {destination.name}", flush=True)
    temporary = destination.with_suffix(".part")
    request = urllib.request.Request(item["url"], headers={"User-Agent": "iclicker-watch-build/0.1"})
    with urllib.request.urlopen(request, timeout=120) as response, temporary.open("wb") as handle:
        shutil.copyfileobj(response, handle)
    if digest(temporary) != item["sha256"]:
        raise ValueError(f"Downloaded wheel has an incorrect checksum: {destination.name}")
    temporary.replace(destination)
    return destination


def install_wheel(wheel: Path, destination: Path) -> None:
    # These pinned wheels contain importable packages/shared libraries, not
    # application entry points. Keep their dist-info and license notices too.
    with zipfile.ZipFile(wheel) as archive:
        for member in archive.infolist():
            target = (destination / member.filename).resolve()
            if not target.is_relative_to(destination.resolve()):
                raise ValueError(f"Unsafe wheel member: {member.filename}")
        archive.extractall(destination)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--build-dir", type=Path, default=ROOT / "build" / "flatpak")
    parser.add_argument("--output-dir", type=Path, default=ROOT / "dist")
    parser.add_argument("--cache-dir", type=Path, default=ROOT / ".cache" / "wheels")
    parser.add_argument("--offline", action="store_true")
    parser.add_argument("--expect-version", help="require this version (or vVERSION tag)")
    args = parser.parse_args()
    if shutil.which("flatpak") is None:
        parser.error("Install the Flatpak CLI before building")
    package = json.loads((ROOT / "flatpak" / "package.json").read_text(encoding="utf-8"))
    if platform.machine() != package["arch"]:
        parser.error(f"This release supports {package['arch']} builds only")
    version = app_version()
    if args.expect_version and args.expect_version.removeprefix("v") != version:
        parser.error(f"Release tag does not match application version {version}")
    build = args.build_dir.resolve()
    if build.exists():
        parser.error(f"Build directory already exists; use a fresh --build-dir: {build}")
    cache = args.cache_dir.resolve()
    output = args.output_dir.resolve()
    for directory in (cache, output, build.parent):
        directory.mkdir(parents=True, exist_ok=True)
    wheels = [dependency_wheel(item, cache, args.offline) for item in package["dependencies"]]
    app_id = package["app_id"]
    runtime = package["runtime"]
    # The runtime itself is sufficient as the build environment: Python/native
    # wheels require no compiler, pip, extra SDK, or writable /usr.
    run("flatpak", "build-init", f"--arch={package['arch']}", str(build), app_id,
        runtime, runtime, package["runtime_version"])
    files = build / "files"
    site_packages = files / "lib" / f"python{package['python_version']}" / "site-packages"
    site_packages.mkdir(parents=True)
    for wheel in wheels:
        install_wheel(wheel, site_packages)
    source_dir = files / "share" / "iclicker-watch"
    source_dir.mkdir(parents=True)
    shutil.copy2(ROOT / "iclicker_watch.py", source_dir / "iclicker_watch.py")
    (files / "bin").mkdir()
    launcher = files / "bin" / "iclicker-watch"
    launcher.write_text(
        '#!/bin/sh\nexec /usr/bin/python3 /app/share/iclicker-watch/iclicker_watch.py "$@"\n',
        encoding="utf-8",
    )
    launcher.chmod(0o755)
    data_targets = {
        f"{app_id}.desktop": files / "share" / "applications",
        f"{app_id}.metainfo.xml": files / "share" / "metainfo",
        f"{app_id}.svg": files / "share" / "icons" / "hicolor" / "scalable" / "apps",
    }
    for filename, directory in data_targets.items():
        directory.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / "data" / filename, directory / filename)
    license_dir = files / "share" / "licenses" / app_id
    license_dir.mkdir(parents=True)
    shutil.copy2(ROOT / "LICENSE", license_dir / "LICENSE")

    # flatpak build-bundle reads catalog XML and PNGs from share/app-info;
    # a raw share/metainfo file alone does not appear in GNOME Software.
    helper = source_dir / "_prepare_metadata.py"
    shutil.copy2(ROOT / "tools" / "prepare_metadata.py", helper)
    run("flatpak", "build", str(build), "python3", "/app/share/iclicker-watch/_prepare_metadata.py",
        "--prefix", "/app", "--app-id", app_id, "--arch", package["arch"],
        "--branch", package["branch"], "--version", version)
    helper.unlink()

    pythonpath = f"/app/lib/python{package['python_version']}/site-packages"
    run("flatpak", "build", f"--env=PYTHONPATH={pythonpath}", str(build),
        "python3", "/app/share/iclicker-watch/iclicker_watch.py", "--self-test")
    run("flatpak", "build", f"--env=PYTHONPATH={pythonpath}", str(build), "python3", "-c",
        "import gi; gi.require_version('Gst', '1.0'); gi.require_version('Gtk', '4.0'); "
        "from gi.repository import Gst, Gtk; Gst.init(None); "
        "required = ('pipewiresrc', 'appsink', 'appsrc', 'videoconvert', 'audioconvert', "
        "'audioresample', 'autoaudiosink', 'pulsesink'); "
        "missing = [name for name in required if Gst.ElementFactory.find(name) is None]; "
        "assert not missing, missing; print('GTK and GStreamer runtime checks passed')")
    run("flatpak", "build-finish", "--command=iclicker-watch", "--socket=wayland",
        "--socket=fallback-x11", "--share=ipc", "--device=dri", "--socket=pulseaudio",
        f"--env=PYTHONPATH={pythonpath}", str(build))
    repository = build.parent / f"{build.name}-repo"
    run("flatpak", "build-export", str(repository), str(build), package["branch"])
    bundle = output / f"iclicker-watch-{version}-{package['arch']}.flatpak"
    run("flatpak", "build-bundle", str(repository), str(bundle), app_id, package["branch"])
    (output / "SHA256SUMS").write_text(f"{digest(bundle)}  {bundle.name}\n", encoding="utf-8")
    print(f"\nBuilt and tested {bundle}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (ValueError, OSError, subprocess.CalledProcessError) as error:
        print(f"Build failed: {error}", file=sys.stderr)
        raise SystemExit(1)
