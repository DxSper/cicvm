#!/usr/bin/env bash
# Builds the engine from the official QEMU release.
#   ./build.sh            -> build/qemu, dist/ (executable and its DLLs)
#   JOBS=4 ./build.sh     limit parallel jobs
#   QEMU_TARBALL=... ./build.sh   use a local copy of the release
set -euo pipefail

VERSION=11.1.2
SHA256=731b5681e4bb18be313231579b8efd0296c5b015fa36dc533874b639ba838016
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
build=${BUILD_DIR:-$here/build}
source=$build/qemu-$VERSION
tarball=${QEMU_TARBALL:-$build/qemu-$VERSION.tar.xz}

# The revision named by QEMU's subprojects/slirp.wrap.
SLIRP=26be815b86e8d49add8c9a8b320239b9594ff03d
SLIRP_SHA256=abd190c8213f259ab9fc1a411b8dd87c54b7aeba329d3f87f4f4aa82d921bbc9
slirp=$build/libslirp-$SLIRP.tar.gz

mkdir -p "$build"
[ -f "$tarball" ] || curl -fL --retry 3 -o "$tarball" "https://download.qemu.org/qemu-$VERSION.tar.xz"
[ -f "$slirp" ] || curl -fL --retry 3 -o "$slirp" \
  "https://gitlab.freedesktop.org/slirp/libslirp/-/archive/$SLIRP/libslirp-$SLIRP.tar.gz"
printf '%s *%s\n' "$SHA256" "$tarball" "$SLIRP_SHA256" "$slirp" | sha256sum -c -

# A stamp of our own files decides whether the source tree is still current.
stamp=$(cd "$here" && find overlay patches -type f | sort | xargs sha256sum | sha256sum | cut -d' ' -f1)
if [ "$(cat "$source/.cicvm" 2>/dev/null)" != "$stamp" ]; then
  rm -rf "$source"
  tar -C "$build" --exclude='*/roms/*' --exclude='*/tests/lcitool/*' -xf "$tarball"
  mkdir "$source/subprojects/slirp"
  tar -C "$source/subprojects/slirp" --strip-components=1 -xf "$slirp"
  cp -r "$here/overlay/." "$source/"
  for patch in "$here"/patches/*.patch; do
    patch -d "$source" -p1 --no-backup-if-mismatch < "$patch"
  done
  echo "$stamp" > "$source/.cicvm"
fi

mkdir -p "$build/out"
cd "$build/out"
[ -f build.ninja ] || "$source/configure" \
  --target-list=sh4-softmmu --without-default-features --enable-tcg --enable-slirp --disable-fdt \
  --disable-docs --disable-werror --disable-tools --disable-guest-agent --disable-rust \
  --disable-install-blobs --disable-debug-info --disable-containers \
  --extra-cflags="-O3 -march=x86-64-v3 -ffile-prefix-map=$(cygpath -m "$source")/="
ninja ${JOBS:+-j$JOBS} qemu-system-sh4.exe

dist=$here/dist
rm -rf "$dist"
mkdir -p "$dist"
cp qemu-system-sh4.exe subprojects/slirp/libslirp-0.dll "$dist/"
strip "$dist/qemu-system-sh4.exe"
ldd "$dist/qemu-system-sh4.exe" | awk '$3 ~ /mingw64/ { print $3 }' | xargs -I{} cp {} "$dist/"
cp "$source/COPYING" "$dist/"
cp "$source/subprojects/slirp/COPYRIGHT" "$dist/COPYRIGHT.libslirp"
"$dist/qemu-system-sh4.exe" -M help | grep '^cic '
