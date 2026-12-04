# Changelog

## 0.1.0 — 2026-12-04

- Monitor the entire application window selected through the desktop portal.
- Start monitoring automatically with a landscape live preview.
- Repeat the built-in chime every two seconds until acknowledged or stopped.
- Reset the baseline when the shared window is resized.
- Ship an x86_64 Flatpak with GNOME launcher integration and bundled image-analysis dependencies.

## Installation

Download `iclicker-watch-0.1.0-x86_64.flatpak` and `SHA256SUMS` from this release.

```sh
sha256sum --check SHA256SUMS
flatpak install --user ./iclicker-watch-0.1.0-x86_64.flatpak
flatpak run io.github.kylewr.IClickerWatch
```

Select the iClicker application window in the sharing dialog. Monitoring starts automatically. Use **Acknowledge Alarm** to silence an alarm and resume watching, or **Stop** to pause.

Requires a Linux desktop with a working window-sharing portal and PipeWire. If needed, install the runtime first with `flatpak install --user flathub org.gnome.Platform//50`. The application is distributed only as a GitHub release download. Window minimization or desktop locking may pause captured updates depending on the compositor.
