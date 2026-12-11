#!/usr/bin/env bash
#
# build-deb.sh — build a self-contained openkraken_<version>_amd64.deb.
#
# Layout produced inside the package:
#   /usr/lib/openkraken/openkraken/        the Python package, copied from source
#   /usr/lib/openkraken/vendor/            liquidctl>=1.15 only (pip --target --no-deps)
#   /usr/bin/openkraken                    launcher (adds both dirs to sys.path)
#   /usr/share/applications/openkraken.desktop
#   /usr/share/icons/hicolor/scalable/apps/openkraken.svg
#   /usr/lib/udev/rules.d/70-openkraken.rules
#   /usr/share/doc/openkraken/{README.md,PROTOCOL.md,copyright}
#
# Only liquidctl itself (which a Debian/Ubuntu stable release may lack at
# >=1.15 with Kraken 2024 support) is bundled, and it is pure Python. Every
# dependency comes from the distribution (see DEPENDS below) -- above all the
# compiled ones (Pillow, hidapi, smbus): a wheel built for the CI's Python
# cannot load on another Python version (issue #15: cp312 Pillow on Ubuntu
# 26.04's Python 3.14), and vendor/ sits ahead of the system's dist-packages.
# The build refuses to ship any compiled file in vendor/.
#
set -euo pipefail

# --- locate ourselves and the project root ---------------------------------
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" >/dev/null 2>&1 && pwd)"
PROJECT_ROOT="$(cd -- "$SCRIPT_DIR/.." >/dev/null 2>&1 && pwd)"

PKG_NAME="openkraken"
ARCH="amd64"
LIQUIDCTL_SPEC="liquidctl>=1.15"
# liquidctl's runtime deps, as distribution packages (all in Debian bookworm+
# and Ubuntu 24.04+): pyusb, hidapi, smbus, crcmod, docopt, colorlog, pillow.
DEPENDS="python3 (>= 3.10), python3-pyqt6, python3-pil, python3-usb, python3-hid, python3-smbus, python3-crcmod, python3-docopt, python3-colorlog, fonts-dejavu-core"

DIST_DIR="$SCRIPT_DIR/dist"
BUILD_ROOT="$SCRIPT_DIR/build"

# --- pretty progress --------------------------------------------------------
step() { printf '\n\033[1;35m==>\033[0m \033[1m%s\033[0m\n' "$*"; }
info() { printf '    %s\n' "$*"; }
die()  { printf '\033[1;31merror:\033[0m %s\n' "$*" >&2; exit 1; }

# --- sanity checks ----------------------------------------------------------
command -v dpkg-deb >/dev/null 2>&1 || die "dpkg-deb not found (install the 'dpkg' package)"
command -v python3  >/dev/null 2>&1 || die "python3 not found"
[[ -f "$PROJECT_ROOT/pyproject.toml" ]] || die "pyproject.toml not found at $PROJECT_ROOT"
[[ -d "$PROJECT_ROOT/openkraken"     ]] || die "openkraken/ package not found at $PROJECT_ROOT"

# --- read metadata from pyproject.toml --------------------------------------
# Parse with Python's stdlib tomllib (3.11+) and fall back to a regex for 3.10.
read_meta() {
    python3 - "$PROJECT_ROOT/pyproject.toml" <<'PY'
import re, sys
path = sys.argv[1]
data = None
try:
    import tomllib
    with open(path, "rb") as fh:
        data = tomllib.load(fh)
except Exception:
    data = None
if data is not None:
    proj = data.get("project", {})
    version = proj.get("version", "")
    description = proj.get("description", "")
else:
    text = open(path, encoding="utf-8").read()
    m = re.search(r'(?m)^\s*version\s*=\s*"([^"]+)"', text)
    version = m.group(1) if m else ""
    m = re.search(r'(?m)^\s*description\s*=\s*"([^"]+)"', text)
    description = m.group(1) if m else ""
print(version)
print(description)
PY
}

mapfile -t _META < <(read_meta)
VERSION="${_META[0]:-}"
DESCRIPTION_SHORT="${_META[1]:-}"
[[ -n "$VERSION" ]] || die "could not read version from pyproject.toml"

# Tagline (first emphasised line of the README) used as the long description.
README_TAGLINE="$(
    python3 - "$PROJECT_ROOT/README.md" <<'PY'
import sys
line = ""
for raw in open(sys.argv[1], encoding="utf-8"):
    s = raw.strip()
    if s.startswith("*") and s.endswith("*") and len(s) > 2:
        line = s.strip("*").strip()
        break
print(line)
PY
)"
[[ -n "$README_TAGLINE" ]] || README_TAGLINE="$DESCRIPTION_SHORT"

DEB_FILE="$DIST_DIR/${PKG_NAME}_${VERSION}_${ARCH}.deb"

step "Building $PKG_NAME $VERSION ($ARCH)"
info "project root : $PROJECT_ROOT"
info "output       : $DEB_FILE"

# --- clean staging ----------------------------------------------------------
step "Preparing staging tree"
rm -rf "$BUILD_ROOT"
PKGROOT="$BUILD_ROOT/pkgroot"
mkdir -p "$DIST_DIR"
mkdir -p "$PKGROOT/DEBIAN"
mkdir -p "$PKGROOT/usr/lib/openkraken"
mkdir -p "$PKGROOT/usr/bin"
mkdir -p "$PKGROOT/usr/share/applications"
mkdir -p "$PKGROOT/usr/share/icons/hicolor/scalable/apps"
mkdir -p "$PKGROOT/usr/lib/udev/rules.d"
mkdir -p "$PKGROOT/usr/share/doc/$PKG_NAME"
info "staged at $PKGROOT"

# --- copy the python package from source ------------------------------------
step "Copying openkraken package from source"
cp -a "$PROJECT_ROOT/openkraken" "$PKGROOT/usr/lib/openkraken/openkraken"
# Drop caches / compiled artefacts so the package is reproducible and lean.
find "$PKGROOT/usr/lib/openkraken/openkraken" -type d -name '__pycache__' -prune -exec rm -rf {} +
find "$PKGROOT/usr/lib/openkraken/openkraken" -type f -name '*.py[co]' -delete
info "copied $(find "$PKGROOT/usr/lib/openkraken/openkraken" -name '*.py' | wc -l) python files"

# --- vendor liquidctl only (network pip) -----------------------------------
step "Vendoring $LIQUIDCTL_SPEC (pip --target --no-deps)"
VENDOR_DIR="$PKGROOT/usr/lib/openkraken/vendor"
mkdir -p "$VENDOR_DIR"
# --no-compile keeps the tree free of .pyc; --no-deps keeps every dependency
# (compiled or not) out: they all come from the distribution (DEPENDS).
# Distros without a system pip (Arch/CachyOS) can build with uv instead.
if python3 -m pip --version >/dev/null 2>&1; then
    python3 -m pip install --target "$VENDOR_DIR" --no-compile --no-deps \
        --upgrade "$LIQUIDCTL_SPEC"
elif command -v uv >/dev/null 2>&1; then
    uv pip install --python python3 --target "$VENDOR_DIR" --no-compile \
        --no-deps "$LIQUIDCTL_SPEC"
else
    die "need pip (python3 -m pip) or uv to vendor liquidctl"
fi
rm -f "$VENDOR_DIR/.lock"   # uv leaves its install lock behind
# Guard: anything compiled here is tied to the build machine's Python and
# would shadow the distribution's working copy on every other Python.
COMPILED="$(find "$VENDOR_DIR" -type f \( -name '*.so' -o -name '*.so.*' \) -print)"
[[ -z "$COMPILED" ]] || die "compiled files in vendor/ (Python-version specific):
$COMPILED"
# Read the vendored version from its dist-info metadata: importing liquidctl
# here would need its dependencies, which are deliberately not vendored.
VENDORED_LIQUIDCTL_VER="$(
    python3 -c 'import importlib.metadata as m, sys
print(next(m.distributions(name="liquidctl", path=[sys.argv[1]])).version)' \
        "$VENDOR_DIR" 2>/dev/null || echo unknown
)"
info "vendored liquidctl version: $VENDORED_LIQUIDCTL_VER"
# Tidy: strip byte-compiled caches so the tree is lean and reproducible.
find "$VENDOR_DIR" -type d -name '__pycache__' -prune -exec rm -rf {} +
find "$VENDOR_DIR" -type f -name '*.py[co]' -delete

# --- launcher ---------------------------------------------------------------
step "Writing /usr/bin/openkraken launcher"
cat >"$PKGROOT/usr/bin/openkraken" <<'PY'
#!/usr/bin/env python3
"""OpenKraken launcher (Debian package).

Puts the packaged code and the vendored third-party deps (liquidctl) on
sys.path, then hands off to openkraken.app:main. Everything else (PyQt6,
Pillow, hidapi, pyusb, ...) comes from the distribution's dist-packages.
"""
import os
import sys

_LIB = "/usr/lib/openkraken"
_VENDOR = os.path.join(_LIB, "vendor")
# Prepend so the packaged package and vendored liquidctl win over anything else,
# but after the interpreter's own dirs.
for _p in (_LIB, _VENDOR):
    if _p not in sys.path:
        sys.path.insert(1, _p)

from openkraken.app import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
PY
chmod 755 "$PKGROOT/usr/bin/openkraken"

# --- desktop entry ----------------------------------------------------------
step "Writing desktop entry, icon, udev rule, docs"
cat >"$PKGROOT/usr/share/applications/openkraken.desktop" <<'DESKTOP'
[Desktop Entry]
Type=Application
Version=1.0
Name=OpenKraken
GenericName=Liquid Cooler Control
Comment=Monitor and control your NZXT Kraken 2024 Elite RGB liquid cooler
Exec=/usr/bin/openkraken
Icon=openkraken
Terminal=false
Categories=System;Monitor;
Keywords=nzxt;kraken;cooler;aio;liquid;temperature;fan;pump;lcd;
StartupNotify=true
StartupWMClass=openkraken
DESKTOP
chmod 644 "$PKGROOT/usr/share/applications/openkraken.desktop"

# --- icon -------------------------------------------------------------------
cp -a "$PROJECT_ROOT/openkraken/resources/openkraken.svg" \
      "$PKGROOT/usr/share/icons/hicolor/scalable/apps/openkraken.svg"
chmod 644 "$PKGROOT/usr/share/icons/hicolor/scalable/apps/openkraken.svg"

# --- udev rule --------------------------------------------------------------
cat >"$PKGROOT/usr/lib/udev/rules.d/70-openkraken.rules" <<'UDEV'
# OpenKraken — non-root access to NZXT devices.
# Covers the Kraken 2024 Elite RGB (1e71:3012) and all other NZXT (1e71) gear.
# BOTH lines are required: "hidraw" covers cooling/lighting/status, and "usb"
# covers the LCD (a separate USB bulk interface) plus device enumeration itself
# (string-descriptor reads fail without it: "no langid (permission issue...)").
SUBSYSTEM=="hidraw", ATTRS{idVendor}=="1e71", TAG+="uaccess", MODE="0660", GROUP="plugdev"
SUBSYSTEM=="usb", ATTRS{idVendor}=="1e71", TAG+="uaccess", MODE="0660", GROUP="plugdev"
# Cooling via the kernel driver (optional). When nzxt_kraken3 is bound,
# liquidctl writes duty curves/fixed speeds to its hwmon sysfs attributes,
# which are root-only by default (OpenKraken then falls back to direct HID
# writes, so this line is not required -- it just lets the kernel-driver path
# work for your user, and for the liquidctl CLI). Sysfs attributes have no
# device node for uaccess ACLs, hence the chmod.
SUBSYSTEM=="hwmon", ACTION=="add", ATTRS{idVendor}=="1e71", RUN+="/bin/sh -c 'chmod a+w /sys%p/pwm[12] /sys%p/pwm[12]_enable /sys%p/temp[12]_auto_point*_pwm 2>/dev/null || true'"
UDEV
chmod 644 "$PKGROOT/usr/lib/udev/rules.d/70-openkraken.rules"

# --- docs -------------------------------------------------------------------
cp -a "$PROJECT_ROOT/README.md"   "$PKGROOT/usr/share/doc/$PKG_NAME/README.md"
cp -a "$PROJECT_ROOT/PROTOCOL.md" "$PKGROOT/usr/share/doc/$PKG_NAME/PROTOCOL.md"
chmod 644 "$PKGROOT/usr/share/doc/$PKG_NAME/README.md" \
          "$PKGROOT/usr/share/doc/$PKG_NAME/PROTOCOL.md"

# Machine-readable copyright (DEP-5 style).
cat >"$PKGROOT/usr/share/doc/$PKG_NAME/copyright" <<'COPYRIGHT'
Format: https://www.debian.org/doc/packaging-manuals/copyright-format/1.0/
Upstream-Name: OpenKraken
Source: https://github.com/davidboulay/OpenKraken

Files: *
Copyright: 2026 David Boulay and OpenKraken contributors
License: MIT

Files: usr/lib/openkraken/vendor/*
Copyright: liquidctl contributors
License: GPL-3.0+
Comment: Bundled copy of liquidctl (https://github.com/liquidctl/liquidctl),
 installed unmodified via pip (its dependencies come from the distribution).
 See its *.dist-info/ for the authoritative license.

License: MIT
 Permission is hereby granted, free of charge, to any person obtaining a copy
 of this software and associated documentation files (the "Software"), to deal
 in the Software without restriction, including without limitation the rights
 to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
 copies of the Software, and to permit persons to whom the Software is
 furnished to do so, subject to the following conditions:
 .
 The above copyright notice and this permission notice shall be included in all
 copies or substantial portions of the Software.
 .
 THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
 IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
 FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
 AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
 LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
 OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
 SOFTWARE.

License: GPL-3.0+
 liquidctl is distributed under the terms of the GNU General Public License
 version 3 or (at your option) any later version. On Debian systems the full
 text is in /usr/share/common-licenses/GPL-3.
COPYRIGHT
chmod 644 "$PKGROOT/usr/share/doc/$PKG_NAME/copyright"

# --- control file -----------------------------------------------------------
step "Generating DEBIAN/control"
# Long description: each continuation line is indented by one space (Debian).
INSTALLED_SIZE_KB="$(du -s -k "$PKGROOT/usr" | cut -f1)"
cat >"$PKGROOT/DEBIAN/control" <<CONTROL
Package: $PKG_NAME
Version: $VERSION
Architecture: $ARCH
Maintainer: OpenKraken contributors <noreply@github.com>
Installed-Size: $INSTALLED_SIZE_KB
Depends: $DEPENDS
Section: utils
Priority: optional
Homepage: https://github.com/davidboulay/OpenKraken
Description: $README_TAGLINE
 $DESCRIPTION_SHORT
 .
 OpenKraken is a native PyQt6 desktop app. It monitors CPU/GPU/liquid
 temperatures and pump/fan RPM, edits pump and fan curves (which run in the
 cooler's own firmware for liquid-temp curves), drives the round 640x640 LCD
 with live sensor screens, images and GIFs, and controls the RGB lighting.
 .
 A recent build of liquidctl (>= 1.15, with Kraken 2024 support) is bundled,
 so the package works even on distributions whose liquidctl is too old.
 Its dependencies, PyQt6 and Pillow are taken from the distribution.
CONTROL

# --- maintainer scripts -----------------------------------------------------
step "Writing maintainer scripts (postinst / postrm)"
cat >"$PKGROOT/DEBIAN/postinst" <<'POSTINST'
#!/bin/sh
# postinst — reload udev rules so device access works without a reboot, and
# refresh the desktop database so the launcher shows up immediately.
set -e

if [ "$1" = "configure" ]; then
    if command -v udevadm >/dev/null 2>&1; then
        udevadm control --reload-rules >/dev/null 2>&1 || true
        udevadm trigger >/dev/null 2>&1 || true
    fi
    if command -v update-desktop-database >/dev/null 2>&1; then
        update-desktop-database >/dev/null 2>&1 || true
    fi
fi

exit 0
POSTINST
chmod 755 "$PKGROOT/DEBIAN/postinst"

cat >"$PKGROOT/DEBIAN/postrm" <<'POSTRM'
#!/bin/sh
# postrm — reload udev rules after our rule file is gone, and refresh the
# desktop database so the (now removed) launcher disappears.
set -e

if command -v udevadm >/dev/null 2>&1; then
    udevadm control --reload-rules >/dev/null 2>&1 || true
    udevadm trigger >/dev/null 2>&1 || true
fi
if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database >/dev/null 2>&1 || true
fi

exit 0
POSTRM
chmod 755 "$PKGROOT/DEBIAN/postrm"

# --- build the .deb ---------------------------------------------------------
step "Building the .deb with dpkg-deb"
# Root-owned files inside the archive: use fakeroot when available so ownership
# is root:root regardless of who runs the build.
if command -v fakeroot >/dev/null 2>&1; then
    fakeroot dpkg-deb --root-owner-group --build "$PKGROOT" "$DEB_FILE"
else
    dpkg-deb --root-owner-group --build "$PKGROOT" "$DEB_FILE"
fi

step "Done"
info "built: $DEB_FILE"
info "size : $(du -h "$DEB_FILE" | cut -f1)"
printf '%s\n' "$DEB_FILE"
