#!/bin/bash
# Native Linux host. Extract the pinned RPMs without installing either kernel.
set -euo pipefail
cd "$(dirname "$0")/.."
arch=$(uname -m)
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
case $arch in aarch64|x86_64) ;; *) echo "Unsupported host $arch" >&2; exit 2 ;; esac
for branch in 6.12 6.18; do
    echo "Testing Amazon Linux 2023 kernel $branch on $arch"
    root="$tmp/$branch"
    mkdir "$root"
    while read -r digest rpm; do
        [[ $rpm == kernel"$branch"-*."$arch".rpm ]] || continue
        (
            cd "$root"
            curl --retry 3 -fsS "https://cdn.amazonlinux.com/al2023/blobstore/$digest/$rpm" -o "$rpm"
            printf '%s  %s\n' "$digest" "$rpm" | sha256sum -c -
            rpm2cpio "$rpm" | cpio --quiet -idm --no-absolute-filenames
        )
    done < tests/al2023.sha256
    kernels=("$root"/usr/src/kernels/"$branch".*."$arch")
    [[ ${#kernels[@]} == 1 && -f ${kernels[0]}/Module.symvers ]]
    bash tests/boot-kernel.sh "${kernels[0]}" "$root/lib/modules/${kernels[0]##*/}/vmlinuz"
done
