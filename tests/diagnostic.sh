#!/bin/bash
# Run in the Lima guest. QEMU boots a separate, diskless ARM64 kernel.
set -euo pipefail
src=$HOME/linux-source-6.12
work=$HOME/evictfs-debug
mkdir -p "$work/module" "$work/root"/{proc,dev,cache,debug}
if [[ ! -x /usr/bin/qemu-system-aarch64 || ! -f /usr/src/linux-source-6.12.tar.xz ]]; then
    sudo apt-get update
    sudo env DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        linux-source-6.12 flex bison bc libssl-dev libelf-dev cpio qemu-system-arm
fi
if [[ ! -f $src/Makefile ]]; then
    tar -C "$HOME" -xf /usr/src/linux-source-6.12.tar.xz
fi
config=$PWD/tests/diagnostic.config
sanitizer=(KASAN KASAN_GENERIC)
if [[ ${1:-diagnostic} == kcsan ]]; then
    sanitizer=(KCSAN KCSAN_SELFTEST KCSAN_EARLY_ENABLE)
    # KASAN and KCSAN are mutually exclusive on this kernel.
    sed '/^CONFIG_KASAN/d' "$config" > "$work/kcsan.config"
    # allnoconfig otherwise turns off the runtime, selftests and Kconfig
    # defaults for randomized sampling and report selection.
    sanitizer+=(KCSAN_DELAY_RANDOMIZE KCSAN_SKIP_WATCH_RANDOMIZE
                KCSAN_REPORT_RACE_UNKNOWN_ORIGIN)
    if [[ ${2:-0} == 0 ]]; then
        sanitizer+=(KCSAN_ASSUME_PLAIN_WRITES_ATOMIC KCSAN_REPORT_VALUE_CHANGE_ONLY)
    fi
    printf "CONFIG_%s=y\n" "${sanitizer[@]}" >> "$work/kcsan.config"
    config=$work/kcsan.config
fi
make -s -C "$src" KCONFIG_ALLCONFIG="$config" allnoconfig
for option in "${sanitizer[@]}" PROVE_LOCKING LOCKDEP DEBUG_VM ADVISE_SYSCALLS TRANSPARENT_HUGEPAGE FAIL_PAGE_ALLOC FAULT_INJECTION_DEBUG_FS PROC_SYSCTL MODULES SERIAL_AMBA_PL011_CONSOLE; do
    grep -qx "CONFIG_$option=y" "$src/.config" || { echo "Missing kernel option $option"; exit 1; }
done
make -s -C "$src" -j4 Image modules
cp Makefile evictfs.c "$work/module/"
make -s -C "$src" M="$work/module" W=1 modules
cp "$work/module/evictfs.ko" "$work/root/"
gcc -Wall -Wextra -Werror -O2 -static tests/diagnostic.c -o "$work/root/init"
cd "$work/root"
find . -print0 | cpio --null -o --format=newc > "$work/initramfs"
timeout 300 qemu-system-aarch64 -machine virt -cpu max -smp 2 -m 1024 \
    -nodefaults -nographic -serial stdio -no-reboot \
    -kernel "$src/arch/arm64/boot/Image" -initrd "$work/initramfs" \
    -append 'console=ttyAMA0 earlycon panic=1 panic_on_warn=1 nokaslr' \
    | tee "$work/console.log"
grep -q 'PASS evictfs diagnostic kernel' "$work/console.log"
if grep -E 'BUG:|WARNING:|Oops:|Kernel panic|possible circular locking|turning off the locking correctness validator|Disabling lock debugging' "$work/console.log"; then
    exit 1
fi
