#!/bin/sh
#
# op25 install script for macOS (Homebrew)
#
# Everything op25 builds is installed into ./venv, so sudo is not needed and
# removing ./venv and ./build uninstalls it. Safe to re-run.

usage()
{
  echo "Usage: $0 [-d] [-p]"
  echo "  -d   debug build of op25"
  echo "  -p   also install gnuplot, needed for plots (pulls in Qt 6 and may"
  echo "       upgrade other Homebrew packages)"
  exit 2
}

PLOTS=""
BUILD_TYPE=Release
while getopts 'dph' c; do
  case $c in
    d) BUILD_TYPE=Debug ;;
    p) PLOTS="gnuplot" ;;
    *) usage ;;
  esac
done

set -e
cd "$(dirname "$0")"
TOP=$(pwd)
VENV="$TOP/venv"
OSMO_URL=https://gitea.osmocom.org/sdr/gr-osmosdr.git
OSMO_REV=2f230c42d2e7471769041430973776250b8f6d1d
JOBS=$(sysctl -n hw.ncpu)

if [ "$(uname)" != "Darwin" ]; then
  echo "This script is for macOS. Use install.sh on Debian based systems."
  exit 1
fi
if ! command -v brew >/dev/null; then
  echo "Homebrew is required: https://brew.sh"
  exit 1
fi

# gr-osmosdr also supports other radios (e.g. hackrf) if their Homebrew package is
# installed before running this script.
# Only install what is missing, so that working packages are not upgraded
for pkg in cmake pkgconf cppunit gnuradio pybind11 spdlog portaudio librtlsdr airspy $PLOTS; do
  if ! brew list --formula "$pkg" >/dev/null 2>&1; then
    echo "====== installing $pkg"
    brew install "$pkg"
  fi
done

# Python modules must be built for the python that gnuradio itself uses
GR_PYTHON="$(brew --prefix gnuradio)/libexec/venv/bin/python"
BASE_PYTHON=$("$GR_PYTHON" -c 'import sys; print(sys._base_executable)')
echo "====== creating $VENV using $BASE_PYTHON"
"$BASE_PYTHON" -m venv --clear --system-site-packages "$VENV"
"$VENV/bin/pip" install -q --disable-pip-version-check setuptools packaging waitress requests numpy mako six
PATH="$VENV/bin:$PATH"
export PATH

mkdir -p build

# gr-osmosdr is not packaged by Homebrew
echo "====== building gr-osmosdr"
OSMO="$TOP/build/gr-osmosdr"
if [ ! -d "$OSMO/.git" ]; then
  git clone "$OSMO_URL" "$OSMO"
fi
git -C "$OSMO" checkout -q -f "$OSMO_REV"
# boost_system is header-only and no longer has a cmake component
sed -i '' '/find_package(Boost/s/ system)/)/' "$OSMO/CMakeLists.txt"
rm -rf build/osmosdr
cmake -S "$OSMO" -B build/osmosdr -Wno-dev -DCMAKE_BUILD_TYPE=Release \
  -DCMAKE_INSTALL_PREFIX="$VENV" -DPYTHON_EXECUTABLE="$VENV/bin/python"
cmake --build build/osmosdr -j "$JOBS"
cmake --install build/osmosdr

echo "====== building op25"
rm -rf build/op25
cmake -S . -B build/op25 -Wno-dev -DCMAKE_BUILD_TYPE="$BUILD_TYPE" \
  -DCMAKE_INSTALL_PREFIX="$VENV" -DPYTHON_EXECUTABLE="$VENV/bin/python"
cmake --build build/op25 -j "$JOBS"
cmake --install build/op25

# Tell op25 which python to use
echo "$VENV/bin/python" > op25/gr-op25_repeater/apps/op25_python

"$VENV/bin/python" -c 'import osmosdr, gnuradio.op25, gnuradio.op25_repeater'
echo "====== done. Run op25 from op25/gr-op25_repeater/apps"
