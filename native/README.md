# native/: the compiled pacer for Mac call audio

A Rust library with a plain C ABI, loaded through ctypes by `sparephone/macbt/pacer_native.py`. It implements the pacer
interface in the internal project notes (not published) (rings, the two resamplers, the watermark decision, flush with a
generation counter, the counters) so the timing-sensitive core of call audio does not run inside the Python
interpreter. Design notes, ambiguities and numbers: the internal project notes (not published).

## Why Rust with a C ABI (and not C)

1. Both toolchains exist on the build machine (`cc`/clang and cargo 1.97.1); the choice is a design one.
2. The hot path parses 16-bit audio from a hostile phone into fixed buffers. Bounds-checked slices, no manual
   `malloc`, and no integer wraparound (`overflow-checks = true`) make the worst bug a counted error, not memory corruption.
3. `unsafe` exists only at the FFI edge: each exported function turns a raw pointer and length into a slice after
   checking null and a maximum length, and each such block carries a `SAFETY` comment (a test fails on one without).
4. The ABI is a dozen C functions (`pa_new`, `pa_feed_uplink`, ...), so the loader is the same as it would be for C.
5. No third-party crate: `[dependencies]` is empty, and a test keeps it that way. The library uses `std` only.
6. A C version would need no Rust at build time but would repeat the same bounds checks by hand.
7. Cost: building needs `cargo`. Installing does not, if a prebuilt library ships (below).
8. Panics never cross the boundary: every export runs under `catch_unwind` and returns an error code.
9. The filter is the same arithmetic as `pcm.py`, step for step, so output is bit-identical (the differential test compares with `==`).
10. Locks are `std` mutexes (two, never nested except when reading counters); see the design doc for why not lock-free.

## The honest limit

Moving the ring, the filters and the pacing decision into compiled code removes interpreter and garbage-collection
pauses from that work. It does not isolate the last hop. The units still go through the Python Bluetooth library that
owns the USB device (`transport.write` on the Python event loop), the caller still passes through ctypes, and the library is loaded with `PyDLL`, which holds the GIL during a call (a
call that released it would have to win it back, measured at 738 us per tick under a busy thread against 2.5 us when held). A stalled event loop still delivers late packets. The
benchmark in the design doc shows what the native core buys and where it stops.

## Build

```
native/build.sh            # cargo test + release build into native/build/ (git-ignored), prints the SHA-256
```

Output: `native/build/libsparephone_pacer.dylib` and `libsparephone_pacer.dylib.sha256`. The script builds a universal
library (arm64 and x86_64, joined by `lipo`) when both Rust targets are installed (`rustup target add x86_64-apple-darwin`),
and the host architecture otherwise; it signs ad hoc because arm64 refuses unsigned code. Nothing builds at import or
install time and the binary is never committed.

## How it is selected, and how to turn it off

The wrapper `pacer_native.py` loads the library from `$SPAREPHONE_NATIVE_PACER_LIB`, else `native/build/`. If the
file is missing, fails its `.sha256` sidecar, has another ABI version or will not load, `available()` is False and the
caller keeps the Python pacer. The selection setting is the existing `SPAREPHONE_MAC_PACER` (`python`, the default, or `native`)
once `pacer_native.register()` has been wired into `pacer.py` (the one line that is not in this change; see the design doc).
To turn it off: leave the setting at `python`, or delete `native/build/`.

## Shipping a prebuilt universal binary, and verifying it

A release builds on a machine with both Rust targets, signs the dylib with a Developer ID identity (`codesign --sign
"Developer ID Application: ..." --timestamp --options runtime`), notarizes it, and attaches three files to the release:
the dylib, its `.sha256`, and the commit it was built from. A user verifies, before placing it in `native/build/`:

```
shasum -a 256 -c libsparephone_pacer.dylib.sha256     # the hash matches the published one
lipo -archs libsparephone_pacer.dylib                  # arm64 x86_64
codesign --verify --strict --verbose=2 libsparephone_pacer.dylib
```

and compares the hash with the one printed by `native/build.sh` on a machine that built the same commit (the build is
not guaranteed to be byte-reproducible: signatures differ, so compare the `lipo`-ed slices' `__TEXT` if that matters).
The sidecar check inside the wrapper catches a damaged or swapped file; it cannot stop someone who can write both files.
