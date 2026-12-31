#!/usr/bin/env python3
"""Check the metadata GNOME Software can read from a finished .flatpak file.

Requires PyGObject and the Flatpak 1.0 typelib on the build host.
"""

import argparse
import gzip
import struct
import xml.etree.ElementTree as ET
from pathlib import Path

import gi
from build_flatpak import app_version

gi.require_version("Flatpak", "1.0")
from gi.repository import Flatpak, Gio


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bundle", type=Path)
    parser.add_argument("--expect-version", default=app_version())
    args = parser.parse_args()
    bundle = Flatpak.BundleRef.new(Gio.File.new_for_path(str(args.bundle.resolve())))
    appstream = bundle.get_appstream()
    if appstream is None:
        raise ValueError("The .flatpak has no embedded AppStream metadata")
    data = appstream.get_data()
    if data.startswith(b"\x1f\x8b"):
        data = gzip.decompress(data)
    root = ET.fromstring(data.rstrip(b"\0"))
    component = next((item for item in root.findall("component") if item.findtext("id") == bundle.get_name()), None)
    if component is None:
        raise ValueError("The embedded AppStream component ID does not match the bundle")
    for field in ("name", "summary", "description/p", "developer/name", "launchable"):
        if not component.findtext(field):
            raise ValueError(f"The embedded metadata is missing {field}")
    if component.findtext("project_license") != "MIT":
        raise ValueError("The embedded application license is not MIT")
    release = component.find("releases/release")
    version = args.expect_version.removeprefix("v")
    if release is None or release.get("version") != version:
        raise ValueError("The embedded release version does not match the expected version")
    for size in (64, 128):
        icon = bundle.get_icon(size)
        if icon is None:
            raise ValueError(f"The .flatpak is missing its embedded {size}px icon")
        pixels = icon.get_data()
        if not pixels.startswith(b"\x89PNG\r\n\x1a\n") or struct.unpack(">II", pixels[16:24]) != (size, size):
            raise ValueError(f"The embedded {size}px icon is not a correctly sized PNG")
    print(f"Bundle metadata verified: {component.findtext('name')} {version}; MIT; developer, description, and 64/128px icons present")


if __name__ == "__main__":
    main()
