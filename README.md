# iClicker Watch

A small GTK app that plays an alarm when the contents of your iClicker window change. It watches the entire selected application window, displays a landscape preview, and keeps chiming until you acknowledge or stop the alarm.

## Install the Flatpak

Download the `.flatpak` file from [Releases](https://github.com/kylewr/iclicker-watch/releases/latest), then install and launch it:

```sh
flatpak install --user ./iclicker-watch-0.1.1-x86_64.flatpak
flatpak run io.github.kylewr.IClickerWatch
```

If the GNOME 50 runtime is not installed, get it from your configured Flathub remote first with `flatpak install --user flathub org.gnome.Platform//50`. The application itself is distributed only through GitHub Releases, not an app repository.

You can also open the downloaded Flatpak in **GNOME Software** to see its icon, description, developer information, version, and **MIT** license before installing. It appears as **iClicker Watch** in your application launcher. Choose the window containing iClicker in GNOME's sharing dialog; monitoring begins automatically. **Acknowledge Alarm** silences the chime and uses the current window contents as the new baseline. **Stop** pauses monitoring; **Start** resumes it.

The Flatpak targets x86_64 Linux and GNOME Platform 50. A working ScreenCast portal with window capture and PipeWire is required. The selected window should remain open; minimization or locking may suspend captured updates on some desktops. Any visible UI change large enough to pass the built-in noise filter can trigger an alarm, including animations or blinking content. This is visual change detection, not recognition of a particular iClicker state.

Captured frames stay in memory. The sandbox has display/rendering and audio access, but no network or broad filesystem access. Screen capture is granted through the desktop portal.

## Run the Python file

On Fedora with GTK4, PyGObject, GStreamer's Python bindings, PipeWire's GStreamer source, NumPy, and OpenCV installed:

```sh
python3 iclicker_watch.py
python3 iclicker_watch.py --self-test
```

## Build the Flatpak

The build uses the Flatpak CLI and Python's standard library; no Flatpak Builder or SDK is needed because the app is Python and its native dependencies use pinned binary wheels. Install Flatpak and add Flathub first:

```sh
flatpak remote-add --user --if-not-exists flathub https://dl.flathub.org/repo/flathub.flatpakrepo
flatpak install --user flathub org.gnome.Platform//50
python3 tools/build_flatpak.py
```

The script verifies dependency SHA-256 hashes, stages desktop metadata and icons, generates the AppStream catalog and cached icons embedded in the standalone bundle, tests the app inside the GNOME runtime, and exports `dist/iclicker-watch-0.1.1-x86_64.flatpak` plus `dist/SHA256SUMS`. It uses an isolated build directory, which must not already exist; specify `--build-dir` for another build. Dependency wheels are cached in `.cache/wheels`. Builds need network access only to download those wheels and the runtime; `--offline` uses an existing wheel cache. No build files are installed on the host.

`flatpak/package.json` locks the runtime, Python ABI, architecture, and dependency URLs/hashes. The GNOME runtime receives its normal upstream updates; this is not a byte-for-byte reproducible build. NumPy and OpenCV retain their bundled license notices under the application library directory.

The CI build also runs `python3 tools/verify_bundle.py dist/*.flatpak` to confirm that the finished download embeds the description, developer, version, MIT license, and both preview icons. This optional inspection command requires PyGObject and the Flatpak 1.0 typelib on the build host.

## Release

Pushes to `main` and pull requests build and test the Flatpak and upload a workflow artifact. To release, update the version in the Python source, the AppStream release entry, and the changelog; commit those changes, create an annotated `vVERSION` tag, and push it. The tag workflow validates the version, builds and tests the bundle, and publishes a GitHub release with the Flatpak and checksums.

MIT license. This project is independent of iClicker and is not affiliated with its publisher.
