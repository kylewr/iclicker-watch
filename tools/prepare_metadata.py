#!/usr/bin/env python3
"""Prepare the catalog and icons which flatpak build-bundle embeds.

Run inside the GNOME runtime against the staged /app tree. Merely installing
share/metainfo/*.xml is insufficient for standalone .flatpak file metadata.
"""

from __future__ import annotations

import argparse
import configparser
import copy
import gzip
import struct
import xml.etree.ElementTree as ET
import zlib
from pathlib import Path


def write_png(pixbuf, destination: Path) -> None:
    """Encode RGB(A) pixels without invoking sandboxed image-loader helpers."""
    width, height = pixbuf.get_width(), pixbuf.get_height()
    channels = pixbuf.get_n_channels()
    if pixbuf.get_bits_per_sample() != 8 or channels not in (3, 4):
        raise ValueError("Expected an 8-bit RGB or RGBA icon")
    pixels = pixbuf.get_pixels()
    stride = pixbuf.get_rowstride()
    rows = b"".join(b"\0" + pixels[y * stride:y * stride + width * channels] for y in range(height))

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    header = struct.pack(">IIBBBBB", width, height, 8, 6 if channels == 4 else 2, 0, 0, 0)
    destination.write_bytes(
        b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prefix", type=Path, required=True)
    parser.add_argument("--app-id", required=True)
    parser.add_argument("--arch", required=True)
    parser.add_argument("--branch", required=True)
    parser.add_argument("--version", required=True)
    args = parser.parse_args()
    app_id = args.app_id
    share = args.prefix / "share"
    component = ET.parse(share / "metainfo" / f"{app_id}.metainfo.xml").getroot()
    if component.findtext("id") != app_id:
        raise ValueError("AppStream component ID does not match the application ID")
    if component.findtext("project_license") != "MIT":
        raise ValueError("The application license must be MIT")
    release = component.find("releases/release")
    if release is None or release.get("version") != args.version:
        raise ValueError("AppStream release version does not match the application version")
    if component.findtext("launchable") != f"{app_id}.desktop":
        raise ValueError("AppStream launcher does not match the desktop file")

    desktop = configparser.ConfigParser(interpolation=None)
    desktop.read(share / "applications" / f"{app_id}.desktop")
    component = copy.deepcopy(component)
    # Catalog data includes the desktop-file categories, the bundle ref, and
    # cached PNG icons. Leave the upstream MetaInfo file unchanged.
    for element in list(component):
        if element.tag in ("icon", "bundle", "categories"):
            component.remove(element)
    categories = ET.SubElement(component, "categories")
    for category in desktop["Desktop Entry"].get("Categories", "").split(";"):
        if category:
            ET.SubElement(categories, "category").text = category
    ET.SubElement(component, "bundle", type="flatpak").text = (
        f"app/{app_id}/{args.arch}/{args.branch}"
    )

    import gi

    gi.require_version("GdkPixbuf", "2.0")
    gi.require_version("Rsvg", "2.0")
    from gi.repository import GdkPixbuf, Rsvg

    svg = share / "icons" / "hicolor" / "scalable" / "apps" / f"{app_id}.svg"
    # Use librsvg directly; loading a file through GdkPixbuf can launch a
    # glycin subprocess which is unavailable inside a Flatpak build sandbox.
    source_icon = Rsvg.Handle.new_from_file(str(svg)).get_pixbuf()
    for size in (64, 128):
        pixbuf = source_icon.scale_simple(size, size, GdkPixbuf.InterpType.BILINEAR)
        icon_dir = share / "app-info" / "icons" / "flatpak" / f"{size}x{size}"
        icon_dir.mkdir(parents=True, exist_ok=True)
        png = icon_dir / f"{app_id}.png"
        write_png(pixbuf, png)
        desktop_icon_dir = share / "icons" / "hicolor" / f"{size}x{size}" / "apps"
        desktop_icon_dir.mkdir(parents=True, exist_ok=True)
        (desktop_icon_dir / png.name).write_bytes(png.read_bytes())
        ET.SubElement(component, "icon", type="cached", width=str(size), height=str(size)).text = png.name

    catalog = ET.Element("components", version="0.16", origin="flatpak")
    catalog.append(component)
    ET.indent(catalog)
    xml = ET.tostring(catalog, encoding="utf-8", xml_declaration=True)
    xml_dir = share / "app-info" / "xmls"
    xml_dir.mkdir(parents=True, exist_ok=True)
    (xml_dir / f"{app_id}.xml.gz").write_bytes(gzip.compress(xml, mtime=0))
    print(f"Prepared AppStream catalog, MIT license, and 64/128px icons for {app_id}")


if __name__ == "__main__":
    main()
