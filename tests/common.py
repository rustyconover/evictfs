import ctypes
import os

libc = ctypes.CDLL(None, use_errno=True)


def publish(fd, name):
    # linkat(fd, "", AT_FDCWD, name, AT_EMPTY_PATH)
    if libc.linkat(fd, b"", -100, name.encode(), 0x1000):
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))


def expect(code, func, *args):
    try:
        func(*args)
    except OSError as exc:
        if exc.errno != code:
            raise
    else:
        raise AssertionError(f"{func} unexpectedly succeeded")


def reclaim():
    with open("/proc/sys/vm/drop_caches", "w") as f:
        f.write("2\n")


def build():
    return os.open(".", os.O_RDWR | os.O_TMPFILE, 0o600)


def stats():
    mount = f" mounted on {os.getcwd()} with fstype evictfs"
    with open("/proc/self/mountstats") as stream:
        for line in stream:
            if mount in line:
                fields = next(stream).split()
                assert fields[0] == "evictfs", fields
                result = {k: int(v) for k, v in (f.split("=") for f in fields[1:])}
                for unit in ("bytes", "files"):
                    assert result[unit] == result["idle_" + unit] + result["pinned_" + unit]
                return result
    raise AssertionError("no mount statistics for " + mount)
