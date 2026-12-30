<p align="center"><img src="icon.svg" width="96" alt="Halo EQ"></p>

<h1 align="center">Halo EQ</h1>

<p align="center">Linux desktop PEQ app for TANCHJIM USB DSP dongles. No account required.</p>

![Main window](docs/main.png)

## What it does

- Native Qt6 desktop UI that adapts to your system/KDE theme palette with smooth, display-synced animations and low memory usage
- Full-width interactive frequency response graph with 5-band parametric EQ fader cards (peaking, low/high shelf, low-pass on band 5), Shift-drag fine control, scroll-for-Q, and Undo/Redo
- PipeWire Live Preview for TANCHJIM BUNNY DSP (`31b2:1112`) with A/B stock toggle, clickless crossfades, and stereo peak limiter
- Measured IEM response overlay (stock curve, applied EQ curve, and current dongle EQ), plus a smooth **EQ only** view toggle
- Multi-column preset browser with EQ sparklines, instant hybrid local + server search (`Ctrl+K`) across Official, Community, Games, Favorites, and Mine, plus automatic infinite scroll
- Server-side AutoEQ with quick target chips (`TANCHJIM`, `HARMAN2019`, `HARMAN2024-BETA`, `5128 DF`, `JM1 5128`, `ISO11904-1 DF`)
- Auto-preamp slider & clipping indicator, Flat reset, and mic gain control (-15 to +15 dB)
- TANCHJIM share codes and Equalizer APO / AutoEQ `ParametricEQ.txt` copy/paste and file import/export
- Optional Chinese-to-English preset name and description translation

| AutoEQ | Presets & instant search |
|---|---|
| ![AutoEQ](docs/autoeq.png) | ![Presets](docs/presets.png) |

## Supported devices

| Device | Status |
|---|---|
| TANCHJIM BUNNY DSP | Tested (EQ, low-pass, mic gain) |
| TANCHJIM ONE DSP, FISSION DSP | Same KT Micro register layout ([devicePEQ](https://github.com/jeromeof/devicePEQ)), untested |
| Other KT Micro USB `31b2` dongles | Read-only (browsing and AutoEQ only) |
| Space Pro, OLA II DSP, Stargate II, Bluetooth | Unsupported (different chip/protocol) |

Have another KT Micro dongle? Run `halo-eq --probe` (read-only, no PySide6 needed) and open an issue with the output.

## Install

```sh
curl -fsSL https://raw.githubusercontent.com/lanenur/halo-eq/master/install.sh | sh
```

Installs to `~/.local/share/halo-eq`, adds `~/.local/bin/halo-eq` and a desktop entry, sets up PySide6 (uses system PySide6 if present, otherwise creates a private venv), builds the PipeWire Live Preview LADSPA filter if `cc`/`gcc` is installed, and installs `/etc/udev/rules.d/70-ktmicro-dsp.rules`.

If you prefer your distro's Qt/PySide6 package over a venv, install it first:
- Fedora: `sudo dnf install python3-pyside6`
- Arch: `sudo pacman -S pyside6`
- openSUSE: `sudo zypper install python3-pyside6`
- Debian 13+ / Ubuntu 24.04+: `sudo apt install python3-pyside6.qtwidgets python3-pyside6.qtnetwork python3-pyside6.qtsvg`

If you skip udev setup (`--no-udev`), the app shows a **Grant USB access…** button that installs the rule via `pkexec`.

- **Update:** re-run the install command above.
- **Uninstall:** `~/.local/share/halo-eq/uninstall.sh` (or `curl -fsSL https://raw.githubusercontent.com/lanenur/halo-eq/master/install.sh | sh -s -- --uninstall`). Keeps `~/.config/halo-eq/`.

<details>
<summary>Install from a local clone or run directly</summary>

```sh
git clone https://github.com/lanenur/halo-eq.git && cd halo-eq
./install.sh
```

Flags: `--no-udev`, `--venv`, `--system`, `--uninstall`, `-y`.

Or run directly without installing: install `PySide6`, optionally build the Live Preview filter with `make preview` (needs `cc`/`gcc` and `make`), copy `70-ktmicro-dsp.rules` to `/etc/udev/rules.d/` (or click **Grant USB access…** in-app), and run `python3 halo_eq.py`.

</details>

## Usage

- Single-click loads a preset into the editor; double-click or **Apply to dongle** writes it to the dongle.
- Saved EQ lives on the dongle's flash, so it persists across PC, phone, and consoles.
- The dongle beeps and briefly reconnects after every hardware save.
- **Live Preview (PipeWire):** Toggle **Live Preview** to audition presets and graph edits in real time on the original BUNNY DSP (`31b2:1112`, Analog Stereo profile) via a temporary PipeWire filter-chain LADSPA plugin, with an **A/B: Stock** toggle. If the dongle currently holds a non-flat EQ, Halo EQ backs it up to `~/.config/halo-eq/preview-restore.json`, sets a flat baseline while previewing, and restores your backup when preview ends. Requires stock PipeWire filter-chain support and WirePlumber 0.5 smart filter routing.
- **Apply to dongle ●** indicates the editor differs from what is currently saved on the dongle.

## Safety & protocol notes

- Only EQ and mic gain registers are written (never firmware).
- Values are validated on connect and clamped before writing (freq 20-20000 Hz, gain ±12 dB, Q 0.1-10, preamp -12-0 dB).
- Writes are verified by read-back before sending commit (`0x53`); on mismatch, nothing is committed (replug to recover).
- First connect backs up the dongle's existing EQ into *Mine*. No-op writes are skipped.
- Talks directly to `/dev/hidraw*` (report `0x4B`, payload `reg 0 0 0 cmd 0 d0 d1 d2 d3`; `0x52` read, `0x57` write, `0x53` commit; bands at `0x26+2i`/`0x27+2i`, preamp `0x66`, mic `0x65`).
- Preset/AutoEQ API: `angelapi.tanchjim.com/api/v1/eqManage/`. No account login, no telemetry; network is only used for presets, AutoEQ curves, and optional Google Translate.
- Self-test: `halo-eq --selftest` (no PySide6 required).

## Files

| Data | Path |
|---|---|
| Custom presets | `~/.config/halo-eq/presets.json` |
| Favorites | `~/.config/halo-eq/favorites.json` |
| Settings | `~/.config/halo-eq/settings.json` |
| Live Preview backup | `~/.config/halo-eq/preview-restore.json` |
| AutoEQ curves / translation cache | `~/.cache/halo-eq/` |

## Credits & License

- [jeromeof/devicePEQ](https://github.com/jeromeof/devicePEQ) for KT Micro protocol documentation.
- Unofficial project, not affiliated with TANCHJIM. Use at your own risk.
- [MIT License](LICENSE)
