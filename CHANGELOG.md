# Release notes

## v0.1.0-alpha.1

First experimental source release. Use a disposable VM with trusted cache
workers. Build the module against the exact kernel you intend to run.

### What to try

- Cache a response, keep a reader open and fill the mount. Linux can evict
  idle files while that reader finishes.
- Publish an unnamed file with `linkat()` or use `staging=rename` with
  applications that already publish by rename. Replace a key repeatedly
  while readers hold older versions.
- Set limits on logical size, files and directories. Inspect per-mount
  counters in `/proc/self/mountstats` during quota or memory pressure.

### Tested configurations

The Amazon Linux 2023 kernels 6.12.120 and 6.18.65 passed diskless QEMU
tests on ARM64 and x86-64. Debian ARM64 6.12.122 also ran the integration,
pressure and application suites. The full Amazon Linux EC2 installation
remains unverified. Linux 6.1 is unsupported.

### Known limitations

- Files can disappear between listing and open. Applications must handle
  misses. Published files cannot be rewritten in place. A plain close does
  not publish a file.
- Pinned versions can exhaust the mount. Its logical size limit excludes
  metadata and some memory retained through external references.
- Small-file open and close costs and latency under pressure need more
  work. The userspace comparison predates the current eviction policy.

### Run the demo

On a fresh Amazon Linux 2023 VM running 6.12 or 6.18, download
`evictfs-0.1.0-alpha.1.tar.gz` and `SHA256SUMS` from the release assets.
Run the following as `ec2-user` in the download directory.

```sh
sha256sum -c SHA256SUMS
tar -xzf evictfs-0.1.0-alpha.1.tar.gz
cd evictfs-0.1.0-alpha.1
./scripts/try-evictfs
```

The script installs build dependencies, loads an unsigned module with
`sudo`, demonstrates whole-file eviction, then unmounts and unloads it.
If the kernel requires a trusted signature, use the QEMU tests instead.

[Design](https://github.com/rustyconover/evictfs/blob/v0.1.0-alpha.1/docs/design.md) · [Test coverage](https://github.com/rustyconover/evictfs/blob/v0.1.0-alpha.1/docs/testing.md) · [Read benchmarks](https://github.com/rustyconover/evictfs/blob/v0.1.0-alpha.1/bench/README.md#first-alpha)
