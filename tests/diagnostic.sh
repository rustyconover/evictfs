#!/bin/bash
# Run in the Lima guest. QEMU boots a separate, diskless kernel.
set -euo pipefail
repo=$PWD
src=$HOME/linux-source-6.12
work=$HOME/evictfs-debug
qemu=(qemu-system-aarch64 -machine virt -cpu max)
image=Image
boot=arch/arm64/boot/Image
console="ttyAMA0 earlycon"
serial=SERIAL_AMBA_PL011_CONSOLE
packages=(qemu-system-arm)
cc=gcc
if [[ ${1:-diagnostic} == x86 ]]; then
    work=$HOME/evictfs-x86
    src=$work/linux-source-6.12
    export ARCH=x86_64 CROSS_COMPILE=x86_64-linux-gnu-
    cc=${CROSS_COMPILE}gcc
    qemu=(qemu-system-x86_64 -machine pc -cpu max)
    image=bzImage
    boot=arch/x86/boot/bzImage
    console="ttyS0 earlyprintk=serial"
    serial=SERIAL_8250_CONSOLE
    packages=(qemu-system-x86 gcc-x86-64-linux-gnu libc6-dev-amd64-cross)
fi
mkdir -p "$work/module" "$work/root"/{proc,dev,cache,debug}
if ! command -v "${qemu[0]}" >/dev/null || ! command -v "$cc" >/dev/null ||
    [[ ! -f /usr/src/linux-source-6.12.tar.xz ]]; then
    sudo apt-get update
    sudo env DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        linux-source-6.12 flex bison bc libssl-dev libelf-dev cpio "${packages[@]}"
fi
if [[ ! -f $src/Makefile ]]; then
    tar -C "$(dirname "$src")" -xf /usr/src/linux-source-6.12.tar.xz
fi
config=$PWD/tests/diagnostic.config
sanitizer=(KASAN KASAN_GENERIC)
if [[ ${1:-diagnostic} == x86 ]]; then
    cat "$config" > "$work/x86.config"
    printf 'CONFIG_%s=y\n' 64BIT X86_64 SERIAL_8250 SERIAL_8250_CONSOLE ACPI PCI \
        RELOCATABLE KERNEL_GZIP >> "$work/x86.config"
    config=$work/x86.config
fi
if [[ ${1:-diagnostic} == kcsan || ${1:-} == dcache-control ]]; then
    sanitizer=(KCSAN KCSAN_SELFTEST KCSAN_EARLY_ENABLE)
    # KASAN and KCSAN are mutually exclusive on this kernel.
    sed '/^CONFIG_KASAN/d' "$config" > "$work/kcsan.config"
    # allnoconfig otherwise turns off the runtime, selftests and Kconfig
    # defaults for randomized sampling and report selection.
    sanitizer+=(KCSAN_DELAY_RANDOMIZE KCSAN_SKIP_WATCH_RANDOMIZE
                KCSAN_REPORT_RACE_UNKNOWN_ORIGIN)
    if [[ $1 == kcsan && ${2:-0} == 0 ]]; then
        sanitizer+=(KCSAN_ASSUME_PLAIN_WRITES_ATOMIC KCSAN_REPORT_VALUE_CHANGE_ONLY)
    fi
    printf "CONFIG_%s=y\n" "${sanitizer[@]}" >> "$work/kcsan.config"
    config=$work/kcsan.config
fi
if [[ ${1:-diagnostic} != x86 ]]; then
    # Exercise both configurations. Keep x86 as the !MEMCG build.
    cp "$config" "$work/memcg.config"
    printf 'CONFIG_%s=y\n' CGROUPS MEMCG >> "$work/memcg.config"
    config=$work/memcg.config
    sanitizer+=(CGROUPS MEMCG)
fi
make -s -C "$src" KCONFIG_ALLCONFIG="$config" allnoconfig
for option in "${sanitizer[@]}" PROVE_LOCKING LOCKDEP DEBUG_VM ADVISE_SYSCALLS TRANSPARENT_HUGEPAGE FAIL_PAGE_ALLOC FAULT_INJECTION_DEBUG_FS PROC_SYSCTL MODULES "$serial"; do
    grep -qx "CONFIG_$option=y" "$src/.config" || { echo "Missing kernel option $option"; exit 1; }
done
make -s -C "$src" -j4 "$image" modules
extra=panic_on_warn=1
collect=
marker="PASS evictfs diagnostic kernel"
if [[ ${1:-} == dcache-control ]]; then
    # Collect the full trace and still fail the target on any report.
    work=$work/control
    mkdir -p "$work/root/cache"
    extra="panic_on_warn=0 kcsan.skip_watch=500"
    marker="COMPLETE tmpfs lookup and unhash control"
    "$cc" -Wall -Wextra -Werror -O2 -static tests/dcache_control.c -o "$work/root/init"
else
    if [[ ${1:-} == kcsan && ${3:-0} == 1 ]]; then
        # Keep running past reports; kcsan_triage.py decides the result.
        collect=1
        extra="panic_on_warn=0${4:+ kcsan.skip_watch=$4}"
    fi
    cp Makefile evictfs.c compat.h "$work/module/"
    make -s -C "$src" M="$work/module" W=1 modules
    cp "$work/module/evictfs.ko" "$work/root/"
    "$cc" -Wall -Wextra -Werror -O2 -static tests/diagnostic.c -o "$work/root/init"
fi
cd "$work/root"
find . -print0 | cpio --null -o --format=newc > "$work/initramfs"
timeout 300 "${qemu[@]}" -smp 2 -m 1024 \
    -nodefaults -nographic -serial stdio -no-reboot \
    -kernel "$src/$boot" -initrd "$work/initramfs" \
    -append "console=$console panic=1 $extra nokaslr" \
    | tee "$work/console.log"
grep -q "$marker" "$work/console.log"
failures='BUG:|WARNING:|Oops:|Kernel panic|possible circular locking|turning off the locking correctness validator|Disabling lock debugging'
if [[ -n $collect ]]; then
    # KCSAN reports are triaged separately. Everything else still fails.
    status=0
    if grep -E "$failures" "$work/console.log" | grep -v '^BUG: KCSAN:'; then
        status=1
    fi
    python3 "$repo/tests/kcsan_triage.py" "$work/console.log" || status=1
    exit $status
fi
if grep -E "$failures" "$work/console.log"; then
    exit 1
fi
