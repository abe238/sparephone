//! Native pacer for Mac call audio. Implements the internal project notes (not published) behind a plain C ABI.
//!
//! What lives here: the uplink ring (agent speech at 8 kHz, bounded at 30 s), the 16 kHz to 8 kHz decimator, the
//! 8 kHz to 16 kHz interpolator, the 640-byte framer, the watermark decision and the counters. It reads no clock
//! (the caller passes `now`), starts no thread, opens no file or socket, logs nothing, and keeps call audio only in
//! the fixed buffers allocated once in `pa_new`.
//!
//! Locking: two `std::sync::Mutex` values, one for the uplink (decimator, ring, uplink counters) and one for the
//! downlink (interpolator, framer, frame counter). They are never held together except in `pa_counters`, which
//! takes them in the order uplink then downlink and nowhere else takes the second while holding the first.
//! Critical sections copy at most one 4 KiB slice or 20 units, so a hold is microseconds. A lock-free ring was
//! rejected: a flush must drop the queue, reset the decimator and advance the generation as one step, which a
//! single-producer single-consumer ring cannot do without a lock anyway.
//!
//! Every exported function returns an `i32` status (never unwinds into the caller), validates every pointer and
//! length it is handed, and allocates nothing after `pa_new`.
//!
//! The filter is the same arithmetic as sparephone/macbt/pcm.py, step for step (same taps, same summation order,
//! round half to even), so the output is bit-exact against the Python implementation; the differential tests
//! hold it to that.

use std::panic::{catch_unwind, AssertUnwindSafe};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Mutex, MutexGuard, OnceLock};

/// major << 16 | minor. The Python wrapper refuses a library whose value differs.
/// 0x0001_0001: zero-byte feeds change nothing, and only the first close flushes (interface resolution, design review).
pub const ABI_VERSION: u32 = 0x0001_0001;

pub const OK: i32 = 0;
pub const ERR_NULL: i32 = -1;
pub const ERR_LENGTH: i32 = -2;
pub const ERR_CAPACITY: i32 = -3;
pub const ERR_ARG: i32 = -4;
pub const ERR_PANIC: i32 = -100;

const HALF_TAPS: usize = 8;
const BYTES_PER_MS: f64 = 16.0;
const FRAME_BYTES: usize = 640;
const RING_CAP_BYTES: usize = 480_000; // 30 s of 8 kHz s16le
const BYTES_PER_S: f64 = 16_000.0;
const PRIME_BYTES: usize = 2_400; // 150 ms
const PREBUF_S: f64 = 0.15;
const UNDERRUN_WINDOW_S: f64 = 0.25;
const MAX_UNITS_PER_PULL: usize = 20;
const SLICE: usize = 4096; // longest stretch of input handled under one lock hold
const MAX_UPLINK_FEED: usize = 1 << 20;
const MAX_DOWNLINK_FEED: usize = 1 << 16;
const MAX_UNIT_BYTES: usize = 960;

/// The odd taps c(1), c(3), ..., c(15), computed exactly as pcm.py computes them (Python 3.12+ sums floats with
/// compensated summation, so `py_sum` does the same).
fn taps() -> &'static [f64; HALF_TAPS] {
    static TAPS: OnceLock<[f64; HALF_TAPS]> = OnceLock::new();
    TAPS.get_or_init(|| {
        let mut raw = [0.0f64; HALF_TAPS];
        for (j, slot) in raw.iter_mut().enumerate() {
            let m = (2 * j + 1) as f64;
            let window = 0.42
                + 0.5 * (std::f64::consts::PI * m / 16.0).cos()
                + 0.08 * (2.0 * std::f64::consts::PI * m / 16.0).cos();
            *slot = (std::f64::consts::PI * m / 2.0).sin() / (std::f64::consts::PI * m / 2.0) * window;
        }
        let scale = 0.25 / py_sum(&raw);
        let mut out = [0.0f64; HALF_TAPS];
        for j in 0..HALF_TAPS {
            out[j] = raw[j] * scale;
        }
        out
    })
}

/// CPython 3.12+ `sum()` of floats: Neumaier compensated summation starting from integer 0.
fn py_sum(values: &[f64]) -> f64 {
    let mut sum = 0.0f64;
    let mut comp = 0.0f64;
    for &x in values {
        let t = sum + x;
        if t.is_finite() {
            if sum.abs() >= x.abs() {
                comp += (sum - t) + x;
            } else {
                comp += (x - t) + sum;
            }
        }
        sum = t;
    }
    if comp != 0.0 && (sum + comp).is_finite() {
        sum + comp
    } else {
        sum
    }
}

/// Python's `int(round(v))` clamped to s16 (round half to even).
fn clip(v: f64) -> i16 {
    let r = v.round_ties_even();
    if r > 32767.0 {
        32767
    } else if r < -32768.0 {
        -32768
    } else {
        r as i16
    }
}

/// Python's `a // b` for floats with b > 0 (CPython float_floor_div), so the unit count matches at the edges.
fn py_floordiv(a: f64, b: f64) -> f64 {
    let m = a % b;
    let mut div = (a - m) / b;
    if m < 0.0 {
        div -= 1.0; // CPython also adds b to the remainder, which it then ignores for floor division
    }
    if div != 0.0 {
        let mut f = div.floor();
        if div - f > 0.5 {
            f += 1.0;
        }
        f
    } else {
        0.0f64.copysign(a / b)
    }
}

// ---------------------------------------------------------------------------------------------- decimator

/// 16 kHz to 8 kHz. A 32-slot circular window of the newest samples; one output per two inputs once 16 are in.
struct Decimator {
    w: [i16; 32],
    head: usize,
    n: u64,
    carry: Option<u8>,
}

impl Decimator {
    fn new() -> Self {
        Decimator { w: [0; 32], head: 0, n: 0, carry: None }
    }
    fn reset(&mut self) {
        *self = Decimator::new();
    }
    #[inline]
    fn at(&self, d: usize) -> i32 {
        self.w[self.head.wrapping_sub(d) & 31] as i32
    }
    /// Feed one sample; Some(output) when this sample completes one (center is 15 samples back).
    #[inline]
    fn push(&mut self, s: i16, c: &[f64; HALF_TAPS]) -> Option<i16> {
        self.head = (self.head + 1) & 31;
        self.w[self.head] = s;
        self.n = self.n.wrapping_add(1);
        if self.n < 16 || (self.n - 16) & 1 != 0 {
            return None;
        }
        let mut acc = 0.5 * (self.at(15) as f64);
        for j in 0..HALF_TAPS {
            let m = 2 * j + 1;
            acc += c[j] * ((self.at(15 - m) + self.at(15 + m)) as f64);
        }
        Some(clip(acc))
    }
}

// --------------------------------------------------------------------------------------------- interpolator

/// 8 kHz to 16 kHz. A 16-slot circular window; two outputs per input once 9 are in.
struct Interpolator {
    w: [i16; 16],
    head: usize,
    n: u64,
    carry: Option<u8>,
}

impl Interpolator {
    fn new() -> Self {
        Interpolator { w: [0; 16], head: 0, n: 0, carry: None }
    }
    fn reset(&mut self) {
        *self = Interpolator::new();
    }
    #[inline]
    fn at(&self, d: usize) -> i32 {
        self.w[self.head.wrapping_sub(d) & 15] as i32
    }
    /// Feed one sample; Some((copy, interpolated)) for the sample 8 back.
    #[inline]
    fn push(&mut self, s: i16, c: &[f64; HALF_TAPS]) -> Option<(i16, i16)> {
        self.head = (self.head + 1) & 15;
        self.w[self.head] = s;
        self.n = self.n.wrapping_add(1);
        if self.n < 9 {
            return None;
        }
        let mut odd = 0.0f64;
        for j in 0..HALF_TAPS {
            odd += c[j] * ((self.at(8 + j) + self.at(7 - j)) as f64);
        }
        Some((self.at(8) as i16, clip(2.0 * odd)))
    }
}

// ------------------------------------------------------------------------------------------------- ring

struct Ring {
    buf: Box<[u8]>, // RING_CAP_BYTES, allocated once
    start: usize,
    len: usize,
    playing: bool,
    last_data: Option<f64>,
    dry_at: Option<f64>,
    dropped_bytes: u64,
    stale_bytes: u64,
    flushed_bytes: u64,
    flushes: u64,
    underruns: u64,
    primes: u64,
}

impl Ring {
    fn new() -> Self {
        Ring {
            buf: vec![0u8; RING_CAP_BYTES].into_boxed_slice(),
            start: 0,
            len: 0,
            playing: false,
            last_data: None,
            dry_at: None,
            dropped_bytes: 0,
            stale_bytes: 0,
            flushed_bytes: 0,
            flushes: 0,
            underruns: 0,
            primes: 0,
        }
    }
    /// Append one sample (2 bytes); at the cap the oldest sample is dropped and counted.
    #[inline]
    fn push_sample(&mut self, s: i16) {
        if self.len == RING_CAP_BYTES {
            self.start = (self.start + 2) % RING_CAP_BYTES;
            self.len -= 2;
            self.dropped_bytes += 2;
        }
        let b = s.to_le_bytes();
        let at = (self.start + self.len) % RING_CAP_BYTES;
        self.buf[at] = b[0];
        self.buf[(at + 1) % RING_CAP_BYTES] = b[1];
        self.len += 2;
    }
    /// pcm.UplinkRing.take: fills `out` (even length) and returns true, or returns false for a silence unit.
    fn take(&mut self, out: &mut [u8], now: f64) -> bool {
        let n = out.len() & !1;
        if !self.playing {
            let ready = self.len >= PRIME_BYTES;
            let short = self.len > 0 && matches!(self.last_data, Some(t) if now - t >= PREBUF_S);
            if !(ready || short) {
                return false;
            }
            self.playing = true;
            self.primes += 1;
        }
        if self.len == 0 {
            self.playing = false;
            if self.dry_at.is_none() {
                self.dry_at = Some(now);
            }
            return false;
        }
        let k = n.min(self.len);
        let first = (RING_CAP_BYTES - self.start).min(k);
        out[..first].copy_from_slice(&self.buf[self.start..self.start + first]);
        if first < k {
            out[first..k].copy_from_slice(&self.buf[..k - first]);
        }
        self.start = (self.start + k) % RING_CAP_BYTES;
        self.len -= k;
        if k < n {
            for b in &mut out[k..n] {
                *b = 0;
            }
            self.playing = false;
            self.dry_at = Some(now);
        }
        true
    }
    fn flush(&mut self) -> u64 {
        let dropped = self.len as u64;
        self.start = 0;
        self.len = 0;
        self.playing = false;
        self.last_data = None;
        self.dry_at = None;
        self.flushed_bytes += dropped;
        self.flushes += 1;
        dropped
    }
}

// ------------------------------------------------------------------------------------------------ pacer

struct Uplink {
    dec: Decimator,
    ring: Ring,
    closed: bool,
    tx_units: u64,
    tx_silence_units: u64,
    out_empty: u64,
    out_backlog_max_ms: f64,
}

struct Downlink {
    interp: Interpolator,
    frame: [u8; FRAME_BYTES],
    frame_len: usize,
    rx_frames_out: u64,
}

pub struct Pacer {
    unit_bytes: usize,
    unit_ms: f64,
    target_ms: f64,
    budget_ms: f64,
    generation: AtomicU64,
    up: Mutex<Uplink>,
    down: Mutex<Downlink>,
}

fn lock<T>(m: &Mutex<T>) -> MutexGuard<'_, T> {
    // A poisoned lock means an earlier panic; the guarded state is plain integers and arrays, always valid.
    m.lock().unwrap_or_else(|e| e.into_inner())
}

impl Pacer {
    fn new(unit_bytes: usize, target_ms: f64, budget_ms: f64) -> Pacer {
        let _ = taps(); // computed once, here, never on the per-packet path
        Pacer {
            unit_bytes,
            unit_ms: unit_bytes as f64 / BYTES_PER_MS,
            target_ms,
            budget_ms,
            generation: AtomicU64::new(0),
            up: Mutex::new(Uplink {
                dec: Decimator::new(),
                ring: Ring::new(),
                closed: false,
                tx_units: 0,
                tx_silence_units: 0,
                out_empty: 0,
                out_backlog_max_ms: 0.0,
            }),
            down: Mutex::new(Downlink {
                interp: Interpolator::new(),
                frame: [0; FRAME_BYTES],
                frame_len: 0,
                rx_frames_out: 0,
            }),
        }
    }

    /// Returns 1 when everything was queued, 0 when it was stale or the pacer is closed.
    fn feed_uplink(&self, generation: u64, data: &[u8], now: f64) -> i32 {
        let c = taps();
        let mut rest = data;
        loop {
            let take = rest.len().min(SLICE);
            let (slice, tail) = rest.split_at(take);
            {
                let mut up = lock(&self.up);
                if up.closed {
                    return 0;
                }
                if self.generation.load(Ordering::Acquire) != generation {
                    // Dropped BEFORE the filter, so pre-flush audio never touches the freshly reset decimator.
                    up.ring.stale_bytes += (slice.len() + tail.len()) as u64;
                    return 0;
                }
                if data.is_empty() {
                    return 1; // zero bytes change nothing: not an arrival, so no last_data refresh and no dry-marker clear
                }
                if let Some(t) = up.ring.dry_at {
                    if now - t <= UNDERRUN_WINDOW_S {
                        up.ring.underruns += 1;
                    }
                    up.ring.dry_at = None;
                }
                let Uplink { dec, ring, .. } = &mut *up;
                for &b in slice {
                    match dec.carry.take() {
                        None => dec.carry = Some(b),
                        Some(lo) => {
                            if let Some(s) = dec.push(i16::from_le_bytes([lo, b]), c) {
                                ring.push_sample(s);
                            }
                        }
                    }
                }
                ring.last_data = Some(now);
            }
            if tail.is_empty() {
                break;
            }
            rest = tail;
        }
        1
    }

    fn pull_uplink(&self, now: f64, outstanding_ms: f64, out: &mut [u8], count: &mut u32) -> i32 {
        let room = self.target_ms - outstanding_ms;
        let mut n = py_floordiv(room + 1e-9, self.unit_ms);
        if n < 0.0 {
            n = 0.0;
        }
        let mut n = (n as usize).min(MAX_UNITS_PER_PULL);
        while n > 0 && outstanding_ms + (n as f64) * self.unit_ms > self.budget_ms {
            n -= 1;
        }
        if out.len() < n * self.unit_bytes {
            return ERR_CAPACITY;
        }
        let mut up = lock(&self.up);
        let mut silent = 0u64;
        for i in 0..n {
            let unit = &mut out[i * self.unit_bytes..(i + 1) * self.unit_bytes];
            if !up.ring.take(unit, now) {
                for b in unit.iter_mut() {
                    *b = 0;
                }
                silent += 1;
            }
        }
        if outstanding_ms <= 0.0 {
            up.out_empty += 1;
        }
        up.tx_units += n as u64;
        up.tx_silence_units += silent;
        let peak = outstanding_ms + (n as f64) * self.unit_ms;
        if peak > up.out_backlog_max_ms {
            up.out_backlog_max_ms = peak;
        }
        *count = n as u32;
        OK
    }

    fn flush_uplink(&self) -> f64 {
        let mut up = lock(&self.up);
        up.dec.reset();
        let dropped = up.ring.flush();
        self.generation.fetch_add(1, Ordering::Release);
        dropped as f64 / BYTES_PER_S
    }

    fn feed_downlink(&self, data: &[u8], out: &mut [u8], out_len: &mut usize) -> i32 {
        let c = taps();
        let mut dn = lock(&self.down);
        let samples = (dn.interp.carry.is_some() as usize + data.len()) / 2;
        let frames_max = (dn.frame_len + 4 * samples) / FRAME_BYTES;
        if out.len() < frames_max * FRAME_BYTES {
            return ERR_CAPACITY;
        }
        let Downlink { interp, frame, frame_len, rx_frames_out } = &mut *dn;
        let mut written = 0usize;
        for &b in data {
            match interp.carry.take() {
                None => interp.carry = Some(b),
                Some(lo) => {
                    if let Some((a, odd)) = interp.push(i16::from_le_bytes([lo, b]), c) {
                        let pair = [a.to_le_bytes(), odd.to_le_bytes()];
                        for two in pair {
                            frame[*frame_len] = two[0];
                            frame[*frame_len + 1] = two[1];
                            *frame_len += 2;
                            if *frame_len == FRAME_BYTES {
                                out[written..written + FRAME_BYTES].copy_from_slice(&frame[..]);
                                written += FRAME_BYTES;
                                *frame_len = 0;
                                *rx_frames_out += 1;
                            }
                        }
                    }
                }
            }
        }
        *out_len = written;
        OK
    }

    fn reset_downlink(&self) {
        let mut dn = lock(&self.down);
        dn.interp.reset();
        dn.frame_len = 0;
    }

    fn close(&self) {
        {
            let mut up = lock(&self.up);
            if !up.closed {
                // The first close is also a flush (tx_flushes counts it, the generation changes); a repeat does nothing.
                up.closed = true;
                up.dec.reset();
                up.ring.flush();
                self.generation.fetch_add(1, Ordering::Release);
            }
        }
        self.reset_downlink();
    }
}

// ------------------------------------------------------------------------------------------------ C ABI

/// Counters, plain numbers only. Field order and sizes are part of the ABI (`pa_counters_size`).
#[repr(C)]
#[derive(Default, Clone, Copy)]
pub struct PaCounters {
    pub tx_units: u64,
    pub tx_silence_units: u64,
    pub tx_underruns: u64,
    pub tx_dropped_bytes: u64,
    pub tx_flushed_bytes: u64,
    pub tx_stale_bytes: u64,
    pub tx_flushes: u64,
    pub tx_queued_bytes: u64,
    pub out_empty: u64,
    pub rx_frames_out: u64,
    pub tx_primes: u64,
    pub out_backlog_max_ms: f64,
}

fn guarded<F: FnOnce() -> i32>(f: F) -> i32 {
    catch_unwind(AssertUnwindSafe(f)).unwrap_or(ERR_PANIC)
}

/// Borrow the handle. SAFETY invariant (caller side, documented in the header comment of the Python wrapper):
/// `h` came from `pa_new`, has not been passed to `pa_free`, and `pa_free` is not running concurrently.
unsafe fn handle<'a>(h: *const Pacer) -> Option<&'a Pacer> {
    // SAFETY: non-null checked here; validity and lifetime per the invariant above.
    unsafe { h.as_ref() }
}

#[no_mangle]
pub extern "C" fn pa_abi_version() -> u32 {
    ABI_VERSION
}

#[no_mangle]
pub extern "C" fn pa_counters_size() -> u32 {
    std::mem::size_of::<PaCounters>() as u32
}

#[no_mangle]
pub extern "C" fn pa_ring_cap_bytes() -> u32 {
    RING_CAP_BYTES as u32
}

/// One filter tap, for the bit-exactness check against pcm.py. Out of range reads 0.
#[no_mangle]
pub extern "C" fn pa_tap(index: u32) -> f64 {
    taps().get(index as usize).copied().unwrap_or(0.0)
}

/// Returns null for invalid parameters (unit_bytes even and 2..=960; 0 < target_ms <= budget_ms <= 1000).
#[no_mangle]
pub extern "C" fn pa_new(unit_bytes: u32, target_ms: f64, budget_ms: f64) -> *mut Pacer {
    let u = unit_bytes as usize;
    let ok = (2..=MAX_UNIT_BYTES).contains(&u)
        && u % 2 == 0
        && target_ms.is_finite()
        && budget_ms.is_finite()
        && target_ms > 0.0
        && target_ms <= budget_ms
        && budget_ms <= 1000.0;
    if !ok {
        return std::ptr::null_mut();
    }
    match catch_unwind(|| Box::new(Pacer::new(u, target_ms, budget_ms))) {
        Ok(b) => Box::into_raw(b),
        Err(_) => std::ptr::null_mut(),
    }
}

/// # Safety
/// `h` must be null or a pointer from `pa_new` that no other thread is using or freeing.
#[no_mangle]
pub unsafe extern "C" fn pa_free(h: *mut Pacer) {
    if !h.is_null() {
        // SAFETY: by the contract above `h` is the unique owner's pointer from Box::into_raw.
        let _ = catch_unwind(AssertUnwindSafe(|| drop(unsafe { Box::from_raw(h) })));
    }
}

/// # Safety
/// `h` is a live handle (see `handle`).
#[no_mangle]
pub unsafe extern "C" fn pa_generation(h: *const Pacer, out: *mut u64) -> i32 {
    guarded(|| {
        // SAFETY: caller contract.
        let (Some(p), false) = (unsafe { handle(h) }, out.is_null()) else { return ERR_NULL };
        // SAFETY: `out` is non-null; the caller guarantees it points to a writable u64.
        unsafe { *out = p.generation.load(Ordering::Acquire) };
        OK
    })
}

/// Returns 1 queued, 0 stale or closed, negative on error.
/// # Safety
/// `h` is a live handle; `data` is readable for `len` bytes (or null with len 0).
#[no_mangle]
pub unsafe extern "C" fn pa_feed_uplink(h: *const Pacer, generation: u64, data: *const u8, len: usize, now: f64) -> i32 {
    guarded(|| {
        // SAFETY: caller contract.
        let Some(p) = (unsafe { handle(h) }) else { return ERR_NULL };
        if len > MAX_UPLINK_FEED || !now.is_finite() {
            return if len > MAX_UPLINK_FEED { ERR_LENGTH } else { ERR_ARG };
        }
        let slice: &[u8] = if len == 0 {
            &[]
        } else if data.is_null() {
            return ERR_NULL;
        } else {
            // SAFETY: non-null, len bounded above, caller guarantees `len` readable bytes that stay unchanged for the call.
            unsafe { std::slice::from_raw_parts(data, len) }
        };
        p.feed_uplink(generation, slice, now)
    })
}

/// # Safety
/// `h` is a live handle; `out` is writable for `out_cap` bytes; `count` is a writable u32.
#[no_mangle]
pub unsafe extern "C" fn pa_pull_uplink(h: *const Pacer, now: f64, outstanding_ms: f64, out: *mut u8, out_cap: usize, count: *mut u32) -> i32 {
    guarded(|| {
        // SAFETY: caller contract.
        let Some(p) = (unsafe { handle(h) }) else { return ERR_NULL };
        if out.is_null() || count.is_null() {
            return ERR_NULL;
        }
        if !now.is_finite() || !outstanding_ms.is_finite() {
            return ERR_ARG;
        }
        if out_cap > MAX_UNITS_PER_PULL * MAX_UNIT_BYTES {
            return ERR_LENGTH;
        }
        // SAFETY: non-null; out_cap bounded above; caller guarantees the bytes are writable and not aliased.
        let buf = unsafe { std::slice::from_raw_parts_mut(out, out_cap) };
        let mut n = 0u32;
        let rc = p.pull_uplink(now, outstanding_ms, buf, &mut n);
        // SAFETY: non-null, writable u32 per the contract.
        unsafe { *count = n };
        rc
    })
}

/// Returns the seconds dropped through `dropped_s`.
/// # Safety
/// `h` is a live handle; `dropped_s` is a writable f64.
#[no_mangle]
pub unsafe extern "C" fn pa_flush_uplink(h: *const Pacer, dropped_s: *mut f64) -> i32 {
    guarded(|| {
        // SAFETY: caller contract.
        let (Some(p), false) = (unsafe { handle(h) }, dropped_s.is_null()) else { return ERR_NULL };
        let d = p.flush_uplink();
        // SAFETY: non-null writable f64.
        unsafe { *dropped_s = d };
        OK
    })
}

/// `out` must hold every whole frame the input can complete; `out_len` receives the bytes written.
/// # Safety
/// `h` is a live handle; `data` readable for `len`; `out` writable for `out_cap`; `out_len` writable.
#[no_mangle]
pub unsafe extern "C" fn pa_feed_downlink(h: *const Pacer, data: *const u8, len: usize, out: *mut u8, out_cap: usize, out_len: *mut usize) -> i32 {
    guarded(|| {
        // SAFETY: caller contract.
        let Some(p) = (unsafe { handle(h) }) else { return ERR_NULL };
        if out_len.is_null() || (out.is_null() && out_cap != 0) || (data.is_null() && len != 0) {
            return ERR_NULL;
        }
        if len > MAX_DOWNLINK_FEED || out_cap > 4 * MAX_DOWNLINK_FEED {
            return ERR_LENGTH;
        }
        let input: &[u8] = if len == 0 {
            &[]
        } else {
            // SAFETY: non-null, bounded, caller guarantees readable bytes.
            unsafe { std::slice::from_raw_parts(data, len) }
        };
        let output: &mut [u8] = if out_cap == 0 {
            &mut []
        } else {
            // SAFETY: non-null, bounded, caller guarantees writable bytes not aliasing `data`.
            unsafe { std::slice::from_raw_parts_mut(out, out_cap) }
        };
        let mut written = 0usize;
        let rc = p.feed_downlink(input, output, &mut written);
        // SAFETY: non-null writable usize.
        unsafe { *out_len = if rc == OK { written } else { 0 } };
        rc
    })
}

/// # Safety
/// `h` is a live handle.
#[no_mangle]
pub unsafe extern "C" fn pa_reset_downlink(h: *const Pacer) -> i32 {
    guarded(|| {
        // SAFETY: caller contract.
        let Some(p) = (unsafe { handle(h) }) else { return ERR_NULL };
        p.reset_downlink();
        OK
    })
}

/// # Safety
/// `h` is a live handle; `out` is a writable `PaCounters`.
#[no_mangle]
pub unsafe extern "C" fn pa_counters(h: *const Pacer, out: *mut PaCounters) -> i32 {
    guarded(|| {
        // SAFETY: caller contract.
        let (Some(p), false) = (unsafe { handle(h) }, out.is_null()) else { return ERR_NULL };
        let c = {
            let up = lock(&p.up);
            let mut c = PaCounters {
                tx_units: up.tx_units,
                tx_silence_units: up.tx_silence_units,
                tx_underruns: up.ring.underruns,
                tx_dropped_bytes: up.ring.dropped_bytes,
                tx_flushed_bytes: up.ring.flushed_bytes,
                tx_stale_bytes: up.ring.stale_bytes,
                tx_flushes: up.ring.flushes,
                tx_queued_bytes: up.ring.len as u64,
                out_empty: up.out_empty,
                tx_primes: up.ring.primes,
                out_backlog_max_ms: up.out_backlog_max_ms,
                ..PaCounters::default()
            };
            let dn = lock(&p.down);
            c.rx_frames_out = dn.rx_frames_out;
            c
        };
        // SAFETY: non-null writable PaCounters.
        unsafe { *out = c };
        OK
    })
}

/// # Safety
/// `h` is a live handle.
#[no_mangle]
pub unsafe extern "C" fn pa_close(h: *const Pacer) -> i32 {
    guarded(|| {
        // SAFETY: caller contract.
        let Some(p) = (unsafe { handle(h) }) else { return ERR_NULL };
        p.close();
        OK
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn tone(n: usize) -> Vec<u8> {
        (0..n).flat_map(|i| (((i as f64 * 0.1).sin() * 8000.0) as i16).to_le_bytes()).collect()
    }

    #[test]
    fn taps_sum_to_a_quarter() {
        let s: f64 = taps().iter().sum();
        assert!((s - 0.25).abs() < 1e-12);
    }

    #[test]
    fn bad_parameters_give_null() {
        assert!(pa_new(0, 30.0, 45.0).is_null());
        assert!(pa_new(47, 30.0, 45.0).is_null());
        assert!(pa_new(48, f64::NAN, 45.0).is_null());
        assert!(pa_new(48, 50.0, 45.0).is_null());
        assert!(pa_new(1000, 30.0, 45.0).is_null());
    }

    #[test]
    fn the_ring_never_exceeds_the_cap_and_counts_what_it_drops() {
        let p = Pacer::new(48, 30.0, 45.0);
        let data = tone(16_000 * 40); // 40 s at 16 kHz
        for chunk in data.chunks(3201) {
            p.feed_uplink(0, chunk, 0.0);
        }
        let up = lock(&p.up);
        assert!(up.ring.len <= RING_CAP_BYTES);
        assert!(up.ring.dropped_bytes > 0);
    }

    #[test]
    fn a_wrapped_ring_reads_back_in_order() {
        let mut r = Ring::new();
        let half = RING_CAP_BYTES / 2;
        for i in 0..(half - 3) {
            r.push_sample(i as i16);
        }
        let mut sink = vec![0u8; RING_CAP_BYTES - 6 - 8];
        r.playing = true;
        assert!(r.take(&mut sink, 0.0)); // start is now near the end of the buffer
        for i in 0..8 {
            r.push_sample(1000 + i); // these wrap around the end
        }
        let mut out = [0u8; 8 + 8];
        assert!(r.take(&mut out, 0.0));
        let got: Vec<i16> = out.chunks(2).map(|c| i16::from_le_bytes([c[0], c[1]])).collect();
        let tail: Vec<i16> = ((half - 3 - 4)..(half - 3)).map(|i| i as i16).collect();
        assert_eq!(&got[..4], &tail[..]);
        assert_eq!(&got[4..], &[1000, 1001, 1002, 1003, 1004, 1005, 1006, 1007][..4]);
    }

    #[test]
    fn capacity_and_null_are_refused_not_trusted() {
        let h = pa_new(48, 30.0, 45.0);
        assert!(!h.is_null());
        let mut n = 0u32;
        let mut buf = [0u8; 10];
        // SAFETY: h is live, buf and n are valid.
        unsafe {
            assert_eq!(pa_pull_uplink(h, 0.0, 0.0, buf.as_mut_ptr(), buf.len(), &mut n), ERR_CAPACITY);
            assert_eq!(pa_pull_uplink(h, 0.0, 0.0, std::ptr::null_mut(), 0, &mut n), ERR_NULL);
            assert_eq!(pa_pull_uplink(h, f64::NAN, 0.0, buf.as_mut_ptr(), buf.len(), &mut n), ERR_ARG);
            assert_eq!(pa_feed_uplink(h, 0, std::ptr::null(), 5, 0.0), ERR_NULL);
            assert_eq!(pa_feed_uplink(h, 0, std::ptr::null(), 0, 0.0), 1);
            assert_eq!(pa_feed_uplink(std::ptr::null(), 0, std::ptr::null(), 0, 0.0), ERR_NULL);
            pa_free(h);
        }
    }
}
