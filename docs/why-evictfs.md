# Why let Linux forget a whole file?

Suppose an HTTP proxy has just finished sending a 256 KiB response. It
might serve that response another thousand times today. It might never
serve it again. Either way, the origin still has a copy.

Now a query on the same machine needs another gigabyte of memory. How
many cached responses should the proxy throw away?

The proxy knows which responses are expensive to fetch. Linux knows
which allocations are stalling. In a conventional file cache, somebody
has to put those two pieces of information together.

## A cache miss in the middle of a file

With a disk behind the page cache, Linux has a good answer. It can drop
a clean page, keep the filename and read the page back if anyone asks.
A reader halfway through sending a response might wait for a disk read.
It can still finish.

Take the disk away and that choice disappears. Imagine dropping the
third page of a cached response. Returning zeros would corrupt the
response. Returning a read error after the proxy has sent headers and
half the body leaves it with few good options.

There is a much better time to find out the response is gone. At
`open()`, the proxy can still ask the origin for a fresh copy.

That's the idea behind [evictfs](../README.md). Keep the data in the
Linux page cache. Allow Linux to remove an entire idle file. Once a
reader opens the file, keep that version available until the reader
is done.

## Why a size limit doesn't settle it

In an 8 GiB VM, a 4 GiB tmpfs cache looks reasonable while the rest of
the workload fits in 2 GiB. When the workload grows to 5 GiB, the same
cache is too large. A lower fixed ceiling leaves RAM idle during the
quiet hours. Swap can preserve tmpfs data, but for a disposable object
you might prefer to fetch it again.

A cleanup daemon is a reasonable solution. We wrote one to see how far
it would get. Every quarter second, plus the time spent scanning, it
looked for old files to remove. It watched both available memory and
Linux pressure stall information. In the recorded tests the available
memory threshold triggered every pressure cleanup.

Four clients requested 256 KiB files from a working set twice the size of
the cache. A separate process grew to 5 GiB, held it for 30 seconds and
released it. It did that three times.

![Cache occupancy through three allocation cycles](images/pressure.svg)

During the ramps and holds, evictfs served about **41 more hits per
1,000 requests**. The daemon kept a larger safety margin. It also had
the better worst-case result. The median of each run's slowest hit was
1.230 ms with the daemon and 4.421 ms with evictfs.

Both let the competing allocation finish. When we left only the
capacity rule enabled, Linux killed the allocator in all three trials.

Those results depend on policy. Changing the daemon's threshold would
change how much it kept. The evictfs runs also predate today's
second-chance eviction policy. The [workload, thresholds and data](../bench/sidebyside/README.md)
are available if you want to try a different tradeoff.

## The awkward part is deciding when a file is complete

Consider a worker that creates a file, sets its length to 1 MiB, writes
half the data and dies. Linux closes its descriptors. The file has the
right length. Should the next reader trust it?

For evictfs, the writer has to do one more thing. A client that writes a
temporary file and renames it already supplies that signal. On a staging
mount the temporary name stays out of directory listings. Rename makes
the finished object visible. Code that uses unnamed temporary files can
publish with `linkat()` instead.

That also gives us a way to refresh a popular key. Replace its name while
a reader is still sending yesterday's copy. The next reader gets today's
copy. Both versions take up RAM until the first reader finishes.

## Where this fits

If a miss is cheap, the data is reproducible and your client already
publishes by rename, try the [two-file demo](../README.md#try-it-in-a-vm).
Then measure your own workload. In the [first alpha read tests](../bench/README.md#first-alpha),
four workers reading 64 KiB files benefited, while four workers opening
and closing 4 KiB files did better on tmpfs.

If your program rewrites files in place, needs them to survive memory
pressure or holds every file open, evictfs has little to offer it. The
useful case is the gap between requests, when a file is worth keeping
only as long as somebody else doesn't need the RAM.

[How the kernel enforces that rule](design.md) · [Application examples](../WRITES.md)
