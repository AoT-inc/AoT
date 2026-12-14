#!/bin/sh
# Build the optional 3D site model engine (OpenMVS) for AoT and pack the files of
# one release. Runs as root inside a throwaway Debian 13 (trixie) container; see
# the Dockerfile next to this file. It is never run on an AoT server.
#
#   build.sh deps    install the build dependencies and fetch the sources
#   build.sh build   apply the patch, compile and write the archives to /out
#
# OpenMVS is AGPL-3.0-or-later: whoever passes the binaries on must also offer
# the source archive written here.
set -eu

RELEASE=1                                   # AoT packaging revision
OPENMVS_VERSION=2.4.0
OPENMVS_COMMIT=58117204c86bbb11a0b25b26a8987676cf11274d
VCG_COMMIT=658ba36d0a5666650da6e066b4794efc5a463407
TOOLS="InterfaceCOLMAP DensifyPointCloud ReconstructMesh TextureMesh"
HERE=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
SRC=/opt/src
OUT=/out

deps() {
    export DEBIAN_FRONTEND=noninteractive
    apt-get update -qq
    apt-get install -y -qq --no-install-recommends git cmake build-essential ninja-build \
        pkg-config libeigen3-dev libopencv-dev libcgal-dev libboost-iostreams-dev \
        libboost-program-options-dev libboost-system-dev libboost-serialization-dev \
        libboost-python-dev libglu1-mesa-dev libjpeg-dev libpng-dev libtiff-dev libjxl-dev \
        libnanoflann-dev ca-certificates >/dev/null
    git clone -q --depth 1 -b "v$OPENMVS_VERSION" https://github.com/cdcseacave/openMVS "$SRC/openMVS"
    test "$(git -C "$SRC/openMVS" rev-parse HEAD)" = "$OPENMVS_COMMIT"
    git clone -q https://github.com/cdcseacave/VCG "$SRC/vcglib"
    git -C "$SRC/vcglib" checkout -q "$VCG_COMMIT"
}

# Same input, same bytes: the installer pins the SHA-256 of what is uploaded.
pack() {    # <directory> <archive>
    tar -C "$1" --sort=name --mtime=@0 --owner=0 --group=0 --numeric-owner -cf - . | gzip -9n > "$2"
}

build() {
    . /etc/os-release
    arch=$(dpkg --print-architecture)
    name="aot-openmvs-$OPENMVS_VERSION-$RELEASE"
    cd "$SRC/openMVS"
    git apply "$HERE/openmvs-$OPENMVS_VERSION.patch"
    rm -rf libs/Math/IBFS                   # research use only, see the patch
    cmake -S . -B "$SRC/make" -G Ninja -DCMAKE_BUILD_TYPE=Release -DOpenMVS_USE_CUDA=OFF \
        -DOpenMVS_BUILD_VIEWER=OFF -DOpenMVS_USE_PYTHON=OFF -DOpenMVS_ENABLE_TESTS=OFF \
        -DVCG_ROOT="$SRC/vcglib" -DVCG_DIR="$SRC/vcglib"
    # One translation unit needs close to 3 GB; more jobs than memory allows get killed.
    ninja -C "$SRC/make" -j"${JOBS:-3}" $TOOLS

    bin="$SRC/dist/bin"
    mkdir -p "$bin" "$OUT"
    for tool in $TOOLS; do
        cp "$SRC/make/bin/$tool" "$bin/"
        strip "$bin/$tool"
    done
    cp LICENSE "$SRC/dist/LICENSE"
    cp COPYRIGHT.md "$SRC/dist/COPYRIGHT.md"
    cp "$SRC/vcglib/LICENSE.txt" "$SRC/dist/LICENSE.vcglib.txt"
    cp /usr/share/doc/libcgal-dev/copyright "$SRC/dist/LICENSE.CGAL.txt"
    cp /usr/share/doc/libeigen3-dev/copyright "$SRC/dist/LICENSE.eigen.txt"
    cp /usr/share/doc/libnanoflann-dev/copyright "$SRC/dist/LICENSE.nanoflann.txt"
    version() { dpkg-query -W -f '${Version}' "$1"; }
    cat > "$SRC/dist/NOTICE" <<EOF
OpenMVS $OPENMVS_VERSION, built for AoT (package revision $RELEASE)
Debian $VERSION_ID ($VERSION_CODENAME), $arch

OpenMVS - Copyright (c) OpenMVS authors; Copyright (c) 2014-2015 SEACAVE
Author(s): cDc <cdc.seacave@gmail.com>
http://cdcseacave.github.io/openMVS
Licence: GNU Affero General Public License 3.0 or later (file LICENSE)

Source code of these binaries, including AoT's changes (openmvs-$OPENMVS_VERSION.patch)
and the build script: $name-source.tar.gz, offered where this archive was
downloaded: https://github.com/AoT-inc/AoT/releases/tag/engine-openmvs-$OPENMVS_VERSION-$RELEASE

Changes by AoT: one OpenCV constant for libjxl; the IBFS max-flow sources
(research use only) are removed and the Boost implementation is used.

Compiled into the binaries:
  OpenMVS commit $OPENMVS_COMMIT
  VCGlib commit $VCG_COMMIT (GPL-3.0, LICENSE.vcglib.txt)
  CGAL $(version libcgal-dev) (GPL-3.0-or-later, LICENSE.CGAL.txt)
  Eigen $(version libeigen3-dev) (MPL-2.0, LICENSE.eigen.txt)
  nanoflann $(version libnanoflann-dev) (BSD, LICENSE.nanoflann.txt)
Linked from the system: OpenCV $(version libopencv-dev), Boost $(version libboost-iostreams-dev)
EOF
    pack "$SRC/dist" "$OUT/$name-$VERSION_CODENAME-$arch.tar.gz"

    # Corresponding source: patched OpenMVS and the header libraries compiled in.
    s="$SRC/source/$name-source"
    mkdir -p "$s/headers/eigen3"
    cp -a "$SRC/openMVS" "$s/openMVS"
    cp -a "$SRC/vcglib" "$s/vcglib"
    rm -rf "$s/openMVS/.git" "$s/vcglib/.git"
    cp -a /usr/include/CGAL "$s/headers/CGAL"
    cp -a /usr/include/eigen3/. "$s/headers/eigen3/"
    cp /usr/include/nanoflann.hpp "$s/headers/"
    cp "$HERE/build.sh" "$HERE/Dockerfile" "$HERE/openmvs-$OPENMVS_VERSION.patch" "$s/"
    cp "$SRC/dist/NOTICE" "$SRC/dist"/LICENSE* "$s/"
    pack "$SRC/source" "$OUT/$name-source.tar.gz"
    (cd "$OUT" && sha256sum ./*.tar.gz > "SHA256SUMS-$arch")
}

case "${1:-}" in
    deps) deps ;;
    build) build ;;
    *) echo "usage: $0 deps|build" >&2; exit 2 ;;
esac
