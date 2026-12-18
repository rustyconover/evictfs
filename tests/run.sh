#!/bin/bash
# Dedicated VM only. drop_caches affects the entire guest.
set -euo pipefail
mode=${1:-test}
dir=$(mktemp -d)
aux=$(mktemp -d)
loaded=0
cleanup() {
    if mountpoint -q "$aux"; then umount "$aux"; fi
    if mountpoint -q "$dir"; then umount "$dir"; fi
    if ((loaded)); then rmmod evictfs; fi
    rmdir "$dir" "$aux"
}
trap cleanup EXIT
mount_cache() {
    mount -t evictfs -o nodev,nosuid,noexec none "$1"
}
start=$(date "+%F %T")
insmod ./evictfs.ko
loaded=1
tree_options=staging_suffix=.tmp
if [[ $mode == soak ]]; then
    mount -t evictfs -o nodev,nosuid,noexec,staging_suffix=.tmp,size=128M,max_files=256,max_dirs=8 none "$dir"
elif [[ $mode == saturation ]]; then
    mode=stress
    tree_options=staging=rename,lockfiles,max_files=12
    mount -t evictfs -o nodev,nosuid,noexec,size=256K none "$dir"
else
    mount_cache "$dir"
fi
if [[ $mode == soak ]]; then
    python3 -u tests/soak.py "$dir" "${2:-300}"
elif [[ $mode == neighbors ]]; then
    tdir=$(mktemp -d) rdir=$(mktemp -d) ddir=/var/tmp/evictfs-neighbors
    mkdir -p "$ddir"
    trap 'umount "$tdir" "$rdir" 2>/dev/null || true; rmdir "$tdir" "$rdir"; cleanup' EXIT
    mount -t tmpfs -o size=1G none "$tdir"
    mount -t ramfs none "$rdir"
    umount "$dir"
    mount -t evictfs -o nodev,nosuid,noexec,size=1G,max_files=1024 none "$dir"
    python3 -u tests/neighbors.py "$dir" "$tdir" "$rdir" "$ddir"
elif [[ $mode == edges ]]; then
    gcc -O2 -Wall -Wextra -Werror tests/pins.c -o tests/pins
    # ram0 backs a raw delayed device. ram1 backs ext4 exported over NFS.
    # Reads from either return 'B' bytes about two seconds after submission.
    modprobe brd rd_nr=2 rd_size=16384
    srv=$(mktemp -d) cli=$(mktemp -d)
    edges_cleanup() {
        if mountpoint -q "$cli"; then umount "$cli"; fi
        exportfs -u "127.0.0.1:$srv" 2>/dev/null || true
        if mountpoint -q "$srv"; then umount "$srv"; fi
        dmsetup remove evictfs-nfsdisk 2>/dev/null || true
        dmsetup remove evictfs-delay 2>/dev/null || true
        rmmod brd 2>/dev/null || true
        rmdir "$srv" "$cli"
        cleanup
    }
    trap edges_cleanup EXIT
    head -c 1048576 /dev/zero | tr '\0' B >/dev/ram0
    echo "0 2048 delay /dev/ram0 0 2000" | dmsetup create evictfs-delay
    echo "0 32768 delay /dev/ram1 0 0" | dmsetup create evictfs-nfsdisk
    mkfs.ext4 -q /dev/mapper/evictfs-nfsdisk
    mount /dev/mapper/evictfs-nfsdisk "$srv"
    head -c 65536 /dev/zero | tr '\0' B >"$srv/src"
    sync
    exportfs -o rw,sync,no_root_squash,insecure,fsid=4242 "127.0.0.1:$srv"
    mount -t nfs -o vers=4.2 "127.0.0.1:$srv" "$cli"
    test -s "$cli/src"
    # Delay only reads, and only after setup.
    dmsetup suspend evictfs-nfsdisk
    echo "0 32768 delay /dev/ram1 0 2000 /dev/ram1 0 0" | dmsetup reload evictfs-nfsdisk
    dmsetup resume evictfs-nfsdisk
    tests/pins "$dir" /dev/mapper/evictfs-delay "$cli/src" "$srv/src"
    umount "$dir"
    mount_cache "$dir"
    python3 -u tests/edges.py "$dir"
elif [[ $mode == stress ]]; then
    mount_cache "$aux"
    # Keep a second cache alive while the first one churns.
    python3 -u tests/stress.py "$dir" "${2:-30}" &
    worker=$!
    for i in $(seq 1 25); do
        python3 - "$aux" <<'PY'
import os
import sys
sys.path.insert(0, 'tests')
from common import build, publish, stats
os.chdir(sys.argv[1])
assert not any(stats().values())
fd = build()
os.write(fd, b"other")
publish(fd, "0")
assert stats()["pinned_bytes"] == 5
os.close(fd)
PY
        umount "$aux"
        mount_cache "$aux"
    done
    umount "$aux"
    mount -t evictfs -o nodev,nosuid,noexec,max_dirs=16,"$tree_options" none "$aux"
    python3 -u tests/tree_stress.py "$aux" "${2:-30}" &
    tree_worker=$!
    rc=0
    wait "$worker" || rc=$?
    wait "$tree_worker" || rc=$?
    if ((rc)); then exit "$rc"; fi
    umount "$aux"
    echo "PASS 25 parallel mount/unmount cycles and per-mount isolation"
else
    if [[ $mode == pressure ]]; then export PRESSURE=1; fi
    python3 -u tests/cache.py "$dir"
    python3 -u tests/writes.py "$dir"
    for limit in unlimited limited; do
        options=staging=rename
        if [[ $limit == limited ]]; then options+=,size=64M; fi
        mount -t evictfs -o "nodev,nosuid,noexec,$options" none "$aux"
        python3 -u tests/accounting.py "$aux" "$limit"
        umount "$aux"
    done
    for opt in size=0 size=1 size=18446744073709551615G max_files=0 max_dirs=0 max_dirs=1,max_dirs=2 size=4M,size=8M staging_suffix= staging_suffix=/tmp staging_suffix=.a,staging_suffix=.b \
        lockfiles staging=bad staging=rename,staging=bad \
        staging_suffix=.tmp,staging=rename staging=rename,staging_suffix=.tmp; do
        if mount -t evictfs -o "$opt" none "$aux" 2>/dev/null; then
            echo "invalid mount option accepted: $opt" >&2
            exit 1
        fi
    done
    mount -t evictfs -o "nodev,nosuid,noexec,size=$((4 * $(getconf PAGESIZE) / 1024))K,max_files=8,max_dirs=4" none "$aux"
    python3 -u tests/limits.py "$aux"
    python3 -u tests/directories.py "$aux"
    python3 -u tests/capacity.py "$aux"
    python3 -u tests/replace.py "$aux"
    umount "$aux"
    mount -t evictfs -o nodev,nosuid,noexec,max_files=64 none "$aux"
    python3 -u tests/scan.py "$aux"
    umount "$aux"
    mount -t evictfs -o "nodev,nosuid,noexec,size=$((4 * $(getconf PAGESIZE) / 1024))K,max_files=8,staging_suffix=.tmp" none "$aux"
    python3 -u tests/staging.py "$aux"
    python3 -u tests/capacity.py "$aux" staging
    python3 -u tests/replace.py "$aux" staging
    umount "$aux"
    mount -t evictfs -o "nodev,nosuid,noexec,size=$((4 * $(getconf PAGESIZE) / 1024))K,max_files=8,staging=rename,lockfiles" none "$aux"
    grep -q " $aux evictfs .*,staging=rename,lockfiles" /proc/mounts
    mount -o remount,staging=rename,lockfiles "$aux"
    python3 -u tests/rename.py "$aux"
    python3 -u tests/replace.py "$aux" rename
    umount "$aux"
    if [[ $mode == pressure ]]; then
        mount_cache "$aux"
        python3 -u tests/resident.py "$aux"
        umount "$aux"
        mount -t evictfs -o nodev,nosuid,noexec,size=24M,max_files=32 none "$aux"
        gcc -O2 -Wall -Wextra -Werror -Wl,-z,now tests/charge.c -o tests/charge
        python3 -u tests/cgroup.py "$aux" "$PWD/tests/charge"
        umount "$aux"
    fi
    # Name reuse after rmdir, unlink and eviction, as root and unprivileged.
    ndir=$(mktemp -d)
    cp tests/names.py tests/common.py "$ndir"
    chmod 755 "$ndir"
    chmod 644 "$ndir"/*.py
    for extra in "" ",staging_suffix=.tmp"; do
        mount -t evictfs -o "nodev,nosuid,noexec$extra" none "$aux"
        chmod 755 "$aux"
        mkdir "$aux/root" "$aux/user"
        chmod 1777 "$aux/user"
        python3 -u "$ndir/names.py" "$aux/root" ${extra:+staging}
        setpriv --reuid=65534 --regid=65534 --clear-groups \
            python3 -u "$ndir/names.py" "$aux/user" ${extra:+staging}
        umount "$aux"
    done
    rm -r "$ndir"
    # Options are visible and fixed for the life of the mount.
    mount -t evictfs -o nodev,nosuid,noexec,size=8M,max_files=16,max_dirs=4,staging_suffix=.tmp none "$aux"
    grep -q " $aux evictfs .*,size=8192k,max_files=16,max_dirs=4,staging_suffix=.tmp" /proc/mounts
    for opt in size=16M max_files=32 max_dirs=8 staging_suffix=.part staging=rename lockfiles; do
        if mount -o "remount,$opt" "$aux" 2>/dev/null; then
            echo "remount accepted a changed option: $opt" >&2
            exit 1
        fi
    done
    mount -o remount,size=8M,max_files=16 "$aux"
    grep -q ",size=8192k,max_files=16," /proc/mounts
    umount "$aux"
    echo "PASS mount options shown in /proc/mounts and fixed across remount"
    mount_cache "$aux"
    python3 -u tests/detach.py "$aux"
fi
umount "$dir"
rmmod evictfs
loaded=0
if [[ $mode == stress ]]; then
    for i in $(seq 1 20); do
        insmod ./evictfs.ko
        loaded=1
        mount_cache "$dir"
        umount "$dir"
        rmmod evictfs
        loaded=0
    done
    echo "PASS 20 additional module load/unload cycles"
fi
log=$(dmesg --since "$start")
if grep -E 'BUG:|WARNING:|Oops:|Kernel panic|general protection fault|possible circular locking|Out of memory:|INFO: task .* blocked' <<<"$log"; then
    exit 1
fi
