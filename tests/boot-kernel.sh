#!/bin/bash
# Boot a packaged kernel with only our diagnostic init and its matching module.
# Run from the evictfs root on Linux. No root privileges or disks required.
set -euo pipefail
headers=$(realpath "${1:?pass a configured kernel build directory}")
image=$(realpath "${2:?pass its matching kernel image}")
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
mkdir -p "$tmp"/{module,root/{proc,dev,cache}}
cp Makefile evictfs.c compat.h "$tmp/module/"
make -s -C "$headers" M="$tmp/module" W=1 modules
cp "$tmp/module/evictfs.ko" "$tmp/root/"
"${CROSS_COMPILE:-}gcc" -Wall -Wextra -Werror -O2 -static -DEVICTFS_DISTRO tests/diagnostic.c -o "$tmp/root/init"
(cd "$tmp/root"; find . -print0 | cpio --quiet --null -o --format=newc) >"$tmp/initramfs"
case ${ARCH:-$(uname -m)} in
arm64|aarch64)
    qemu=(qemu-system-aarch64 -machine virt -cpu max)
    console=ttyAMA0
    # AL2023 uses an EFI zboot wrapper around a gzip-compressed ARM64 Image.
    python3 - "$image" "$tmp/Image" <<'PY'
from pathlib import Path
import gzip, struct, sys
data = Path(sys.argv[1]).read_bytes()
if data[4:8] == b"zimg":
    offset, size = struct.unpack_from("<II", data, 8)
    data = gzip.decompress(data[offset:offset + size])
if data[56:60] != b"ARM\x64":
    sys.exit("expected an arm64 Image or gzip EFI zboot image")
Path(sys.argv[2]).write_bytes(data)
PY
    image="$tmp/Image"
    ;;
x86_64)
    qemu=(qemu-system-x86_64 -machine pc -cpu max)
    console=ttyS0
    ;;
*) echo "unsupported architecture" >&2; exit 2 ;;
esac
timeout 180 "${qemu[@]}" -smp 2 -m 1024 -nodefaults -nographic -serial stdio -no-reboot \
    -kernel "$image" -initrd "$tmp/initramfs" -append "console=$console panic=1 panic_on_warn=1" \
    | tee "$tmp/console"
grep -q 'PASS evictfs distribution kernel' "$tmp/console"
if grep -E 'BUG:|WARNING:|Oops:|Kernel panic|possible circular locking|^FAIL ' "$tmp/console"; then
    exit 1
fi
