# KCSAN strict-mode reports in the dcache hash lock

Status: **analyzed, attributed to Linux VFS, not an evictfs bug.** Bounded
evidence; see [Limits](#limits).

## Summary

With KCSAN in strict mode (no report filters), the evictfs diagnostic kernel
occasionally reports a data race on a dcache hash bucket head. Every report
seen so far is a plain write by the holder of a `hlist_bl` bit spinlock
racing a marked access by another CPU, either a lockless RCU reader or a
CPU spinning on the same bit lock. All frames are generic VFS code. None are
in evictfs.

A tmpfs-only kernel with no evictfs module, built from the same tree and
`.config` (build #7), reported eight races of the same family in one run.
It sampled about eight times more often than the evictfs runs, so report
counts are not directly comparable.

Default KCSAN, which assumes aligned plain writes are atomic and reports
only value changes, has never reported these. That filter exists for this
kind of intentional pattern.

## Environment

| | |
|---|---|
| Kernel | Debian `linux-source-6.12`, 6.12.122, build #7, ARM64 under QEMU `virt` |
| Sanitizers | KCSAN (strict mode, `kcsan: strict mode configured`), lockdep, MEMCG |
| Filters disabled | `KCSAN_ASSUME_PLAIN_WRITES_ATOMIC`, `KCSAN_REPORT_VALUE_CHANGE_ONLY` |
| Workload | `tests/diagnostic.c` as PID 1, three iterations, `panic_on_warn=1` |
| Control | `tests/dcache_control.c` on tmpfs, `panic_on_warn=0` to collect all reports, `kcsan.skip_watch=500` (8x the default sampling rate of 4000) |

## Reproduce

```sh
KCSAN_UNFILTERED=1 make kcsan   # evictfs; stops at the first report
KCSAN_UNFILTERED=1 KCSAN_COLLECT=1 KCSAN_SKIP_WATCH=500 make kcsan
                                # evictfs; collects all, fails on evictfs frames
make dcache-control             # tmpfs only; uses the same unfiltered config
```

Consoles are written in the guest to `~/evictfs-debug/console.log` and
`~/evictfs-debug/control/console.log`. Copies from the runs below are in
[docs/kcsan](kcsan/).

## Observed reports

### evictfs: `d_alloc_parallel` / `d_alloc_parallel`

Captured in [kcsan/evictfs-kcsan-console.log](kcsan/evictfs-kcsan-console.log).

```text
read-write (marked) to 0xffff80008131af48 of 8 bytes by task 1 on cpu 0:
 d_alloc_parallel+0x2a8/0xcd8
 __lookup_slow+0xd4/0x1e8
 ... do_faccessat
write to 0xffff80008131af48 of 8 bytes by task 45 on cpu 1:
 d_alloc_parallel+0x694/0xcd8
 lookup_open.isra.0+0x430/0x67c
 ... do_sys_openat2
```

The kernel has no DWARF info, so the offsets were resolved by disassembly:

- `+0x2a8` returns from `__kcsan_check_access(x19, 8, 7)`. Type 7 is
  write, compound and atomic: the `test_and_set_bit_lock()` inside
  `hlist_bl_lock()` on the in-lookup hash bucket.
- `+0x694` returns from `__tsan_unaligned_write8(x19)` on the same bucket.
  The next instructions OR in bit 0. This is `hlist_bl_set_first()` from
  `hlist_bl_add_head()`, a plain store of the new head with the lock bit
  still set, made by the CPU holding the lock.

The spinner's atomic test-and-set writes back the bit that is already set,
so either order leaves the holder's pointer intact. The aligned 64-bit
store is single-copy atomic on ARM64.

### Earlier evictfs report: `__d_lookup_rcu` / `___d_drop`

The first unfiltered run, before this document, reported a marked read in
`__d_lookup_rcu` racing the bucket unlock in `___d_drop` during shrinker
eviction. That console was overwritten by a later run. Its pair matches the
control's `__d_lookup_rcu` / `__d_rehash` report below, with `___d_drop` as
the unlocking writer instead of `__d_rehash`.

### tmpfs control (no evictfs loaded)

Captured in [kcsan/tmpfs-control-console.log](kcsan/tmpfs-control-console.log).
The control completed and logged eight reports:

| Count | Pair |
|---:|---|
| 3 | `lookup_fast` / `vfs_unlink` |
| 2 | `__d_lookup_rcu` / `__d_rehash` |
| 1 | `__d_instantiate` / `step_into` |
| 1 | `inode_permission` / `inode_permission` |
| 1 | `step_into` (unknown origin) |

Disassembly of the `__d_lookup_rcu` / `__d_rehash` pair:

- `__d_lookup_rcu+0x74` returns from a volatile 8-byte read of the bucket:
  `hlist_bl_first_rcu()`, a marked RCU load.
- `__d_rehash+0x11c` follows `stlr` publishing the entry, then a
  plain-write check on the same word. This is `__bit_spin_unlock()`, which
  instruments the clear of the lock bit as a plain write.

The RCU reader masks off the lock bit and validates what it finds with
`d_seq`. The remaining control reports are lockless path-walk reads of
dentry flags, `d_inode` and inode fields, which `d_seq` also revalidates.

## Run log

| Date | Kernel | Mode | Runs | Reports |
|---|---|---|---:|---|
| 2026-12-17 | evictfs | strict | 1 | `__d_lookup_rcu` / `___d_drop` (log lost) |
| 2026-12-17 | tmpfs control | strict | 1 | 8, listed above |
| 2026-12-17 | evictfs | strict | 4 | 1, `d_alloc_parallel` (run 2); runs 1, 3, 4 clean |
| 2026-12-17 | evictfs | strict, collect, skip_watch 4000 | 1 | 0 |
| 2026-12-17 | evictfs | strict, collect, skip_watch 500 | 3 | 0 |
| 2026-12-17 | evictfs | default | earlier runs | 0 |

All collect-mode runs completed three diagnostic iterations (22 checks
each) with `kcsan: strict mode configured` and the KCSAN selftest
passing. The tmpfs control produced reports at the same sampling rate
because it targets one name with create, unlink and lookup in a tight
loop. The evictfs workload spreads across many names and operations.

## Limits

- KCSAN samples accesses. A clean run does not prove absence of races in
  evictfs code. Two reports over five strict runs is a small sample.
- Without `KCSAN_COLLECT=1`, `panic_on_warn=1` stops the evictfs run at
  its first report, which can mask later reports.
- Triage keys on the top frame of each access. An inlined evictfs helper
  would carry its caller's name. Module code is not inlined into the core
  kernel, so a race inside evictfs always shows an `[evictfs]` top frame.
- Only Linux 6.12.122 on ARM64 has been tested in strict mode.
- The attribution rests on disassembly, not source-line debug info.

## Next steps

1. Repeat on a current mainline kernel to see whether upstream has
   annotated these sites.
2. Optionally build with `DEBUG_INFO` to confirm the lines with
   `faddr2line`.
