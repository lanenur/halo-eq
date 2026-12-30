#!/bin/sh
# Halo EQ installer, updater, and uninstaller for Linux.
#
# Quick install / update:
#   curl -fsSL https://raw.githubusercontent.com/lanenur/halo-eq/master/install.sh | sh
#
# Local install (from a cloned repo):
#   ./install.sh
#
# Uninstall:
#   ~/.local/share/halo-eq/uninstall.sh
#   curl -fsSL https://raw.githubusercontent.com/lanenur/halo-eq/master/install.sh | sh -s -- --uninstall

set -eu

REPO="${HALO_EQ_REPO:-lanenur/halo-eq}"
REF="${HALO_EQ_REF:-master}"
RAW_BASE="https://raw.githubusercontent.com/$REPO/$REF"

DATA_HOME="${XDG_DATA_HOME:-$HOME/.local/share}"
CONFIG_HOME="${XDG_CONFIG_HOME:-$HOME/.config}"
CACHE_HOME="${XDG_CACHE_HOME:-$HOME/.cache}"

APP_DIR="$DATA_HOME/halo-eq"
VENV_DIR="$APP_DIR/venv"
BIN_DIR="$HOME/.local/bin"
BIN_PATH="$BIN_DIR/halo-eq"
DESKTOP_DIR="$DATA_HOME/applications"
DESKTOP_PATH="$DESKTOP_DIR/halo-eq.desktop"
ICON_DIR="$DATA_HOME/icons/hicolor/scalable/apps"
ICON_PATH="$ICON_DIR/halo-eq.svg"
UDEV_DEST="/etc/udev/rules.d/70-ktmicro-dsp.rules"

ACTION="install"
PY_MODE="auto"
SKIP_UDEV=0
ASSUME_YES=0
TMP_DIR=""
SRC_DIR=""
PYTHON_BIN=""
USED_VENV=0

if [ -t 1 ] && [ -z "${NO_COLOR:-}" ]; then
    C_BLUE='\033[1;34m'
    C_GREEN='\033[1;32m'
    C_YELLOW='\033[1;33m'
    C_RED='\033[1;31m'
    C_DIM='\033[2m'
    C_RESET='\033[0m'
else
    C_BLUE=''
    C_GREEN=''
    C_YELLOW=''
    C_RED=''
    C_DIM=''
    C_RESET=''
fi

info() { printf '%b==>%b %s\n' "$C_BLUE" "$C_RESET" "$1"; }
ok()   { printf '%b✓%b %s\n' "$C_GREEN" "$C_RESET" "$1"; }
warn() { printf '%b!%b %s\n' "$C_YELLOW" "$C_RESET" "$1" >&2; }
die()  { printf '%b✗%b %s\n' "$C_RED" "$C_RESET" "$1" >&2; exit 1; }

cleanup() {
    if [ -n "$TMP_DIR" ] && [ -d "$TMP_DIR" ]; then
        rm -rf "$TMP_DIR"
    fi
}
trap cleanup EXIT INT TERM

usage() {
    cat <<'EOF'
Halo EQ installer for Linux

Usage:
  install.sh [options]

Options:
  --uninstall   Remove Halo EQ (keeps your presets & settings in ~/.config/halo-eq)
  --no-udev     Skip installing /etc/udev/rules.d/70-ktmicro-dsp.rules
  --venv        Force a private Python virtual environment for PySide6
  --system      Require system python3 with PySide6 (do not create a venv)
  -y, --yes     Non-interactive mode (accept default prompts)
  -h, --help    Show this help
EOF
}

sh_quote() {
    printf '%s' "$1" | sed "s/'/'\\\\''/g; 1s/^/'/; \$s/\$/'/"
}

desktop_quote() {
    case "$1" in
        *[[:space:]\"\'\\\$]*)
            printf '"%s"' "$(printf '%s' "$1" | sed 's/\\/\\\\/g; s/"/\\"/g; s/\$/\\$/g')"
            ;;
        *)
            printf '%s' "$1"
            ;;
    esac
}

prompt_yn() {
    prompt_msg="$1"
    default_ans="$2"
    if [ "$ASSUME_YES" -eq 1 ]; then
        [ "$default_ans" = "y" ]
        return
    fi
    if [ -t 0 ]; then
        printf '%s ' "$prompt_msg"
        IFS= read -r ans || ans=""
    elif [ -r /dev/tty ]; then
        printf '%s ' "$prompt_msg" > /dev/tty
        IFS= read -r ans < /dev/tty || ans=""
    else
        [ "$default_ans" = "y" ]
        return
    fi
    case "$ans" in
        [Yy]|[Yy][Ee][Ss]) return 0 ;;
        [Nn]|[Nn][Oo])     return 1 ;;
        "")                [ "$default_ans" = "y" ]; return ;;
        *)                 return 1 ;;
    esac
}

run_as_root() {
    root_cmd="$1"
    if [ "$(id -u)" -eq 0 ]; then
        sh -c "$root_cmd"
        return
    fi
    if command -v sudo >/dev/null 2>&1; then
        if sudo -n true 2>/dev/null; then
            sudo sh -c "$root_cmd"
            return
        elif [ -t 0 ]; then
            sudo sh -c "$root_cmd"
            return
        elif [ -r /dev/tty ]; then
            sudo sh -c "$root_cmd" < /dev/tty
            return
        fi
    fi
    if command -v doas >/dev/null 2>&1; then
        if [ -t 0 ]; then
            doas sh -c "$root_cmd"
            return
        elif [ -r /dev/tty ]; then
            doas sh -c "$root_cmd" < /dev/tty
            return
        fi
    fi
    if command -v pkexec >/dev/null 2>&1 && [ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ]; then
        pkexec sh -c "$root_cmd"
        return
    fi
    return 1
}

fetch_file() {
    url="$1"
    dest="$2"
    if command -v curl >/dev/null 2>&1; then
        curl -fsSL "$url" -o "$dest"
    elif command -v wget >/dev/null 2>&1; then
        wget -qO "$dest" "$url"
    elif command -v python3 >/dev/null 2>&1; then
        python3 -c 'import sys, urllib.request; urllib.request.urlretrieve(sys.argv[1], sys.argv[2])' "$url" "$dest"
    else
        die "Need curl, wget, or python3 to download Halo EQ."
    fi
}

print_distro_hint() {
    os_id=""
    os_like=""
    if [ -r /etc/os-release ]; then
        os_id=$(sed -n 's/^ID=//p' /etc/os-release | head -n 1 | tr -d '"')
        os_like=$(sed -n 's/^ID_LIKE=//p' /etc/os-release | head -n 1 | tr -d '"')
    fi
    case " $os_id $os_like " in
        *" fedora "*|*" rhel "*|*" centos "*)
            printf '  Fedora / RHEL:  sudo dnf install python3-pyside6\n' >&2
            ;;
        *" arch "*|*" manjaro "*|*" endeavouros "*|*" cachyos "*)
            printf '  Arch Linux:     sudo pacman -S pyside6\n' >&2
            ;;
        *" opensuse "*|*" suse "*)
            printf '  openSUSE:       sudo zypper install python3-pyside6\n' >&2
            ;;
        *" debian "*|*" ubuntu "*|*" linuxmint "*|*" pop "*)
            printf '  Debian/Ubuntu:  sudo apt install python3-venv\n' >&2
            printf '  (or Ubuntu 24.04+/Debian 13+: sudo apt install python3-pyside6.qtwidgets python3-pyside6.qtnetwork python3-pyside6.qtsvg)\n' >&2
            ;;
        *)
            printf '  Install python3-pyside6 (or python3-venv) via your distro package manager, then re-run this installer.\n' >&2
            ;;
    esac
}

has_pyside6() {
    "$1" -c 'import PySide6.QtCore, PySide6.QtGui, PySide6.QtNetwork, PySide6.QtSvg, PySide6.QtWidgets' >/dev/null 2>&1
}

resolve_sources() {
    local_dir=""
    case "$0" in
        *install.sh)
            if [ -f "$0" ]; then
                local_dir=$(cd "$(dirname "$0")" && pwd)
            fi
            ;;
    esac
    if [ -n "$local_dir" ] \
        && [ -f "$local_dir/halo_eq.py" ] \
        && [ -f "$local_dir/icon.svg" ] \
        && [ -f "$local_dir/70-ktmicro-dsp.rules" ]; then
        SRC_DIR="$local_dir"
        info "Installing from local directory: $SRC_DIR"
        return
    fi

    TMP_DIR=$(mktemp -d "${TMPDIR:-/tmp}/halo-eq-install.XXXXXX")
    SRC_DIR="$TMP_DIR"
    info "Downloading Halo EQ from github.com/$REPO ($REF)..."
    fetch_file "$RAW_BASE/halo_eq.py" "$SRC_DIR/halo_eq.py" \
        || die "Could not download halo_eq.py from $RAW_BASE"
    fetch_file "$RAW_BASE/icon.svg" "$SRC_DIR/icon.svg" \
        || die "Could not download icon.svg from $RAW_BASE"
    fetch_file "$RAW_BASE/70-ktmicro-dsp.rules" "$SRC_DIR/70-ktmicro-dsp.rules" \
        || die "Could not download 70-ktmicro-dsp.rules from $RAW_BASE"
    mkdir -p "$SRC_DIR/preview"
    for pfile in __init__.py eq.c metadata.py pipewire.py; do
        fetch_file "$RAW_BASE/preview/$pfile" "$SRC_DIR/preview/$pfile" \
            || warn "Could not download preview/$pfile (Live Preview will be unavailable)."
    done

    head -n 1 "$SRC_DIR/halo_eq.py" | grep -q 'python3' \
        || die "Downloaded halo_eq.py does not look valid."
}

create_venv() {
    rm -rf "$VENV_DIR"
    mkdir -p "$APP_DIR"
    USED_VENV=1

    if command -v uv >/dev/null 2>&1; then
        info "Creating private virtual environment and installing PySide6-Essentials with uv..."
        if uv venv "$VENV_DIR" && uv pip install --python "$VENV_DIR/bin/python" PySide6-Essentials; then
            PYTHON_BIN="$VENV_DIR/bin/python"
            return
        fi
        warn "uv setup failed; falling back to python3 -m venv..."
        rm -rf "$VENV_DIR"
    fi

    info "Creating private virtual environment in $VENV_DIR..."
    if ! python3 -m venv "$VENV_DIR"; then
        rm -rf "$VENV_DIR"
        printf '\n' >&2
        warn "Could not create a Python virtual environment (ensurepip/python3-venv may be missing)."
        printf 'Install one of the following and re-run the installer:\n' >&2
        print_distro_hint
        exit 1
    fi

    info "Installing PySide6-Essentials (~85 MB, downloaded once)..."
    if ! "$VENV_DIR/bin/pip" install --disable-pip-version-check PySide6-Essentials; then
        warn "PySide6-Essentials install failed; trying full PySide6 package..."
        if ! "$VENV_DIR/bin/pip" install --disable-pip-version-check PySide6; then
            rm -rf "$VENV_DIR"
            printf '\n' >&2
            warn "Could not install PySide6 via pip."
            printf 'You can install your distro package instead, then re-run this installer:\n' >&2
            print_distro_hint
            exit 1
        fi
    fi

    PYTHON_BIN="$VENV_DIR/bin/python"
}

setup_python() {
    command -v python3 >/dev/null 2>&1 || die "python3 is required (Python 3.9+)."
    python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' \
        || die "Python 3.9 or newer is required (found: $(python3 --version 2>&1))."

    sys_py=$(command -v python3)

    if [ "$PY_MODE" = "system" ]; then
        if has_pyside6 "$sys_py"; then
            PYTHON_BIN="$sys_py"
            ok "Using system Python with PySide6 ($PYTHON_BIN)."
            return
        fi
        warn "System python3 does not have PySide6 installed."
        printf 'Install it with:\n' >&2
        print_distro_hint
        exit 1
    fi

    if [ "$PY_MODE" = "auto" ] && has_pyside6 "$sys_py"; then
        PYTHON_BIN="$sys_py"
        ok "Using system Python with PySide6 ($PYTHON_BIN)."
        return
    fi

    if [ -x "$VENV_DIR/bin/python" ] && has_pyside6 "$VENV_DIR/bin/python"; then
        PYTHON_BIN="$VENV_DIR/bin/python"
        USED_VENV=1
        ok "Reusing existing virtual environment ($VENV_DIR)."
        return
    fi

    create_venv
    has_pyside6 "$PYTHON_BIN" || die "PySide6 was installed but failed to import."
    ok "Installed PySide6 in $VENV_DIR."

    if [ "$USED_VENV" -eq 1 ] && [ -n "${DISPLAY:-}" ] && command -v ldconfig >/dev/null 2>&1; then
        if ! ldconfig -p 2>/dev/null | grep -q 'libxcb-cursor\.so\.0'; then
            warn "Note: Qt 6 from pip on X11 may require libxcb-cursor0 (on Debian/Ubuntu: sudo apt install libxcb-cursor0)."
        fi
    fi
}

write_uninstaller() {
    cat > "$APP_DIR/uninstall.sh" <<'EOF'
#!/bin/sh
# Halo EQ uninstaller
set -eu

DATA_HOME="${XDG_DATA_HOME:-$HOME/.local/share}"
CONFIG_HOME="${XDG_CONFIG_HOME:-$HOME/.config}"
CACHE_HOME="${XDG_CACHE_HOME:-$HOME/.cache}"
APP_DIR="$DATA_HOME/halo-eq"
BIN_PATH="$HOME/.local/bin/halo-eq"
DESKTOP_DIR="$DATA_HOME/applications"
DESKTOP_PATH="$DESKTOP_DIR/halo-eq.desktop"
ICON_DIR="$DATA_HOME/icons/hicolor/scalable/apps"
ICON_PATH="$ICON_DIR/halo-eq.svg"
UDEV_DEST="/etc/udev/rules.d/70-ktmicro-dsp.rules"

ASSUME_YES=0
REMOVE_UDEV=0
KEEP_UDEV=0
for arg in "$@"; do
    case "$arg" in
        -y|--yes)              ASSUME_YES=1 ;;
        --remove-udev)         REMOVE_UDEV=1 ;;
        --keep-udev|--no-udev) KEEP_UDEV=1 ;;
        -h|--help)
            echo "Usage: uninstall.sh [--yes] [--remove-udev | --keep-udev]"
            exit 0
            ;;
    esac
done

rm -f "$BIN_PATH" "$DESKTOP_PATH" "$ICON_PATH"
rm -rf "$APP_DIR"
update-desktop-database "$DESKTOP_DIR" >/dev/null 2>&1 || true
gtk-update-icon-cache -f -t "$DATA_HOME/icons/hicolor" >/dev/null 2>&1 || true
echo "Removed Halo EQ app, launcher, icon and desktop entry."

if [ "$KEEP_UDEV" -eq 0 ] && [ -f "$UDEV_DEST" ]; then
    do_rm=0
    if [ "$REMOVE_UDEV" -eq 1 ]; then
        do_rm=1
    elif [ "$ASSUME_YES" -eq 0 ]; then
        if [ -t 0 ]; then
            printf 'Also remove USB udev rule (%s)? [y/N] ' "$UDEV_DEST"
            IFS= read -r ans || ans=""
            case "$ans" in [Yy]|[Yy][Ee][Ss]) do_rm=1 ;; esac
        elif [ -r /dev/tty ]; then
            printf 'Also remove USB udev rule (%s)? [y/N] ' "$UDEV_DEST" > /dev/tty
            IFS= read -r ans < /dev/tty || ans=""
            case "$ans" in [Yy]|[Yy][Ee][Ss]) do_rm=1 ;; esac
        fi
    fi
    if [ "$do_rm" -eq 1 ]; then
        cmd='PATH=/usr/sbin:/sbin:$PATH; rm -f /etc/udev/rules.d/70-ktmicro-dsp.rules && { udevadm control --reload-rules >/dev/null 2>&1 || true; }'
        removed=0
        if [ "$(id -u)" -eq 0 ]; then
            sh -c "$cmd" && removed=1 || true
        elif command -v sudo >/dev/null 2>&1; then
            if sudo -n true 2>/dev/null; then
                sudo sh -c "$cmd" && removed=1 || true
            elif [ -t 0 ]; then
                sudo sh -c "$cmd" && removed=1 || true
            elif [ -r /dev/tty ]; then
                sudo sh -c "$cmd" < /dev/tty && removed=1 || true
            fi
        elif command -v doas >/dev/null 2>&1; then
            if [ -t 0 ]; then
                doas sh -c "$cmd" && removed=1 || true
            elif [ -r /dev/tty ]; then
                doas sh -c "$cmd" < /dev/tty && removed=1 || true
            fi
        elif command -v pkexec >/dev/null 2>&1 && [ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ]; then
            pkexec sh -c "$cmd" && removed=1 || true
        fi
        if [ "$removed" -eq 1 ]; then
            echo "Removed $UDEV_DEST."
        else
            echo "Could not remove $UDEV_DEST automatically. Remove it with: sudo rm -f $UDEV_DEST" >&2
        fi
    fi
fi

echo "Your presets, favorites and settings were kept in $CONFIG_HOME/halo-eq (cache in $CACHE_HOME/halo-eq)."
EOF
    chmod 755 "$APP_DIR/uninstall.sh"
}

install_files() {
    info "Installing Halo EQ to $APP_DIR..."
    mkdir -p "$APP_DIR" "$BIN_DIR" "$DESKTOP_DIR" "$ICON_DIR"

    cp "$SRC_DIR/halo_eq.py" "$APP_DIR/halo_eq.py"
    cp "$SRC_DIR/icon.svg" "$APP_DIR/icon.svg"
    cp "$SRC_DIR/70-ktmicro-dsp.rules" "$APP_DIR/70-ktmicro-dsp.rules"
    chmod 755 "$APP_DIR/halo_eq.py"
    chmod 644 "$APP_DIR/icon.svg" "$APP_DIR/70-ktmicro-dsp.rules"

    if [ -f "$SRC_DIR/preview/pipewire.py" ]; then
        mkdir -p "$APP_DIR/preview"
        rm -rf "$APP_DIR/preview/lv2" "$APP_DIR/preview/manifest.ttl"
        for pfile in __init__.py eq.c metadata.py pipewire.py; do
            if [ -f "$SRC_DIR/preview/$pfile" ]; then
                cp "$SRC_DIR/preview/$pfile" "$APP_DIR/preview/$pfile"
                chmod 644 "$APP_DIR/preview/$pfile"
            fi
        done
        ladspa_dir="$APP_DIR/preview/ladspa"
        if [ -f "$SRC_DIR/build/ladspa/tanchjim_preview.so" ]; then
            mkdir -p "$ladspa_dir"
            cp "$SRC_DIR/build/ladspa/tanchjim_preview.so" "$ladspa_dir/tanchjim_preview.so"
            ok "Installed Live Preview LADSPA filter."
        elif [ -f "$APP_DIR/preview/eq.c" ]; then
            cc_bin=""
            if command -v cc >/dev/null 2>&1; then
                cc_bin="cc"
            elif command -v gcc >/dev/null 2>&1; then
                cc_bin="gcc"
            fi
            if [ -n "$cc_bin" ]; then
                mkdir -p "$ladspa_dir"
                if "$cc_bin" -O2 -Wall -Wextra -std=c11 -fPIC -shared -o "$ladspa_dir/tanchjim_preview.so" "$APP_DIR/preview/eq.c" -lm; then
                    ok "Built Live Preview LADSPA filter."
                else
                    rm -rf "$ladspa_dir"
                    warn "Could not compile Live Preview LADSPA filter (app still works without Live Preview)."
                fi
            else
                warn "No C compiler (cc/gcc) found; skipped building PipeWire Live Preview filter."
            fi
        fi
    fi

    cp "$APP_DIR/icon.svg" "$ICON_PATH"
    chmod 644 "$ICON_PATH"

    q_py=$(sh_quote "$PYTHON_BIN")
    q_app=$(sh_quote "$APP_DIR/halo_eq.py")
    printf '#!/bin/sh\nexec %s %s "$@"\n' "$q_py" "$q_app" > "$BIN_PATH"
    chmod 755 "$BIN_PATH"

    cat > "$DESKTOP_PATH" <<EOF
[Desktop Entry]
Type=Application
Name=Halo EQ
GenericName=TANCHJIM DSP Equalizer
Comment=Tune TANCHJIM DSP dongles with official, community and game EQ presets and AutoEQ
Exec=$(desktop_quote "$BIN_PATH")
Icon=$APP_DIR/icon.svg
Terminal=false
Categories=AudioVideo;Audio;Mixer;
Keywords=equalizer;eq;peq;tanchjim;dsp;iem;audio;autoeq;
StartupWMClass=halo-eq
EOF
    chmod 644 "$DESKTOP_PATH"

    write_uninstaller

    update-desktop-database "$DESKTOP_DIR" >/dev/null 2>&1 || true
    gtk-update-icon-cache -f -t "$DATA_HOME/icons/hicolor" >/dev/null 2>&1 || true

    "$BIN_PATH" --selftest >/dev/null || die "Installed halo-eq failed --selftest."
    ok "Installed launcher ($BIN_PATH) and app menu entry."
}

setup_udev() {
    if [ "$SKIP_UDEV" -eq 1 ]; then
        warn "Skipped USB udev rule (--no-udev). You can grant USB access with one click inside Halo EQ."
        return
    fi
    if [ -f "$UDEV_DEST" ] && cmp -s "$APP_DIR/70-ktmicro-dsp.rules" "$UDEV_DEST"; then
        ok "USB permission rule already installed ($UDEV_DEST)."
        return
    fi

    info "Installing USB permission rule ($UDEV_DEST) so your user can access the dongle..."
    q_rules=$(sh_quote "$APP_DIR/70-ktmicro-dsp.rules")
    udev_cmd="PATH=/usr/sbin:/sbin:\$PATH; mkdir -p /etc/udev/rules.d && cp $q_rules /etc/udev/rules.d/70-ktmicro-dsp.rules && chmod 644 /etc/udev/rules.d/70-ktmicro-dsp.rules && { if command -v udevadm >/dev/null 2>&1; then udevadm control --reload-rules && udevadm trigger --subsystem-match=hidraw && udevadm settle --timeout=5; fi >/dev/null 2>&1 || true; }"

    if run_as_root "$udev_cmd"; then
        ok "USB permission rule installed and active."
    else
        warn "Could not install USB udev rule automatically."
        printf '  You can click "Grant USB access..." inside Halo EQ, or run once:\n' >&2
        printf '    sudo cp %s %s && sudo udevadm control --reload-rules && sudo udevadm trigger --subsystem-match=hidraw\n' \
            "$(sh_quote "$APP_DIR/70-ktmicro-dsp.rules")" "$UDEV_DEST" >&2
    fi
}

do_uninstall() {
    info "Uninstalling Halo EQ..."
    rm -f "$BIN_PATH" "$DESKTOP_PATH" "$ICON_PATH"
    rm -rf "$APP_DIR"
    update-desktop-database "$DESKTOP_DIR" >/dev/null 2>&1 || true
    gtk-update-icon-cache -f -t "$DATA_HOME/icons/hicolor" >/dev/null 2>&1 || true
    ok "Removed Halo EQ app, launcher, icon and desktop entry."

    if [ "$SKIP_UDEV" -eq 0 ] && [ -f "$UDEV_DEST" ]; then
        if prompt_yn "Also remove USB udev rule ($UDEV_DEST)? [y/N]" n; then
            rm_cmd='PATH=/usr/sbin:/sbin:$PATH; rm -f /etc/udev/rules.d/70-ktmicro-dsp.rules && { udevadm control --reload-rules >/dev/null 2>&1 || true; }'
            if run_as_root "$rm_cmd"; then
                ok "Removed $UDEV_DEST."
            else
                warn "Could not remove $UDEV_DEST automatically. Remove it manually with: sudo rm -f $UDEV_DEST"
            fi
        fi
    fi

    printf '%bYour presets, favorites and settings were kept in %s/halo-eq (cache in %s/halo-eq).%b\n' \
        "$C_DIM" "$CONFIG_HOME" "$CACHE_HOME" "$C_RESET"
}

check_path() {
    case ":${PATH:-}:" in
        *":$BIN_DIR:"*)
            printf '\nDone! Launch Halo EQ from your app menu or run:\n  halo-eq\n'
            ;;
        *)
            printf '\nDone! Launch Halo EQ from your app menu, or run:\n  %s\n' "$BIN_PATH"
            shell_name=$(basename "${SHELL:-sh}")
            case "$shell_name" in
                fish)
                    printf 'To run "halo-eq" from any terminal, add ~/.local/bin to PATH:\n  fish_add_path ~/.local/bin\n'
                    ;;
                *)
                    printf 'To run "halo-eq" from any terminal, add ~/.local/bin to PATH:\n  export PATH="$HOME/.local/bin:$PATH"\n'
                    ;;
            esac
            ;;
    esac
    printf '%bTo update later, re-run this installer. To uninstall: %s/uninstall.sh%b\n' "$C_DIM" "$APP_DIR" "$C_RESET"
}

main() {
    while [ "$#" -gt 0 ]; do
        case "$1" in
            --uninstall)  ACTION="uninstall" ;;
            --no-udev)    SKIP_UDEV=1 ;;
            --venv)       PY_MODE="venv" ;;
            --system)     PY_MODE="system" ;;
            -y|--yes)     ASSUME_YES=1 ;;
            -h|--help)    usage; exit 0 ;;
            *)            die "Unknown option: $1 (try --help)" ;;
        esac
        shift
    done

    if [ "$ACTION" = "uninstall" ]; then
        do_uninstall
        return
    fi

    if [ "$(id -u)" -eq 0 ]; then
        die "Run install.sh as your normal user, not with sudo/root (it will ask for sudo only for the USB udev rule)."
    fi

    resolve_sources
    setup_python
    install_files
    setup_udev
    check_path
}

main "$@"
