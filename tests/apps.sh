#!/bin/bash
# Dedicated Debian ARM64 guest. Application binaries run as the login user.
set -euo pipefail
work="$HOME/.cache/evictfs-duckdb-2.0.1"
mkdir -p "$work"
if [[ ! -x $work/duckdb ]]; then
    archive="$work/duckdb.tar.gz"
    curl -fsSL --retry 2 -o "$archive" https://github.com/duckdb/duckdb/releases/download/v2.0.1/duckdb-cli-linux-arm64.tar.gz
    echo "84e37891fcc45c887e30220f51a4914995cd8174139e87f8efd311ac83c956a7  $archive" | sha256sum -c -
    tar -C "$work" -xzf "$archive" duckdb
fi
export HOME="$work"
"$work/duckdb" -init /dev/null -c 'INSTALL httpfs; INSTALL cache_httpfs FROM community;'
# Extract Debian's binary without installing or starting a system service.
nginx="$work/usr/sbin/nginx"
if [[ ! -x $nginx ]]; then
    (cd "$work"; apt-get download nginx; dpkg-deb -x nginx_*.deb .)
fi
"$nginx" -v
dir=$(mktemp -d)
sudo insmod ./evictfs.ko
cleanup() {
    if mountpoint -q "$dir"; then sudo umount "$dir"; fi
    rmdir "$dir"
    sudo rmmod evictfs
}
trap cleanup EXIT
run_app() {
    echo "Testing ${2##*/} with $1"
    sudo mount -t evictfs -o "nodev,nosuid,noexec,$1,size=${3:-128M},max_files=128" none "$dir"
    sudo chown "$(id -u):$(id -g)" "$dir"
    python3 tests/apps.py "$2" "$dir"
    sudo umount "$dir"
}
run_app staging_suffix=.httpfs_local_cache "$work/duckdb"
run_app 'staging_suffix=.??????????' "$nginx" 4M
run_app staging=rename "$work/duckdb"
run_app staging=rename "$nginx" 4M
