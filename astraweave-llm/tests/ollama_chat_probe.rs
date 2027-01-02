#![cfg(feature = "ollama")]

//! Closed-port checks for `OllamaChatClient`.
//!
//! `CARGO_BIN_EXE_ollama_chat_probe` is an absolute path on the machine that
//! compiled the test. Windows partition jobs only have the nextest archive, so
//! profile `ci-pr-archive` skips this target and the archive build job runs it.

/// `CARGO_BIN_EXE_*` is absolute and already ends in `.exe` on Windows.
/// If a toolchain omits that suffix, try it before giving up.
fn probe_exe(compiled: &str) -> std::path::PathBuf {
    let path = std::path::PathBuf::from(compiled);
    if path.is_file() {
        return path;
    }
    if path
        .extension()
        .is_some_and(|ext| ext.eq_ignore_ascii_case("exe"))
    {
        return path;
    }
    let mut with_suffix = path.clone().into_os_string();
    with_suffix.push(".exe");
    let exe = std::path::PathBuf::from(with_suffix);
    if exe.is_file() {
        exe
    } else {
        path
    }
}

fn ollama_chat_probe(mode: &str) -> std::process::Output {
    // The default client is low-latency, so `complete` skips the non-stream
    // attempts and reads `OLLAMA_TIMEOUT_SECS`. `Command::env` does not call `set_var`.
    // A closed port fails without a body. Windows CI recorded about one second
    // for that failure. This kill is 2s. Header and body waits for a 1s client
    // timeout use the same 2s kill. `run_complete` stays at 3s. The 4s, 8s, and
    // 10s checks are kill limits. Token and error text are the asserts.
    // Elapsed margins are not.
    let exe = probe_exe(env!("CARGO_BIN_EXE_ollama_chat_probe"));
    let (mut child, stdout_task, stderr_task) = piped_child(
        std::process::Command::new(&exe)
            .arg(mode)
            .env("OLLAMA_LOW_LATENCY", "1")
            .env("OLLAMA_TIMEOUT_SECS", "1")
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped()),
    );
    let status = wait_for_exit(&mut child, std::time::Duration::from_secs(2), mode);
    joined_output(status, stdout_task, stderr_task)
}

#[test]
fn test_ollama_client_connection_error() {
    let out = ollama_chat_probe("complete");
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert!(
        !out.status.success(),
        "closed port should fail: {stdout} {stderr}"
    );
    let err = stdout.to_lowercase();
    assert!(
        err.contains("error") || err.contains("fail") || err.contains("timeout"),
        "{stdout} {stderr}"
    );
}

#[test]
fn test_ollama_batch_execution() {
    let out = ollama_chat_probe("batch");
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert!(
        !out.status.success(),
        "closed port should fail: {stdout} {stderr}"
    );
}

/// Cap on each blocking `read` while draining a request or the post-close socket.
///
/// This is not a pause inserted to win a race. A `read` that receives nothing
/// returns after 2s, which unblocks that call. Bytes that keep arriving inside
/// the cap keep the read loop running; there is no separate deadline for the
/// whole loop.
const MOCK_READ_TIMEOUT: std::time::Duration = std::time::Duration::from_secs(2);

/// Header and body reads share this buffer. Bytes past `Content-Length` that
/// arrived in the same read are dropped with it.
const READ_CHUNK: usize = 1024;

/// A mock thread is joined within this bound after shutdown. It covers one
/// request read already inside `MOCK_READ_TIMEOUT` and the half-close read
/// after it. It is not a client timeout.
const MOCK_JOIN_BOUND: std::time::Duration = std::time::Duration::from_secs(6);

/// Gap between NDJSON chunks in `serve_slow_chunks`.
///
/// Sixty of these outlast the 2s idle timeout and still finish inside the 8s
/// kill only when each wait is 50 ms. [`gap_elapsed`] is that wait. A shutdown
/// already queued on the receiver returns without waiting.
const CHUNK_GAP: std::time::Duration = std::time::Duration::from_millis(50);

/// `wait_until_socket_peek` applies this to each `peek`.
const PEEK_WAIT: std::time::Duration = std::time::Duration::from_millis(50);

const PHASE_NOT_FOUND: u8 = 1;
const PHASE_WITHHOLD: u8 = 2;
const PHASE_STATUS: u8 = 3;

/// `time_buffered_request` waits this long for the server to finish the read.
///
/// The value is `MOCK_READ_TIMEOUT` plus one second (3s). One second is that
/// cap minus a second, and it is not this wait.
fn buffered_result_wait() -> std::time::Duration {
    MOCK_READ_TIMEOUT + std::time::Duration::from_secs(1)
}

/// True only when `elapsed` is past `limit`.
///
/// `elapsed == limit` is not past the limit. `>=` would treat that single
/// tick as a breach. `>` does not.
fn deadline_exceeded(elapsed: std::time::Duration, limit: std::time::Duration) -> bool {
    elapsed > limit
}

/// Deadline miss for waits that share this value.
///
/// A miss does not leave this value. `cargo test` keeps running other tests
/// in the same process, so a static flag would fail a later wait at a limit
/// that wait never reached. A new `DeadlineMiss` starts clear. A zero limit
/// does not count as a miss. A child that has already exited is observed by
/// `try_wait` and is not killed here.
struct DeadlineMiss {
    missed: std::cell::Cell<bool>,
}

impl DeadlineMiss {
    fn new() -> Self {
        Self {
            missed: std::cell::Cell::new(false),
        }
    }

    fn already(&self) -> bool {
        self.missed.get()
    }

    fn note(&self, limit: std::time::Duration) {
        if !limit.is_zero() {
            self.missed.set(true);
        }
    }

    fn past(&self, started: std::time::Instant, limit: std::time::Duration) -> bool {
        self.already() || deadline_exceeded(started.elapsed(), limit)
    }
}

fn fail_deadline(
    child: &mut ReapedChild,
    miss: &DeadlineMiss,
    what: &str,
    limit: std::time::Duration,
) -> ! {
    miss.note(limit);
    child.kill_and_reap();
    panic!("{what} still running after {limit:?}");
}

/// Reads in one `finish_response` drain. The next read is not attempted, so a
/// peer that keeps sending cannot hold the thread until the join bound.
/// `finish_response` reads a `TcpStream`.
const DRAIN_READ_CAP: u32 = 8192;

/// Poll interval in [`wait_for_exit_sharing`]. A missing sleep calls `try_wait`
/// more than ten times in 100 ms.
const WAIT_POLL: std::time::Duration = std::time::Duration::from_millis(20);

/// Backstop on header `read` calls in [`read_http_request_from`].
///
/// A header with no terminator returns once the buffer reaches 8192 bytes.
/// That length check runs before this panic. 8193 is above 8192 one-byte
/// reads, so the byte return is what stops a short read. A header under 8192
/// bytes, including one delivered a byte at a time, does not panic here.
const HEADER_READ_CAP: u32 = 8193;

/// Iterations of [`wait_until_peek`] before it panics. A `PEEK_WAIT` poll stays
/// under this for a short wait. A tight spin does not.
const PEEK_SPIN_CAP: u32 = 128;

/// Iterations of [`collect_queued`] before it panics.
const QUEUED_TURN_CAP: u32 = 64;

/// `serve_slow_chunks` final-chunk and join statements.
const PIN_SLOW_EARLY_JOIN: u64 = 1 << 0;
const PIN_SLOW_DONE_CHUNK: u64 = 1 << 1;
const PIN_SLOW_TERMINATOR: u64 = 1 << 2;
const PIN_SLOW_FINAL_JOIN: u64 = 1 << 3;
/// `serve_no_headers_watched` response, hold, and join.
const PIN_NO_HEADERS_404: u64 = 1 << 4;
const PIN_NO_HEADERS_HOLD: u64 = 1 << 5;
const PIN_NO_HEADERS_JOIN: u64 = 1 << 6;
/// `serve_declared_body` held sockets and their drain join.
const PIN_DECLARED_LOOP: u64 = 1 << 7;
const PIN_DECLARED_JOIN: u64 = 1 << 8;
/// `serve_readable_error` drain join.
const PIN_READABLE_JOIN: u64 = 1 << 9;
/// `write_response` drain join.
const PIN_WRITE_JOIN: u64 = 1 << 10;
/// `serve_withheld_body_watched` responses and join.
const PIN_WITHHELD_404: u64 = 1 << 11;
const PIN_WITHHELD_STATUS: u64 = 1 << 12;
const PIN_WITHHELD_JOIN: u64 = 1 << 13;
/// `serve_late_headers` hold, late write, and join.
const PIN_LATE_HOLD: u64 = 1 << 14;
const PIN_LATE_WRITE: u64 = 1 << 15;
const PIN_LATE_JOIN: u64 = 1 << 16;

/// Program and args for both platforms. The test asserts every row. `cfg` only
/// picks the index, so a Linux run still sees the Windows row.
const HANG_SPECS: &[(&str, &[&str])] = &[("sleep", &["5"]), ("ping", &["-n", "6", "127.0.0.1"])];
const STOP_SPECS: &[(&str, &[&str])] = &[("kill", &["-9"]), ("taskkill", &["/F", "/PID"])];
const STDERR_FLOOD_SPECS: &[(&str, &[&str])] = &[
    (
        "sh",
        &["-c", "dd if=/dev/zero bs=1024 count=128 status=none >&2"],
    ),
    (
        "powershell.exe",
        &[
            "-NoProfile",
            "-Command",
            "$b = New-Object byte[] 131072; [Console]::OpenStandardError().Write($b, 0, $b.Length)",
        ],
    ),
];

std::thread_local! {
    static JOIN_HITS: std::cell::Cell<u32> = const { std::cell::Cell::new(0) };
}

fn reset_join_hits() {
    JOIN_HITS.with(|hits| hits.set(0));
}

fn join_hits() -> u32 {
    JOIN_HITS.with(|hits| hits.get())
}

fn peek_again(kind: std::io::ErrorKind) -> bool {
    matches!(
        kind,
        std::io::ErrorKind::Interrupted
            | std::io::ErrorKind::TimedOut
            | std::io::ErrorKind::WouldBlock
    )
}

/// A child that `try_wait` has already reaped is not signalled again.
fn should_signal_child(exited: bool) -> bool {
    !exited
}

/// The first accepted request is a 404 only when the test asked for the fallback.
fn not_found_on_first(first: bool, first_not_found: bool) -> bool {
    first && first_not_found
}

fn notify(phase: &Option<std::sync::mpsc::Sender<u8>>, value: u8) {
    if let Some(tx) = phase {
        let _ = tx.send(value);
    }
}

/// How many `Interrupted` reads `read_once` retries before returning.
///
/// A timed-out or reset read is not retried. The cap stops a guard that
/// treats every error as `Interrupted` from spinning for the rest of the suite.
const READ_ONCE_INTERRUPT_CAP: u32 = 8;

fn read_once<R: std::io::Read + ?Sized>(reader: &mut R, buf: &mut [u8]) -> std::io::Result<usize> {
    for _ in 0..READ_ONCE_INTERRUPT_CAP {
        match reader.read(buf) {
            Err(err) if err.kind() == std::io::ErrorKind::Interrupted => continue,
            other => return other,
        }
    }
    Err(std::io::Error::new(
        std::io::ErrorKind::Interrupted,
        "interrupted read did not complete",
    ))
}

fn header_block_end(buf: &[u8]) -> Option<usize> {
    buf.windows(4)
        .position(|window| window == b"\r\n\r\n")
        .map(|index| index + 4)
}

fn field_value<'a>(line: &'a [u8], name: &[u8]) -> Option<&'a [u8]> {
    let colon = line.iter().position(|byte| *byte == b':')?;
    if !line[..colon].eq_ignore_ascii_case(name) {
        return None;
    }
    Some(line.get(colon + 1..)?.trim_ascii())
}

fn content_length(headers: &[u8]) -> Option<usize> {
    let mut start = 0;
    let mut steps = 0usize;
    while start < headers.len() {
        // A normal pass advances `start` every iteration. Cap the steps at the
        // byte length so a loop that stops advancing returns instead of spinning.
        steps += 1;
        if steps > headers.len() {
            return None;
        }
        let rest = &headers[start..];
        let line_len = rest
            .windows(2)
            .position(|window| window == b"\r\n")
            .unwrap_or(rest.len());
        let line = &rest[..line_len];
        start += line_len;
        if headers
            .get(start..)
            .is_some_and(|rest| rest.starts_with(b"\r\n"))
        {
            start += 2;
        } else {
            start = headers.len();
        }
        let Some(value) = field_value(line, b"content-length") else {
            continue;
        };
        let text = std::str::from_utf8(value).ok()?.trim();
        return text.parse().ok();
    }
    None
}

/// Pull `remaining` bytes. The count stops at the first empty or failed read,
/// so a stalled body does not look like a finished `Content-Length`.
fn discard<R: std::io::Read>(reader: &mut R, mut remaining: usize) -> usize {
    let mut tmp = [0u8; READ_CHUNK];
    let mut got = 0usize;
    while remaining > 0 {
        let want = remaining.min(tmp.len());
        match read_once(reader, &mut tmp[..want]) {
            Ok(0) | Err(_) => return got,
            Ok(n) => {
                remaining -= n;
                got += n;
            }
        }
    }
    got
}

/// Read the request headers and, when `Content-Length` is present, that many body bytes.
///
/// Closing while unread request bytes are still in the receive buffer makes
/// Windows abort the connection (`WSAECONNRESET`) instead of delivering the
/// response. Mocks call this before writing a status line. POST bodies from
/// this harness are sent with reqwest `.json()`, which sets `Content-Length`.
/// Health-check modes send GET and no body. A request with no `Content-Length`
/// returns 0; this function does not keep reading to find a body.
///
/// The count is the header length plus the declared body when both were fully
/// read and a following read sees no queued byte. A short header, a stalled
/// body, or a byte still sitting in the socket is 0.
fn read_http_request(sock: &mut std::net::TcpStream) -> usize {
    drain_request(sock, None)
}

/// Header length plus `Content-Length` when that whole request was read.
///
/// A missing length, a header that hits the 8192-byte return, or a body that
/// stops early is 0. This does not look at bytes still queued on a socket.
fn read_http_request_from<R: std::io::Read>(reader: &mut R) -> usize {
    let mut buf = Vec::new();
    let mut tmp = [0u8; READ_CHUNK];
    let mut reads = 0u32;
    let header_end = loop {
        if let Some(end) = header_block_end(&buf) {
            break end;
        }
        if buf.len() >= 8192 {
            return 0;
        }
        reads += 1;
        if reads > HEADER_READ_CAP {
            panic!("header read exceeded {HEADER_READ_CAP} reads");
        }
        match read_once(reader, &mut tmp) {
            Ok(0) | Err(_) => return 0,
            Ok(n) => buf.extend_from_slice(&tmp[..n]),
        }
    };
    let Some(len) = content_length(&buf[..header_end]) else {
        return 0;
    };
    let already = buf.len().saturating_sub(header_end);
    let have = already.min(len);
    if have < len && discard(reader, len - have) != len - have {
        return 0;
    }
    header_end.saturating_add(len)
}

/// True when a non-blocking `peek` sees one or more bytes.
///
/// `Ok(0)`, `WouldBlock`, and `TimedOut` are an empty queue. The byte stays
/// in the socket. Blocking mode is restored before this returns.
fn queued_request_byte(sock: &mut std::net::TcpStream) -> bool {
    let _ = sock.set_read_timeout(Some(PEEK_WAIT));
    sock.set_nonblocking(true).expect("nonblocking");
    let mut one = [0u8; 1];
    let queued = matches!(sock.peek(&mut one), Ok(n) if n > 0);
    let _ = sock.set_nonblocking(false);
    queued
}

/// Drain one request. `flag` becomes 1 only after the read loop has the full
/// header and `Content-Length` body and [`queued_request_byte`] is false.
///
/// [`note_drained`] passes the flag in. A store that runs without this read
/// is not this path: deleting the read leaves the flag at 0.
fn drain_request(
    sock: &mut std::net::TcpStream,
    flag: Option<&std::sync::atomic::AtomicUsize>,
) -> usize {
    let _ = sock.set_read_timeout(Some(MOCK_READ_TIMEOUT));
    let drained = read_http_request_from(sock);
    let still_queued = drained > 0 && queued_request_byte(sock);
    // `queued_request_byte` shortens the socket timeout to `PEEK_WAIT`.
    // `read_http_request_sets_the_socket_read_timeout` requires this cap.
    let _ = sock.set_read_timeout(Some(MOCK_READ_TIMEOUT));
    if drained == 0 || still_queued {
        return 0;
    }
    if let Some(flag) = flag {
        flag.store(1, std::sync::atomic::Ordering::SeqCst);
    }
    drained
}

/// `TcpStream::set_linger` is unstable on 1.89, so this does not set
/// `SO_LINGER`. A zero linger would abort with RST anyway. Windows sends RST
/// (`WSAECONNRESET`, os error 10054) when `closesocket` runs with unread data,
/// and that RST discards the response that was just written. Callers drain the
/// request before writing, and [`drain_reads`] empties whatever is left before
/// drop. `TCP_NODELAY` keeps that response from sitting in Nagle's buffer until
/// the close.
fn arm_graceful_close(sock: &std::net::TcpStream) {
    let _ = sock.set_nodelay(true);
}

/// Read at most `cap` times. A quiet or closed peer stops the loop; a peer
/// that keeps sending is stopped by `cap` and not by [`MOCK_READ_TIMEOUT`].
///
/// `drain_reads_stops_at_exactly_the_read_cap` requires a counting reader to
/// be read `DRAIN_READ_CAP` times. A one-read ceiling fails that assert.
fn drain_reads<R: std::io::Read + ?Sized>(reader: &mut R, cap: u32) -> u32 {
    let mut tmp = [0u8; READ_CHUNK];
    let mut reads = 0u32;
    while reads < cap {
        reads += 1;
        match read_once(reader, &mut tmp) {
            Ok(0) | Err(_) => break,
            Ok(_) => {}
        }
    }
    reads
}

struct DrainSite {
    cap: std::sync::atomic::AtomicU32,
    reads: std::sync::atomic::AtomicU32,
}

impl DrainSite {
    fn new() -> Self {
        Self {
            cap: std::sync::atomic::AtomicU32::new(0),
            reads: std::sync::atomic::AtomicU32::new(0),
        }
    }
}

struct DrainReport {
    sweep: DrainSite,
    blocking: DrainSite,
    tail: DrainSite,
    read_timeout_ms: std::sync::atomic::AtomicU64,
}

impl DrainReport {
    fn new() -> Self {
        Self {
            sweep: DrainSite::new(),
            blocking: DrainSite::new(),
            tail: DrainSite::new(),
            read_timeout_ms: std::sync::atomic::AtomicU64::new(0),
        }
    }
}

struct ResponseTail {
    handle: std::thread::JoinHandle<()>,
    report: std::sync::Arc<DrainReport>,
}

/// One `finish_response` drain. The cap is [`DRAIN_READ_CAP`] and is stored on
/// `site` with the read count. Each of the three call sites passes its own site.
fn drain_capped<R: std::io::Read + ?Sized>(reader: &mut R, site: &DrainSite) -> u32 {
    let cap = DRAIN_READ_CAP;
    let reads = drain_reads(reader, cap);
    site.cap.store(cap, std::sync::atomic::Ordering::SeqCst);
    site.reads.store(reads, std::sync::atomic::Ordering::SeqCst);
    reads
}

/// Half-close a finished response, then read until the client closes, one read
/// stays silent, or [`DRAIN_READ_CAP`] reads have happened.
///
/// `shutdown(Write)` sends FIN after the bytes already written. The returned
/// thread takes bytes the client still sends, so the socket is not dropped
/// while those bytes are unread. The read runs off the accept loop: a 404 has
/// to be able to accept `/api/generate` while the first client is still closing.
/// Each blocking read uses `MOCK_READ_TIMEOUT`. The caller joins the thread.
///
/// The nonblocking sweep reads what is already buffered, then the write side
/// shuts. Its read timeout is `PEEK_WAIT`, so a blocking sweep cannot sit past
/// that wait. The report records the cap actually passed to `drain_reads` at
/// the sweep, the blocking drain, and the nonblocking tail.
fn finish_response(mut sock: std::net::TcpStream) -> ResponseTail {
    let report = std::sync::Arc::new(DrainReport::new());
    arm_graceful_close(&sock);
    let _ = sock.set_read_timeout(Some(PEEK_WAIT));
    let _ = sock.set_nonblocking(true);
    let _ = drain_capped(&mut sock, &report.sweep);
    let _ = sock.set_nonblocking(false);
    let _ = sock.shutdown(std::net::Shutdown::Write);
    let drain_report = std::sync::Arc::clone(&report);
    let handle = std::thread::spawn(move || {
        let timeout = MOCK_READ_TIMEOUT;
        let _ = sock.set_read_timeout(Some(timeout));
        let _ = sock.set_write_timeout(Some(timeout));
        drain_report.read_timeout_ms.store(
            u64::try_from(timeout.as_millis()).unwrap_or(u64::MAX),
            std::sync::atomic::Ordering::SeqCst,
        );
        let _ = drain_capped(&mut sock, &drain_report.blocking);
        let _ = sock.set_nonblocking(true);
        let _ = drain_capped(&mut sock, &drain_report.tail);
    });
    ResponseTail { handle, report }
}

fn join_bounded(handle: std::thread::JoinHandle<()>, bound: std::time::Duration) {
    JOIN_HITS.with(|hits| hits.set(hits.get().saturating_add(1)));
    let (done_tx, done_rx) = std::sync::mpsc::channel();
    let watcher = std::thread::spawn(move || {
        let outcome = handle.join();
        let _ = done_tx.send(outcome);
    });
    match done_rx.recv_timeout(bound) {
        Ok(Ok(())) => {}
        Ok(Err(payload)) => {
            if !std::thread::panicking() {
                std::panic::resume_unwind(payload);
            }
        }
        Err(_) => {
            if !std::thread::panicking() {
                panic!("mock server thread did not exit within {bound:?}");
            }
        }
    }
    drop(watcher);
}

fn shutdown_requested(shutdown: &std::sync::mpsc::Receiver<()>) -> bool {
    match shutdown.try_recv() {
        Ok(()) | Err(std::sync::mpsc::TryRecvError::Disconnected) => true,
        Err(std::sync::mpsc::TryRecvError::Empty) => false,
    }
}

/// A loopback mock. Drop signals the thread, unblocks `accept`, and joins it.
///
/// The join has a bound and runs when the test returns or panics, so a mock
/// cannot outlive the test that started it.
#[must_use = "dropping the server shuts the mock down"]
struct MockServer {
    addr: std::net::SocketAddr,
    shutdown: Option<std::sync::mpsc::Sender<()>>,
    handle: Option<std::thread::JoinHandle<()>>,
    join_bound: std::time::Duration,
    request_reads: std::sync::Arc<std::sync::atomic::AtomicUsize>,
    pins: std::sync::Arc<std::sync::atomic::AtomicU64>,
    parked: Option<std::sync::mpsc::Receiver<()>>,
}

impl MockServer {
    fn addr(&self) -> std::net::SocketAddr {
        self.addr
    }
}

impl Drop for MockServer {
    fn drop(&mut self) {
        if let Some(tx) = self.shutdown.take() {
            let _ = tx.send(());
        }
        // `accept` blocks. Connecting to this listener unblocks it after the
        // shutdown signal, including when the test fails before the client connects.
        // `connect_timeout` stops this thread from sitting in SYN retries when
        // the listener never answers. A loopback accept is not that wait.
        let _ = std::net::TcpStream::connect_timeout(&self.addr, MOCK_READ_TIMEOUT);
        if let Some(handle) = self.handle.take() {
            join_bounded(handle, self.join_bound);
        }
    }
}

fn start_server<F>(body: F) -> MockServer
where
    F: FnOnce(std::net::TcpListener, std::sync::mpsc::Receiver<()>) + Send + 'static,
{
    let listener = std::net::TcpListener::bind("127.0.0.1:0").expect("bind");
    let addr = listener.local_addr().expect("addr");
    let (shutdown_tx, shutdown_rx) = std::sync::mpsc::channel();
    let handle = std::thread::spawn(move || body(listener, shutdown_rx));
    MockServer {
        addr,
        shutdown: Some(shutdown_tx),
        handle: Some(handle),
        join_bound: MOCK_JOIN_BOUND,
        request_reads: std::sync::Arc::new(std::sync::atomic::AtomicUsize::new(0)),
        pins: std::sync::Arc::new(std::sync::atomic::AtomicU64::new(0)),
        parked: None,
    }
}

fn bind_server_state(
    server: &mut MockServer,
    reads: std::sync::Arc<std::sync::atomic::AtomicUsize>,
    pins: std::sync::Arc<std::sync::atomic::AtomicU64>,
    parked: Option<std::sync::mpsc::Receiver<()>>,
) {
    server.request_reads = reads;
    server.pins = pins;
    server.parked = parked;
}

/// Record a finished drain on `flag`.
///
/// The store is inside [`drain_request`], after the read that sees no queued
/// byte. Deleting this call leaves the flag at 0, and
/// `mocked_requests_are_drained_before_the_reply` stops in [`wait_counter`].
fn note_drained(flag: &std::sync::atomic::AtomicUsize, sock: &mut std::net::TcpStream) {
    drain_request(sock, Some(flag));
}

fn park_listener(shutdown: &std::sync::mpsc::Receiver<()>, parked: &std::sync::mpsc::Sender<()>) {
    let _ = parked.send(());
    let _ = shutdown.recv();
}

fn pin_on(pins: &std::sync::atomic::AtomicU64, bit: u64) {
    pins.fetch_or(bit, std::sync::atomic::Ordering::SeqCst);
}

fn pin_join(pins: &std::sync::atomic::AtomicU64, bit: u64, tail: ResponseTail) {
    join_bounded(tail.handle, MOCK_JOIN_BOUND);
    pin_on(pins, bit);
}

fn push_drain(
    drains: &mut Vec<ResponseTail>,
    sock: std::net::TcpStream,
    pins: &std::sync::atomic::AtomicU64,
    bit: u64,
) {
    drains.push(finish_response(sock));
    pin_on(pins, bit);
}

fn pin_drains(drains: Vec<ResponseTail>, pins: &std::sync::atomic::AtomicU64, bit: u64) {
    let mut joined = 0u32;
    for drain in drains {
        join_bounded(drain.handle, MOCK_JOIN_BOUND);
        joined += 1;
    }
    if joined > 0 {
        pin_on(pins, bit);
    }
}

fn fresh_flags() -> (
    std::sync::Arc<std::sync::atomic::AtomicUsize>,
    std::sync::Arc<std::sync::atomic::AtomicUsize>,
    std::sync::Arc<std::sync::atomic::AtomicU64>,
    std::sync::Arc<std::sync::atomic::AtomicU64>,
    std::sync::mpsc::Sender<()>,
    std::sync::mpsc::Receiver<()>,
) {
    let reads = std::sync::Arc::new(std::sync::atomic::AtomicUsize::new(0));
    let pins = std::sync::Arc::new(std::sync::atomic::AtomicU64::new(0));
    let (park_tx, park_rx) = std::sync::mpsc::channel();
    (
        std::sync::Arc::clone(&reads),
        reads,
        std::sync::Arc::clone(&pins),
        pins,
        park_tx,
        park_rx,
    )
}

fn accept_client(
    listener: &std::net::TcpListener,
    shutdown: &std::sync::mpsc::Receiver<()>,
) -> Option<std::net::TcpStream> {
    accept_if(listener, || shutdown_requested(shutdown))
}

fn accept_if(
    listener: &std::net::TcpListener,
    mut stop: impl FnMut() -> bool,
) -> Option<std::net::TcpStream> {
    if stop() {
        return None;
    }
    let Ok((sock, _)) = listener.accept() else {
        return None;
    };
    // A later read or write must not sit in TCP retransmits after the peer is gone.
    // Nagle plus an abortive close is how a 500 written into the send buffer
    // disappears on Windows when the POST body is still unread.
    arm_graceful_close(&sock);
    let _ = sock.set_read_timeout(Some(MOCK_READ_TIMEOUT));
    let _ = sock.set_write_timeout(Some(MOCK_READ_TIMEOUT));
    if stop() {
        return None;
    }
    Some(sock)
}

fn accept_until_shutdown(
    listener: &std::net::TcpListener,
    shutdown: &std::sync::mpsc::Receiver<()>,
    mut on_client: impl FnMut(std::net::TcpStream),
) {
    while let Some(sock) = accept_client(listener, shutdown) {
        on_client(sock);
    }
}

fn join_drains(drains: Vec<ResponseTail>) {
    for drain in drains {
        join_bounded(drain.handle, MOCK_JOIN_BOUND);
    }
}

/// Kill a live child, then wait. A child `try_wait` already reaped is not
/// signalled and is not waited on: `wait` would block if the flag were wrong
/// and the process were still running.
fn reap_child(child: &mut std::process::Child, exited: bool) {
    if should_signal_child(exited) {
        // `wait` runs only after `kill`. One statement keeps a deleted call
        // from blocking on a child that is still running.
        let _ = child.kill().and_then(|()| child.wait());
    } else {
        let _ = child.try_wait();
    }
}

/// Probe child. Drop kills and reaps it, including when the test panics.
/// A child that already exited is not signalled again.
struct ReapedChild {
    child: Option<std::process::Child>,
    exited: bool,
    waits: u32,
}

impl Drop for ReapedChild {
    fn drop(&mut self) {
        if let Some(mut child) = self.child.take() {
            reap_child(&mut child, self.exited);
        }
    }
}

impl ReapedChild {
    fn spawn(cmd: &mut std::process::Command) -> Self {
        let child = cmd
            .spawn()
            .unwrap_or_else(|err| panic!("spawn {}: {err}", cmd.get_program().to_string_lossy()));
        Self {
            child: Some(child),
            exited: false,
            waits: 0,
        }
    }

    fn try_wait(&mut self) -> std::io::Result<Option<std::process::ExitStatus>> {
        self.waits = self.waits.saturating_add(1);
        let status = self.child.as_mut().expect("probe child").try_wait()?;
        if status.is_some() {
            self.exited = true;
        }
        Ok(status)
    }

    fn wait_with_output(mut self) -> std::io::Result<std::process::Output> {
        self.exited = true;
        self.child.take().expect("probe child").wait_with_output()
    }

    fn kill_and_reap(&mut self) {
        if let Some(mut child) = self.child.take() {
            reap_child(&mut child, self.exited);
        }
    }

    fn stdout(&mut self) -> std::process::ChildStdout {
        self.child
            .as_mut()
            .expect("probe child")
            .stdout
            .take()
            .expect("stdout")
    }

    fn stderr(&mut self) -> std::process::ChildStderr {
        self.child
            .as_mut()
            .expect("probe child")
            .stderr
            .take()
            .expect("stderr")
    }
}

fn pipe_reader<R: std::io::Read + Send + 'static>(mut pipe: R) -> std::thread::JoinHandle<Vec<u8>> {
    std::thread::spawn(move || {
        let mut buf = Vec::new();
        std::io::Read::read_to_end(&mut pipe, &mut buf).expect("read pipe");
        buf
    })
}

/// Take both pipes before waiting. A full pipe blocks the child, and `try_wait`
/// then never observes an exit.
fn piped_child(
    cmd: &mut std::process::Command,
) -> (
    ReapedChild,
    std::thread::JoinHandle<Vec<u8>>,
    std::thread::JoinHandle<Vec<u8>>,
) {
    let mut child = ReapedChild::spawn(cmd);
    let stdout = pipe_reader(child.stdout());
    let stderr = pipe_reader(child.stderr());
    (child, stdout, stderr)
}

fn joined_output(
    status: std::process::ExitStatus,
    stdout_task: std::thread::JoinHandle<Vec<u8>>,
    stderr_task: std::thread::JoinHandle<Vec<u8>>,
) -> std::process::Output {
    std::process::Output {
        status,
        stdout: stdout_task.join().expect("stdout thread"),
        stderr: stderr_task.join().expect("stderr thread"),
    }
}

fn shutdown_is_set(shutdown: &std::sync::mpsc::Receiver<()>) -> bool {
    match shutdown.try_recv() {
        Ok(()) | Err(std::sync::mpsc::TryRecvError::Disconnected) => true,
        Err(std::sync::mpsc::TryRecvError::Empty) => false,
    }
}

/// Wait `wait`, then return true. A shutdown that is already queued, or a
/// dropped sender, returns false without waiting.
///
/// macOS runners coalesce a condvar `recv_timeout`. A 50 ms gap then wakes
/// about 80 ms late, and sixty of those gaps pass the 8s kill in
/// `slow_chunks_longer_than_the_timeout_are_kept` (`complete still running
/// after 8s`). The macOS wait is a one-shot `EVFILT_TIMER` with
/// `NOTE_CRITICAL`, which the kernel does not coalesce. Other platforms keep
/// `recv_timeout`: that wake is already on time, and it still returns as soon
/// as shutdown is signaled.
fn gap_elapsed(shutdown: &std::sync::mpsc::Receiver<()>, wait: std::time::Duration) -> bool {
    if shutdown_is_set(shutdown) {
        return false;
    }
    if wait.is_zero() {
        return true;
    }
    let deadline = std::time::Instant::now() + wait;
    #[cfg(target_os = "macos")]
    {
        if !wait_critical(deadline) {
            return spin_until(shutdown, deadline);
        }
        return !shutdown_is_set(shutdown);
    }
    #[cfg(not(target_os = "macos"))]
    {
        let left = deadline.saturating_duration_since(std::time::Instant::now());
        match shutdown.recv_timeout(left) {
            Err(std::sync::mpsc::RecvTimeoutError::Timeout) => true,
            Ok(()) | Err(std::sync::mpsc::RecvTimeoutError::Disconnected) => false,
        }
    }
}

/// Burn the rest of `deadline` when the critical timer cannot be armed.
/// Shutdown still wins.
#[cfg(target_os = "macos")]
fn spin_until(shutdown: &std::sync::mpsc::Receiver<()>, deadline: std::time::Instant) -> bool {
    loop {
        if shutdown_is_set(shutdown) {
            return false;
        }
        if std::time::Instant::now() >= deadline {
            return true;
        }
        std::hint::spin_loop();
    }
}

/// Block until `deadline` on a critical kqueue timer.
///
/// `true` means the deadline has passed. `false` means the timer could not be
/// armed; the caller spins the remainder instead of using a coalesced wait.
/// The `kevent` timeout is twice the remaining gap. It is only a backstop so
/// an event that never arms cannot block the thread. A healthy wait ends when
/// the critical timer fires, which is earlier than that backstop.
///
/// `nevents` is 1, so a rejected changelist entry is copied into `ready` with
/// `EV_ERROR` set and `kevent` returns 1. That is not a completed wait.
/// `EINTR` leaves `kevent` with `-1` and is retried. Any other failure returns
/// `false`.
#[cfg(target_os = "macos")]
fn wait_critical(deadline: std::time::Instant) -> bool {
    struct OwnedKq(libc::c_int);
    impl Drop for OwnedKq {
        fn drop(&mut self) {
            // SAFETY: this guard owns the descriptor `kqueue` returned, and
            // `close` is the matching release for that descriptor.
            unsafe {
                libc::close(self.0);
            }
        }
    }

    // SAFETY: `kqueue` takes no arguments and returns a new descriptor or -1.
    let raw = unsafe { libc::kqueue() };
    if raw < 0 {
        return false;
    }
    let kq = OwnedKq(raw);
    loop {
        let left = deadline.saturating_duration_since(std::time::Instant::now());
        if left.is_zero() {
            return true;
        }
        let Ok(nanos) = libc::intptr_t::try_from(left.as_nanos()) else {
            return false;
        };
        let change = libc::kevent {
            ident: 1,
            filter: libc::EVFILT_TIMER,
            flags: libc::EV_ADD | libc::EV_ONESHOT,
            fflags: libc::NOTE_NSECONDS | libc::NOTE_CRITICAL,
            data: nanos,
            udata: std::ptr::null_mut(),
        };
        let mut ready = libc::kevent {
            ident: 0,
            filter: 0,
            flags: 0,
            fflags: 0,
            data: 0,
            udata: std::ptr::null_mut(),
        };
        let backup = left.saturating_add(left);
        let timeout = libc::timespec {
            tv_sec: libc::time_t::try_from(backup.as_secs()).unwrap_or(libc::time_t::MAX),
            tv_nsec: libc::c_long::from(backup.subsec_nanos()),
        };
        // SAFETY: `kq` is an open kqueue owned by this function. `change`,
        // `ready`, and `timeout` are locals that outlive the call. `nchanges`
        // and `nevents` are 1, matching those single-element buffers. A
        // changelist error is reported in `ready` with `EV_ERROR`, not as -1.
        let rc = unsafe { libc::kevent(kq.0, &change, 1, &mut ready, 1, &timeout) };
        if rc < 0 {
            let err = std::io::Error::last_os_error();
            if err.raw_os_error() == Some(libc::EINTR) {
                continue;
            }
            return false;
        }
        if rc > 0 && (ready.flags & libc::EV_ERROR) != 0 {
            return false;
        }
        if std::time::Instant::now() >= deadline {
            return true;
        }
    }
}

/// Kill `child` once `limit` has passed. The poll is [`WAIT_POLL`].
/// `wait_for_exit_polls_at_most_ten_times_in_100ms` counts `try_wait`.
fn wait_for_exit(
    child: &mut ReapedChild,
    limit: std::time::Duration,
    what: &str,
) -> std::process::ExitStatus {
    let miss = DeadlineMiss::new();
    wait_for_exit_sharing(child, &miss, limit, what)
}

fn wait_for_exit_sharing(
    child: &mut ReapedChild,
    miss: &DeadlineMiss,
    limit: std::time::Duration,
    what: &str,
) -> std::process::ExitStatus {
    let started = std::time::Instant::now();
    loop {
        if let Some(status) = child.try_wait().expect("wait") {
            return status;
        }
        if miss.past(started, limit) {
            fail_deadline(child, miss, what, limit);
        }
        std::thread::sleep(WAIT_POLL);
    }
}

/// Polls of `wait_or_stop` before it returns without a value.
///
/// Each empty poll waits 20 ms, so this is 15 s. The half-close test signals
/// inside that window. A shutdown arm that does not return hits the cap and
/// leaves the shutdown message queued.
const WAIT_OR_STOP_POLLS: u32 = 750;

/// `None` means shutdown won, a sender dropped, or the poll cap was reached.
fn wait_or_stop<T>(
    value: &std::sync::mpsc::Receiver<T>,
    shutdown: &std::sync::mpsc::Receiver<()>,
) -> Option<T> {
    for _ in 0..WAIT_OR_STOP_POLLS {
        match value.try_recv() {
            Ok(item) => return Some(item),
            Err(std::sync::mpsc::TryRecvError::Disconnected) => return None,
            Err(std::sync::mpsc::TryRecvError::Empty) => {
                match shutdown.recv_timeout(std::time::Duration::from_millis(20)) {
                    Ok(()) | Err(std::sync::mpsc::RecvTimeoutError::Disconnected) => return None,
                    Err(std::sync::mpsc::RecvTimeoutError::Timeout) => {}
                }
            }
        }
    }
    None
}

fn wait_until_peek(
    mut peek: impl FnMut(&mut [u8]) -> std::io::Result<usize>,
    shutdown: &std::sync::mpsc::Receiver<()>,
    mut ready: impl FnMut(&[u8]) -> bool,
) -> bool {
    let mut buf = [0u8; 8192];
    let mut spins = 0u32;
    loop {
        spins += 1;
        if spins > PEEK_SPIN_CAP {
            panic!("peek exceeded {PEEK_SPIN_CAP} spins");
        }
        if shutdown_requested(shutdown) {
            return false;
        }
        match peek(&mut buf) {
            Ok(0) => return false,
            Ok(n) if ready(&buf[..n]) => return true,
            Ok(_) => match shutdown.recv_timeout(std::time::Duration::from_millis(10)) {
                Ok(()) | Err(std::sync::mpsc::RecvTimeoutError::Disconnected) => return false,
                Err(std::sync::mpsc::RecvTimeoutError::Timeout) => {}
            },
            Err(err) if peek_again(err.kind()) => {}
            Err(_) => return false,
        }
    }
}

fn wait_until_socket_peek(
    sock: &mut std::net::TcpStream,
    shutdown: &std::sync::mpsc::Receiver<()>,
    ready: impl FnMut(&[u8]) -> bool,
) -> bool {
    let _ = sock.set_read_timeout(Some(PEEK_WAIT));
    wait_until_peek(|buf| sock.peek(buf), shutdown, ready)
}

/// True only when a non-blocking read returns one or more bytes.
///
/// `Ok(0)` and any error, including `WouldBlock` and `TimedOut`, are not a
/// queued byte. A peer that has shut its write side with nothing buffered
/// reads as `Ok(0)`.
fn unread_byte(sock: &mut std::net::TcpStream) -> bool {
    let _ = sock.set_read_timeout(Some(PEEK_WAIT));
    sock.set_nonblocking(true).expect("nonblocking");
    let mut one = [0u8; 1];
    let pending = matches!(read_once(sock, &mut one), Ok(n) if n > 0);
    let _ = sock.set_nonblocking(false);
    pending
}

struct InterruptOnce {
    delivered: bool,
    rest: &'static [u8],
}

impl std::io::Read for InterruptOnce {
    fn read(&mut self, buf: &mut [u8]) -> std::io::Result<usize> {
        if !self.delivered {
            self.delivered = true;
            return Err(std::io::Error::new(
                std::io::ErrorKind::Interrupted,
                "interrupted",
            ));
        }
        if self.rest.is_empty() {
            return Ok(0);
        }
        let n = self.rest.len().min(buf.len());
        buf[..n].copy_from_slice(&self.rest[..n]);
        self.rest = &self.rest[n..];
        Ok(n)
    }
}

struct TimeoutAfterFirst {
    first: Option<Vec<u8>>,
    timeouts: u32,
    delivered: usize,
}

impl std::io::Read for TimeoutAfterFirst {
    fn read(&mut self, buf: &mut [u8]) -> std::io::Result<usize> {
        if let Some(data) = self.first.take() {
            let n = data.len().min(buf.len());
            buf[..n].copy_from_slice(&data[..n]);
            if n < data.len() {
                self.first = Some(data[n..].to_vec());
            }
            self.delivered += n;
            return Ok(n);
        }
        self.timeouts += 1;
        Err(std::io::Error::new(
            std::io::ErrorKind::TimedOut,
            "declared body stalled",
        ))
    }
}

#[test]
fn content_length_reads_the_decimal_field() {
    // A parser loop that never advances must fail this test, not hang the suite.
    let finished = |headers: &'static [u8]| {
        let (tx, rx) = std::sync::mpsc::channel();
        let worker = std::thread::spawn(move || {
            let _ = tx.send(content_length(headers));
        });
        match rx.recv_timeout(std::time::Duration::from_secs(1)) {
            Ok(value) => {
                worker.join().expect("content_length thread");
                value
            }
            Err(_) => panic!("content_length did not return within 1s"),
        }
    };
    let headers = b"POST /api/chat HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 15\r\n\r\n";
    assert_eq!(finished(headers), Some(15));
    let lower = b"POST /api/chat HTTP/1.1\r\ncontent-length: 0\r\n\r\n";
    assert_eq!(finished(lower), Some(0));
    let absent = b"POST /api/chat HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n";
    assert_eq!(finished(absent), None);
}

#[test]
fn read_once_retries_a_single_interrupted_read() {
    use std::io::Read;
    let mut reader = InterruptOnce {
        delivered: false,
        rest: b"abc",
    };
    let mut buf = [0u8; 8];
    let err = reader
        .read(&mut buf)
        .expect_err("first read is interrupted");
    assert_eq!(err.kind(), std::io::ErrorKind::Interrupted);
    let n = reader.read(&mut buf).expect("bytes after the interrupt");
    assert_eq!(&buf[..n], b"abc");
    assert_eq!(reader.read(&mut buf).expect("cursor advanced"), 0);
    let mut again = InterruptOnce {
        delivered: false,
        rest: b"abc",
    };
    let n = read_once(&mut again, &mut buf).expect("read after interrupt");
    assert_eq!(&buf[..n], b"abc");
    assert!(again.delivered);
}

struct KindReader {
    calls: u32,
    kind: std::io::ErrorKind,
}

impl std::io::Read for KindReader {
    fn read(&mut self, _buf: &mut [u8]) -> std::io::Result<usize> {
        self.calls += 1;
        Err(std::io::Error::new(self.kind, "kind"))
    }
}

#[test]
fn read_once_returns_a_timed_out_read_without_retrying() {
    let mut reader = KindReader {
        calls: 0,
        kind: std::io::ErrorKind::TimedOut,
    };
    let mut buf = [0u8; 4];
    let err = read_once(&mut reader, &mut buf).expect_err("timeout");
    assert_eq!(err.kind(), std::io::ErrorKind::TimedOut);
    assert_eq!(reader.calls, 1, "a timed-out read was retried");
}

#[test]
fn read_once_stops_after_the_interrupt_cap() {
    struct CappedInterrupt {
        calls: u32,
    }
    impl std::io::Read for CappedInterrupt {
        fn read(&mut self, _buf: &mut [u8]) -> std::io::Result<usize> {
            self.calls += 1;
            if self.calls > 9 {
                panic!("interrupt reader ran past 8 plus one");
            }
            Err(std::io::Error::new(
                std::io::ErrorKind::Interrupted,
                "interrupted",
            ))
        }
    }
    let mut reader = CappedInterrupt { calls: 0 };
    let mut buf = [0u8; 4];
    let err = read_once(&mut reader, &mut buf).expect_err("cap");
    assert_eq!(err.kind(), std::io::ErrorKind::Interrupted);
    assert_eq!(reader.calls, 8);
}

#[test]
fn read_http_request_drains_the_post_body() {
    let (drained_tx, drained_rx) = std::sync::mpsc::channel();
    let (closed_tx, closed_rx) = std::sync::mpsc::channel();
    let (read_tx, read_rx) = std::sync::mpsc::channel();
    let server = start_server(move |listener, shutdown| {
        let Some(mut sock) = accept_client(&listener, &shutdown) else {
            return;
        };
        let drained = read_http_request(&mut sock);
        if drained_tx.send(drained).is_err() {
            return;
        }
        // The follow-up read waits until the test has checked `drained`
        // and shut the write side. The count itself is checked while that
        // side is still open.
        if closed_rx.recv().is_err() {
            return;
        }
        let _ = sock.set_read_timeout(Some(MOCK_READ_TIMEOUT));
        use std::io::Read;
        let mut buf = [0u8; 8];
        let n = sock.read(&mut buf).expect("read after body");
        let _ = read_tx.send((n, buf));
        let _ = shutdown.recv();
    });
    let mut client = std::net::TcpStream::connect(server.addr()).expect("connect");
    let body = vec![b'x'; 3000];
    let header = format!(
        "POST /api/chat HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: {}\r\n\r\n",
        body.len()
    );
    use std::io::Write;
    client.write_all(header.as_bytes()).expect("headers");
    client.write_all(&body).expect("body");
    client.flush().expect("flush");
    // `accept_client` has already set a 2s read timeout. A drain that
    // ignores `Content-Length` and reads until that timeout returns the
    // bytes it took, which is the full request. The count has to arrive
    // before half of that timeout, while this write side is still open.
    // `recv_timeout` is that bound. A later `elapsed` sample is not a
    // second, tighter one: time after the wait returns would count against
    // a count that already arrived inside the timeout.
    let limit = MOCK_READ_TIMEOUT / 2;
    let started = std::time::Instant::now();
    let drained = drained_rx.recv_timeout(limit).unwrap_or_else(|_| {
        panic!(
            "Content-Length count did not arrive before {limit:?} while the write side was open (waited {:?})",
            started.elapsed()
        )
    });
    assert_eq!(
        drained,
        header.len() + body.len(),
        "request was not drained before the client closed"
    );
    client
        .shutdown(std::net::Shutdown::Write)
        .expect("shutdown");
    closed_tx.send(()).expect("write side is shut");
    let (n, buf) = read_rx
        .recv_timeout(MOCK_READ_TIMEOUT)
        .expect("follow-up read");
    assert_eq!(n, 0, "POST body was still unread: {buf:?}");
    drop(client);
    drop(server);
}

#[test]
fn read_http_request_without_content_length_returns_before_the_read_cap() {
    let elapsed = time_buffered_request(
        b"POST /api/chat HTTP/1.1\r\nHost: 127.0.0.1\r\nTransfer-Encoding: chunked\r\n\r\n",
        |buf| header_block_end(buf).is_some(),
    )
    .0;
    assert!(
        elapsed < MOCK_READ_TIMEOUT / 2,
        "missing Content-Length took {elapsed:?}; per-read cap is {MOCK_READ_TIMEOUT:?}"
    );
}

#[test]
fn read_http_request_returns_when_the_declared_body_stalls() {
    // This reader returns the header bytes and then `TimedOut`. It never
    // touches a socket and does not call `set_read_timeout`. The socket cap
    // is `read_http_request_sets_the_socket_read_timeout`.
    let headers =
        b"POST /api/chat HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 32\r\n\r\n".to_vec();
    let (tx, rx) = std::sync::mpsc::channel();
    let worker = std::thread::spawn(move || {
        let mut reader = TimeoutAfterFirst {
            first: Some(headers),
            timeouts: 0,
            delivered: 0,
        };
        let drained = read_http_request_from(&mut reader);
        let _ = tx.send((reader.timeouts, drained));
    });
    match rx.recv_timeout(std::time::Duration::from_secs(1)) {
        Ok((timeouts, drained)) => {
            worker.join().expect("stalled read");
            assert_eq!(timeouts, 1, "stalled body was not one timed-out read");
            assert_eq!(drained, 0, "a stalled body counted as drained");
        }
        Err(_) => panic!("read_http_request did not return within 1s"),
    }
}

#[test]
fn read_http_request_stops_at_the_header_cap() {
    let (elapsed, still_buffered) =
        time_buffered_request(&vec![b'h'; 8192], |buf| buf.len() >= 8192);
    assert!(
        elapsed < MOCK_READ_TIMEOUT / 2,
        "header cap took {elapsed:?}; per-read cap is {MOCK_READ_TIMEOUT:?}"
    );
    assert!(
        !still_buffered,
        "bytes were still in the socket after the 8192 cap"
    );
}

/// One `read` returns one byte, then `Ok(0)` once `data` is exhausted.
struct OneByteReader {
    data: Vec<u8>,
    pos: usize,
    reads: u32,
}

impl std::io::Read for OneByteReader {
    fn read(&mut self, buf: &mut [u8]) -> std::io::Result<usize> {
        self.reads += 1;
        if self.pos >= self.data.len() || buf.is_empty() {
            return Ok(0);
        }
        buf[0] = self.data[self.pos];
        self.pos += 1;
        Ok(1)
    }
}

#[test]
fn one_byte_header_reads_reach_the_terminator() {
    // 63 bytes is past the old 32-read panic and under the 8192-byte return.
    let header = EMPTY_POST;
    assert_eq!(header.len(), 63);
    let mut reader = OneByteReader {
        data: header.to_vec(),
        pos: 0,
        reads: 0,
    };
    let drained = read_http_request_from(&mut reader);
    assert_eq!(drained, header.len());
    assert_eq!(reader.pos, header.len());
    assert_eq!(reader.reads as usize, header.len());
    assert!(
        reader.reads > 32,
        "this header no longer passes the old 32-read panic"
    );
    assert!(
        reader.reads < HEADER_READ_CAP,
        "the 63-byte header hit the read cap"
    );
}

#[test]
fn one_byte_reads_hit_the_byte_cap_before_the_read_cap() {
    let mut reader = OneByteReader {
        data: vec![b'h'; 9000],
        pos: 0,
        reads: 0,
    };
    assert_eq!(read_http_request_from(&mut reader), 0);
    assert_eq!(reader.pos, 8192);
    assert_eq!(reader.reads, 8192);
    assert!(reader.reads < HEADER_READ_CAP);
}

fn request_with_body(body_len: usize, sent: usize) -> Vec<u8> {
    let mut bytes =
        format!("POST /api/chat HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: {body_len}\r\n\r\n")
            .into_bytes();
    bytes.extend(std::iter::repeat_n(b'x', sent));
    bytes
}

/// Time `read_http_request` once `ready` is true of the bytes already buffered.
/// The connection stays open until the function returns. The bool is true when
/// a further socket read returns `Ok(n)` with `n > 0`.
fn time_buffered_request(
    bytes: &[u8],
    ready: impl Fn(&[u8]) -> bool + Send + 'static,
) -> (std::time::Duration, bool) {
    let (elapsed, still_buffered, _) = time_buffered_request_split(bytes, ready, None);
    (elapsed, still_buffered)
}

/// `split_at` writes that prefix, waits until the server has seen exactly that
/// many bytes, then writes the rest. `None` writes the bytes in one `write_all`.
/// The third value is the byte count the server peeked before the tail write,
/// or 0 when `split_at` is `None`.
fn time_buffered_request_split(
    bytes: &[u8],
    ready: impl Fn(&[u8]) -> bool + Send + 'static,
    split_at: Option<usize>,
) -> (std::time::Duration, bool, usize) {
    let (seen_tx, seen_rx) = std::sync::mpsc::channel();
    let (done_tx, done_rx) = std::sync::mpsc::channel();
    let (park_tx, park_rx) = std::sync::mpsc::channel();
    let split_at_for_server = split_at;
    let server = start_server(move |listener, shutdown| {
        let Some(mut sock) = accept_client(&listener, &shutdown) else {
            return;
        };
        if let Some(split) = split_at_for_server {
            let mut seen = 0usize;
            let ready = wait_until_socket_peek(&mut sock, &shutdown, |buf| {
                seen = buf.len();
                buf.len() >= split
            });
            if !ready || seen_tx.send(seen).is_err() {
                return;
            }
        }
        if !wait_until_socket_peek(&mut sock, &shutdown, ready) {
            return;
        }
        let started = std::time::Instant::now();
        read_http_request(&mut sock);
        let elapsed = started.elapsed();
        let still_buffered = unread_byte(&mut sock);
        let _ = done_tx.send((elapsed, still_buffered));
        park_listener(&shutdown, &park_tx);
    });
    let mut client = std::net::TcpStream::connect(server.addr()).expect("connect");
    use std::io::Write;
    let seen = if let Some(split) = split_at {
        client.set_nodelay(true).expect("nodelay");
        assert!(
            client.nodelay().expect("nodelay flag"),
            "split client left nagle on"
        );
        let n = split.min(bytes.len());
        client.write_all(&bytes[..n]).expect("request head");
        client.flush().expect("flush head");
        let seen = seen_rx
            .recv_timeout(buffered_result_wait())
            .expect("server saw the prefix");
        assert_eq!(
            seen, n,
            "server saw {seen} bytes before the tail, not the split"
        );
        client.write_all(&bytes[n..]).expect("request tail");
        client.flush().expect("flush tail");
        seen
    } else {
        client.write_all(bytes).expect("request");
        client.flush().expect("flush");
        0
    };
    let (elapsed, still_buffered) = done_rx
        .recv_timeout(buffered_result_wait())
        .expect("read_http_request returned");
    park_rx
        .recv_timeout(MOCK_READ_TIMEOUT)
        .expect("listener did not stay up");
    second_connection_stays_unread(server.addr());
    drop(client);
    drop(server);
    (elapsed, still_buffered, seen)
}

fn second_connection_stays_unread(addr: std::net::SocketAddr) {
    let mut sock = std::net::TcpStream::connect(addr).expect("listener was gone");
    sock.set_read_timeout(Some(std::time::Duration::from_millis(200)))
        .expect("second read timeout");
    let mut buf = [0u8; 1];
    match std::io::Read::read(&mut sock, &mut buf) {
        Err(err)
            if err.kind() == std::io::ErrorKind::TimedOut
                || err.kind() == std::io::ErrorKind::WouldBlock => {}
        other => panic!("parked listener did not hold the unread connection: {other:?}"),
    }
}

#[test]
fn read_http_request_drops_the_read_tail_past_content_length() {
    // The header read fills `READ_CHUNK` and drops whatever in that buffer is
    // past `Content-Length`. A short excess disappears with the buffer. An
    // excess that does not fit in the same read stays in the socket. The
    // 4000-byte case waits until the whole request is buffered, the same way
    // the 200-byte case waits until its excess is visible.
    let (elapsed, still_buffered) = time_buffered_request(&request_with_body(3000, 3000), |buf| {
        header_block_end(buf).is_some_and(|end| buf.len() - end >= 3000)
    });
    assert!(
        elapsed < MOCK_READ_TIMEOUT / 2,
        "exact body took {elapsed:?}; per-read cap is {MOCK_READ_TIMEOUT:?}"
    );
    assert!(
        !still_buffered,
        "bytes were still in the socket after an exact Content-Length"
    );

    let small = request_with_body(4, 200);
    let small_end = header_block_end(&small).expect("small header");
    assert!(
        small_end + 200 <= READ_CHUNK,
        "the 200-byte excess must fit in the header read"
    );
    let (elapsed, still_buffered) = time_buffered_request(&small, |buf| {
        header_block_end(buf).is_some_and(|end| buf.len() - end >= 200)
    });
    assert!(
        elapsed < MOCK_READ_TIMEOUT / 2,
        "small excess took {elapsed:?}"
    );
    assert!(
        !still_buffered,
        "a 200-byte excess fits in the {READ_CHUNK}-byte header read and is dropped with that buffer"
    );

    let large = request_with_body(4, 4000);
    let large_end = header_block_end(&large).expect("large header");
    let large_len = large.len();
    assert!(
        large_end + 4000 > READ_CHUNK,
        "the 4000-byte excess must spill past one header read"
    );
    let (elapsed, still_buffered) =
        time_buffered_request(&large, move |buf| buf.len() >= large_len);
    assert!(
        elapsed < MOCK_READ_TIMEOUT / 2,
        "bytes already past Content-Length took {elapsed:?}"
    );
    assert!(
        still_buffered,
        "an excess past the {READ_CHUNK}-byte header read stays in the socket"
    );
}

#[test]
fn read_http_request_keeps_the_excess_when_the_write_is_split() {
    // 1024 bytes, then the rest only after the server has seen that prefix.
    // Waiting for `READ_CHUNK` returns during the gap, before the excess is
    // written. This waits for the whole request, so the excess past one header
    // read is still in the socket.
    let large = request_with_body(4, 4000);
    let large_len = large.len();
    assert!(
        large_len > READ_CHUNK,
        "the split request must be longer than one header read"
    );
    let (elapsed, still_buffered, seen) =
        time_buffered_request_split(&large, move |buf| buf.len() >= large_len, Some(READ_CHUNK));
    assert_eq!(
        seen, READ_CHUNK,
        "the split prefix was not what the server peeked"
    );
    assert!(
        elapsed < MOCK_READ_TIMEOUT / 2,
        "split excess took {elapsed:?}"
    );
    assert!(
        still_buffered,
        "an excess past the {READ_CHUNK}-byte header read stays in the socket after a split write"
    );
}

#[test]
fn unread_byte_is_false_when_the_peer_shuts_write_with_nothing_queued() {
    let (accepted_tx, accepted_rx) = std::sync::mpsc::channel();
    let (done_tx, done_rx) = std::sync::mpsc::channel();
    let server = start_server(move |listener, shutdown| {
        let Some(mut sock) = accept_client(&listener, &shutdown) else {
            return;
        };
        if accepted_tx.send(()).is_err() {
            return;
        }
        let _ = sock.set_read_timeout(Some(std::time::Duration::from_millis(50)));
        let mut buf = [0u8; 1];
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(2);
        let saw_eof = loop {
            if shutdown_requested(&shutdown) || std::time::Instant::now() >= deadline {
                break false;
            }
            match sock.peek(&mut buf) {
                Ok(0) => break true,
                Ok(_) => break false,
                Err(err)
                    if err.kind() == std::io::ErrorKind::Interrupted
                        || err.kind() == std::io::ErrorKind::TimedOut
                        || err.kind() == std::io::ErrorKind::WouldBlock => {}
                Err(_) => break false,
            }
        };
        let pending = unread_byte(&mut sock);
        let _ = done_tx.send((saw_eof, pending));
        let _ = shutdown.recv();
    });
    let client = std::net::TcpStream::connect(server.addr()).expect("connect");
    accepted_rx
        .recv_timeout(std::time::Duration::from_secs(2))
        .expect("accepted");
    client
        .shutdown(std::net::Shutdown::Write)
        .expect("shutdown write");
    let (saw_eof, pending) = done_rx
        .recv_timeout(std::time::Duration::from_secs(2))
        .expect("unread_byte returned");
    assert!(saw_eof, "peer shutdown was not visible");
    assert!(
        !pending,
        "a shut write with nothing queued is not a buffered byte"
    );
    drop(client);
    drop(server);
}

#[test]
fn finish_response_half_close_delivers_with_trailing_bytes() {
    let (drained_tx, drained_rx) = std::sync::mpsc::channel::<()>();
    let (extra_tx, extra_rx) = std::sync::mpsc::channel::<()>();
    let (done_tx, done_rx) = std::sync::mpsc::channel::<()>();
    let server = start_server(move |listener, shutdown| {
        let Some(mut sock) = accept_client(&listener, &shutdown) else {
            return;
        };
        read_http_request(&mut sock);
        if drained_tx.send(()).is_err() {
            return;
        }
        if wait_or_stop(&extra_rx, &shutdown).is_none() {
            return;
        }
        let _ = sock.set_read_timeout(Some(MOCK_READ_TIMEOUT));
        let mut peek = [0u8; 1];
        let n = sock.peek(&mut peek).expect("trailing byte is buffered");
        assert!(n >= 1, "trailing byte was not buffered");
        use std::io::Write;
        let response = b"HTTP/1.1 500 Internal Server Error\r\nContent-Length: 4\r\nConnection: close\r\n\r\nnope";
        sock.write_all(response).expect("write response");
        sock.flush().expect("flush response");
        let drain = finish_response(sock);
        let _ = done_tx.send(());
        let _ = shutdown.recv();
        join_bounded(drain.handle, MOCK_JOIN_BOUND);
    });
    let mut client = std::net::TcpStream::connect(server.addr()).expect("connect");
    client.set_nodelay(true).expect("nodelay");
    let body = b"ping";
    let header = format!(
        "POST /api/chat HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: {}\r\n\r\n",
        body.len()
    );
    use std::io::{Read, Write};
    client.write_all(header.as_bytes()).expect("headers");
    client.write_all(body).expect("body");
    client.flush().expect("flush body");
    drained_rx
        .recv_timeout(buffered_result_wait())
        .expect("server drained the declared body");
    client.write_all(b"trailing").expect("trailing");
    client.flush().expect("flush trailing");
    extra_tx.send(()).expect("extra sent");
    done_rx
        .recv_timeout(MOCK_READ_TIMEOUT)
        .expect("server finished the response");
    client
        .set_read_timeout(Some(MOCK_READ_TIMEOUT / 2))
        .expect("client timeout");
    let started = std::time::Instant::now();
    let mut got = Vec::new();
    let mut tmp = [0u8; 256];
    loop {
        match client.read(&mut tmp) {
            Ok(0) => break,
            Ok(n) => got.extend_from_slice(&tmp[..n]),
            Err(err) => panic!(
                "response read ended with {err} after {} bytes: {}",
                got.len(),
                String::from_utf8_lossy(&got)
            ),
        }
    }
    assert!(
        started.elapsed() < MOCK_READ_TIMEOUT / 2,
        "clean EOF took {:?}",
        started.elapsed()
    );
    let text = String::from_utf8(got).expect("response utf-8");
    assert!(text.contains("500") && text.contains("nope"), "{text}");
    // This write fails when the mock drops the socket with unread bytes still
    // queued (RST). A peer that has already closed can still accept the write,
    // so success does not show that the background read is blocked in recv.
    client
        .write_all(b"MORE")
        .expect("MORE write failed; the mock reset the connection");
    client
        .shutdown(std::net::Shutdown::Write)
        .expect("shutdown after MORE");
    drop(client);
    drop(server);
}

fn write_chunk(sock: &mut std::net::TcpStream, data: &str) {
    use std::io::Write;
    let _ = write!(sock, "{:X}\r\n{data}\r\n", data.len());
    let _ = sock.flush();
}

/// NDJSON chat chunks, with a 50 ms gap after each one. `hang_after` stops
/// writing and leaves the socket open so the client must idle out.
///
/// `TCP_NODELAY` keeps macOS delayed ACK from holding a flushed chunk. The gap
/// is [`gap_elapsed`]: the mock leaves the loop when the test drops it, instead
/// of sleeping out a fixed hang. The client keeps chunks whose gaps stay inside
/// the idle window.
fn serve_slow_chunks(count: usize, hang_after: Option<usize>) -> MockServer {
    let (flag, reads, joined, pins, park_tx, park_rx) = fresh_flags();
    let mut server = start_server(move |listener, shutdown| {
        let Some(mut sock) = accept_client(&listener, &shutdown) else {
            return;
        };
        sock.set_nodelay(true).expect("nodelay");
        note_drained(&flag, &mut sock);
        use std::io::Write;
        let _ = sock.write_all(
            b"HTTP/1.1 200 OK\r\nContent-Type: application/x-ndjson\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n",
        );
        let _ = sock.flush();
        let stop = hang_after.unwrap_or(count);
        for i in 0..count.min(stop) {
            write_chunk(
                &mut sock,
                &format!("{{\"message\":{{\"content\":\"n{i:02}\"}},\"done\":false}}\n"),
            );
            if gap_elapsed(&shutdown, CHUNK_GAP) {
                continue;
            }
            pin_join(&joined, PIN_SLOW_EARLY_JOIN, finish_response(sock));
            return;
        }
        if hang_after.is_none() {
            write_done_chunk(&mut sock, &joined);
            write_chunk_terminator(&mut sock, &joined);
            pin_join(&joined, PIN_SLOW_FINAL_JOIN, finish_response(sock));
        } else {
            // Keep the write side open until the client has finished. A FIN
            // here would end the stream before the idle timeout or the lifetime.
            park_listener(&shutdown, &park_tx);
        }
    });
    bind_server_state(&mut server, reads, pins, Some(park_rx));
    server
}

fn write_done_chunk(sock: &mut std::net::TcpStream, pins: &std::sync::atomic::AtomicU64) {
    write_chunk(sock, "{\"message\":{\"content\":\"\"},\"done\":true}\n");
    pin_on(pins, PIN_SLOW_DONE_CHUNK);
}

fn write_chunk_terminator(sock: &mut std::net::TcpStream, pins: &std::sync::atomic::AtomicU64) {
    let _ = std::io::Write::write_all(sock, b"0\r\n\r\n");
    let _ = std::io::Write::flush(sock);
    pin_on(pins, PIN_SLOW_TERMINATOR);
}

fn run_against(
    mode: &str,
    addr: std::net::SocketAddr,
    kill_after: std::time::Duration,
) -> (std::time::Duration, std::process::Output) {
    let started = std::time::Instant::now();
    let exe = probe_exe(env!("CARGO_BIN_EXE_ollama_chat_probe"));
    let (mut child, stdout_task, stderr_task) = piped_child(
        std::process::Command::new(&exe)
            .args([mode, &format!("http://{addr}")])
            .env("OLLAMA_LOW_LATENCY", "1")
            .env("OLLAMA_TIMEOUT_SECS", "2")
            .env("OLLAMA_EARLY_EXIT", "0")
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped()),
    );
    let status = wait_for_exit(&mut child, kill_after, mode);
    let elapsed = started.elapsed();
    (elapsed, joined_output(status, stdout_task, stderr_task))
}

#[test]
fn slow_chunks_longer_than_the_timeout_are_kept() {
    assert!(
        60 * CHUNK_GAP > std::time::Duration::from_secs(2),
        "sixty chunk gaps fit inside the 2s idle timeout"
    );
    let server = serve_slow_chunks(60, None);
    let (elapsed, out) = run_against("complete", server.addr(), std::time::Duration::from_secs(8));
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert!(
        out.status.success(),
        "slow stream failed after {:?}: {stdout} {stderr}",
        elapsed
    );
    assert!(
        elapsed > std::time::Duration::from_secs(2),
        "stream finished inside the idle timeout ({elapsed:?})"
    );
    assert!(
        elapsed < std::time::Duration::from_secs(8),
        "stream passed the 8s kill ({elapsed:?})"
    );
    for i in 0..60 {
        assert!(
            stdout.contains(&format!("n{i:02}")),
            "dropped token n{i:02} after {:?}: {stdout}",
            elapsed
        );
    }
    drop(server);

    let server = serve_slow_chunks(60, None);
    let (elapsed, out) = run_against(
        "qwen-stream",
        server.addr(),
        std::time::Duration::from_secs(8),
    );
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert!(
        out.status.success(),
        "qwen stream failed after {:?}: {stdout} {stderr}",
        elapsed
    );
    assert!(
        elapsed > std::time::Duration::from_secs(2),
        "qwen stream finished inside the idle timeout ({elapsed:?})"
    );
    assert!(
        elapsed < std::time::Duration::from_secs(8),
        "qwen stream passed the 8s kill ({elapsed:?})"
    );
    for i in 0..60 {
        assert!(
            stdout.contains(&format!("n{i:02}")),
            "qwen dropped token n{i:02} after {:?}: {stdout}",
            elapsed
        );
    }
    drop(server);
}

const NOT_FOUND_RESPONSE: &[u8] =
    b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\nConnection: close\r\n\r\n";

/// Accept the TCP connection, read the request, and never send headers.
/// `first_not_found` answers `/api/chat` with 404 so the chat client falls
/// through to `/api/generate`.
fn serve_no_headers(first_not_found: bool) -> MockServer {
    serve_no_headers_watched(first_not_found, None)
}

fn serve_no_headers_watched(
    first_not_found: bool,
    phase: Option<std::sync::mpsc::Sender<u8>>,
) -> MockServer {
    let (_flag, reads, joined, pins, park_tx, park_rx) = fresh_flags();
    drop(park_tx);
    drop(park_rx);
    let mut server = start_server(move |listener, shutdown| {
        let mut drains = Vec::new();
        let mut first = true;
        loop {
            let Some(mut sock) = accept_client(&listener, &shutdown) else {
                break;
            };
            read_http_request(&mut sock);
            if not_found_on_first(first, first_not_found) {
                first = false;
                use std::io::Write;
                let _ = sock.write_all(NOT_FOUND_RESPONSE);
                let _ = sock.flush();
                notify(&phase, PHASE_NOT_FOUND);
                push_drain(&mut drains, sock, &joined, PIN_NO_HEADERS_404);
                continue;
            }
            // No status line until the client is done. The test drops the
            // server after the probe exits, and that is what releases this wait.
            notify(&phase, PHASE_WITHHOLD);
            let _ = shutdown.recv();
            push_drain(&mut drains, sock, &joined, PIN_NO_HEADERS_HOLD);
            break;
        }
        pin_drains(drains, &joined, PIN_NO_HEADERS_JOIN);
    });
    bind_server_state(&mut server, reads, pins, None);
    server
}

fn probe_headers_near_timeout(
    mode: &str,
    first_not_found: bool,
) -> (std::time::Duration, std::process::Output) {
    let server = serve_no_headers(first_not_found);
    let exe = probe_exe(env!("CARGO_BIN_EXE_ollama_chat_probe"));
    let started = std::time::Instant::now();
    let (mut child, stdout_task, stderr_task) = piped_child(
        std::process::Command::new(&exe)
            .args([mode, &format!("http://{}", server.addr())])
            .env("OLLAMA_LOW_LATENCY", "1")
            .env("OLLAMA_TIMEOUT_SECS", "1")
            .env("OLLAMA_EARLY_EXIT", "0")
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped()),
    );
    let status = wait_for_exit(
        &mut child,
        std::time::Duration::from_secs(2),
        &format!("{mode} still waiting for headers"),
    );
    let elapsed = started.elapsed();
    let output = joined_output(status, stdout_task, stderr_task);
    drop(server);
    (elapsed, output)
}

/// Headers arrive, `Content-Length: 64` is declared, and no body bytes follow.
///
/// Every accepted connection gets that response. A retry is not left unread
/// in the listen backlog, where its header wait would run until the kill.
fn serve_declared_body(status_line: &'static str) -> MockServer {
    let (_flag, reads, joined, pins, park_tx, park_rx) = fresh_flags();
    drop(park_tx);
    drop(park_rx);
    let mut server = start_server(move |listener, shutdown| {
        let mut held = Vec::new();
        accept_until_shutdown(&listener, &shutdown, |mut sock| {
            read_http_request(&mut sock);
            use std::io::Write;
            let _ = sock.write_all(
                format!("{status_line}\r\nContent-Length: 64\r\nConnection: close\r\n\r\n")
                    .as_bytes(),
            );
            let _ = sock.flush();
            held.push(sock);
        });
        for sock in held {
            pin_on(&joined, PIN_DECLARED_LOOP);
            pin_join(&joined, PIN_DECLARED_JOIN, finish_response(sock));
        }
    });
    bind_server_state(&mut server, reads, pins, None);
    server
}

fn probe_missing_body(
    mode: &str,
    status_line: &'static str,
    low_latency: &str,
) -> (std::time::Duration, std::process::Output) {
    let server = serve_declared_body(status_line);
    let exe = probe_exe(env!("CARGO_BIN_EXE_ollama_chat_probe"));
    let started = std::time::Instant::now();
    let (mut child, stdout_task, stderr_task) = piped_child(
        std::process::Command::new(&exe)
            .args([mode, &format!("http://{}", server.addr())])
            .env("OLLAMA_LOW_LATENCY", low_latency)
            .env("OLLAMA_TIMEOUT_SECS", "1")
            .env("OLLAMA_EARLY_EXIT", "0")
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped()),
    );
    let status = wait_for_exit(
        &mut child,
        std::time::Duration::from_secs(2),
        &format!("{mode} still reading a missing body"),
    );
    let elapsed = started.elapsed();
    let output = joined_output(status, stdout_task, stderr_task);
    drop(server);
    (elapsed, output)
}

#[test]
fn declared_body_that_never_arrives_fails_near_the_read_timeout() {
    let check = |mode: &str,
                 status_line: &'static str,
                 low_latency: &str,
                 needles: &[&str],
                 absent: &[&str]| {
        let (_elapsed, output) = probe_missing_body(mode, status_line, low_latency);
        let stdout = String::from_utf8_lossy(&output.stdout);
        let stderr = String::from_utf8_lossy(&output.stderr);
        assert!(
            !output.status.success(),
            "{mode} succeeded: {stdout} {stderr}"
        );
        let msg = format!("{stdout} {stderr}").to_lowercase();
        for needle in needles {
            assert!(
                msg.contains(needle),
                "{mode} missing {needle}: {stdout} {stderr}"
            );
        }
        for needle in absent {
            assert!(
                !msg.contains(needle),
                "{mode} still contains {needle}: {stdout} {stderr}"
            );
        }
    };
    check(
        "complete",
        "HTTP/1.1 500 Internal Server Error",
        "1",
        &["body read failed", "operation timed out"],
        &[],
    );
    check(
        "complete",
        "HTTP/1.1 500 Internal Server Error",
        "0",
        &["body read failed", "operation timed out"],
        &["initiating streaming post"],
    );
    check(
        "complete",
        "HTTP/1.1 200 OK",
        "1",
        &["operation timed out"],
        &[],
    );
    check(
        "complete",
        "HTTP/1.1 200 OK",
        "0",
        &["body read failed", "operation timed out"],
        &["initiating streaming post"],
    );
    check(
        "warmup",
        "HTTP/1.1 200 OK",
        "1",
        &["body read failed", "operation timed out"],
        &[],
    );
    for mode in ["qwen-think", "qwen-health", "phi-health", "hermes-health"] {
        check(mode, "HTTP/1.1 200 OK", "1", &["operation timed out"], &[]);
    }
    check(
        "qwen-preload",
        "HTTP/1.1 200 OK",
        "1",
        &["body read failed", "operation timed out"],
        &[],
    );
}

/// A readable error body must be the `complete` result. `OLLAMA_LOW_LATENCY=0`
/// used to log it and then start the streaming POST.
fn serve_readable_error(body: &'static str) -> MockServer {
    let (flag, reads, joined, pins, park_tx, park_rx) = fresh_flags();
    let mut server = start_server(move |listener, shutdown| {
        let Some(mut sock) = accept_client(&listener, &shutdown) else {
            return;
        };
        note_drained(&flag, &mut sock);
        use std::io::Write;
        let _ = sock.write_all(
            format!(
                "HTTP/1.1 500 Internal Server Error\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                body.len()
            )
            .as_bytes(),
        );
        let _ = sock.flush();
        pin_join(&joined, PIN_READABLE_JOIN, finish_response(sock));
        park_listener(&shutdown, &park_tx);
    });
    bind_server_state(&mut server, reads, pins, Some(park_rx));
    server
}

#[test]
fn readable_error_status_does_not_start_streaming() {
    let server = serve_readable_error("nope");
    let exe = probe_exe(env!("CARGO_BIN_EXE_ollama_chat_probe"));
    let started = std::time::Instant::now();
    let mut child = ReapedChild::spawn(
        std::process::Command::new(&exe)
            .args(["complete", &format!("http://{}", server.addr())])
            .env("OLLAMA_LOW_LATENCY", "0")
            .env("OLLAMA_TIMEOUT_SECS", "1")
            .env("OLLAMA_EARLY_EXIT", "0")
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped()),
    );
    let status = loop {
        if let Some(status) = child.try_wait().expect("wait") {
            break status;
        }
        if deadline_exceeded(started.elapsed(), std::time::Duration::from_secs(2)) {
            child.kill_and_reap();
            panic!(
                "complete still running after a readable 500: {:?}",
                started.elapsed()
            );
        }
        std::thread::sleep(std::time::Duration::from_millis(20));
    };
    let output = child.wait_with_output().expect("output");
    let stdout = String::from_utf8_lossy(&output.stdout);
    let stderr = String::from_utf8_lossy(&output.stderr);
    let msg = format!("{stdout} {stderr}").to_lowercase();
    assert!(!status.success(), "complete succeeded: {stdout} {stderr}");
    assert!(
        msg.contains("nope") && msg.contains("500"),
        "missing the error body: {stdout} {stderr}"
    );
    assert!(
        !msg.contains("initiating streaming post"),
        "readable 500 started streaming: {stdout} {stderr}"
    );
    drop(server);
}

fn serve_body(body: Vec<u8>) -> MockServer {
    let (_flag, reads, joined, pins, park_tx, park_rx) = fresh_flags();
    let mut server = start_server(move |listener, shutdown| {
        let Some(mut sock) = accept_client(&listener, &shutdown) else {
            return;
        };
        read_http_request(&mut sock);
        let header = format!(
            "HTTP/1.1 200 OK\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
            body.len()
        );
        write_response(sock, header.as_bytes(), &body, &joined);
        park_listener(&shutdown, &park_tx);
    });
    bind_server_state(&mut server, reads, pins, Some(park_rx));
    server
}

fn run_complete(addr: std::net::SocketAddr, early_exit: &str) -> std::process::Output {
    let exe = probe_exe(env!("CARGO_BIN_EXE_ollama_chat_probe"));
    let (mut child, stdout_task, stderr_task) = piped_child(
        std::process::Command::new(&exe)
            .args(["complete", &format!("http://{addr}")])
            .env("OLLAMA_LOW_LATENCY", "1")
            .env("OLLAMA_TIMEOUT_SECS", "5")
            .env("OLLAMA_EARLY_EXIT", early_exit)
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped()),
    );
    // `piped_child` is already reading both pipes. `wait_for_exit` is the kill.
    let status = wait_for_exit(&mut child, std::time::Duration::from_secs(3), "complete");
    joined_output(status, stdout_task, stderr_task)
}

fn serve_oversized_ok() -> MockServer {
    let (flag, reads, joined, pins, park_tx, park_rx) = fresh_flags();
    let mut server = start_server(move |listener, shutdown| {
        let Some(mut sock) = accept_client(&listener, &shutdown) else {
            return;
        };
        note_drained(&flag, &mut sock);
        let body = vec![b'a'; astraweave_llm::MAX_MODEL_STREAM_BYTES + 8];
        let header = format!(
            "HTTP/1.1 200 OK\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
            body.len()
        );
        write_response(sock, header.as_bytes(), &body, &joined);
        park_listener(&shutdown, &park_tx);
    });
    bind_server_state(&mut server, reads, pins, Some(park_rx));
    server
}

/// Write a complete response, then half-close until the client closes or a read times out.
fn write_response(
    mut sock: std::net::TcpStream,
    header: &[u8],
    body: &[u8],
    pins: &std::sync::atomic::AtomicU64,
) {
    use std::io::Write;
    let _ = sock.write_all(header);
    let _ = sock.write_all(body);
    let _ = sock.flush();
    pin_join(pins, PIN_WRITE_JOIN, finish_response(sock));
}

#[test]
fn oversized_chat_body_stops_at_the_stream_budget() {
    let server = serve_oversized_ok();
    let exe = probe_exe(env!("CARGO_BIN_EXE_ollama_chat_probe"));
    let started = std::time::Instant::now();
    let mut child = ReapedChild::spawn(
        std::process::Command::new(&exe)
            .args(["complete", &format!("http://{}", server.addr())])
            .env("OLLAMA_LOW_LATENCY", "1")
            .env("OLLAMA_TIMEOUT_SECS", "5")
            .env("OLLAMA_EARLY_EXIT", "0")
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped()),
    );
    let status = loop {
        if let Some(status) = child.try_wait().expect("wait") {
            break status;
        }
        if deadline_exceeded(started.elapsed(), std::time::Duration::from_secs(3)) {
            child.kill_and_reap();
            panic!("complete kept reading past the stream budget");
        }
        std::thread::sleep(std::time::Duration::from_millis(20));
    };
    let output = child.wait_with_output().expect("output");
    let stdout = String::from_utf8_lossy(&output.stdout);
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(
        !status.success(),
        "oversized body succeeded: {stdout} {stderr}"
    );
    assert!(
        format!("{stdout} {stderr}").contains("model stream exceeds"),
        "{stdout} {stderr}"
    );
    drop(server);
}

fn serve_empty_lines() -> MockServer {
    let (flag, reads, joined, pins, park_tx, park_rx) = fresh_flags();
    let mut server = start_server(move |listener, shutdown| {
        let Some(mut sock) = accept_client(&listener, &shutdown) else {
            return;
        };
        note_drained(&flag, &mut sock);
        // Empty NDJSON lines do not grow the kept text. The byte counter must
        // still stop the read.
        let body = vec![b'\n'; astraweave_llm::MAX_MODEL_STREAM_BYTES + 8];
        let header = format!(
            "HTTP/1.1 200 OK\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
            body.len()
        );
        write_response(sock, header.as_bytes(), &body, &joined);
        park_listener(&shutdown, &park_tx);
    });
    bind_server_state(&mut server, reads, pins, Some(park_rx));
    server
}

#[test]
fn empty_ndjson_lines_stop_at_the_stream_budget() {
    let server = serve_empty_lines();
    let exe = probe_exe(env!("CARGO_BIN_EXE_ollama_chat_probe"));
    let started = std::time::Instant::now();
    let mut child = ReapedChild::spawn(
        std::process::Command::new(&exe)
            .args(["complete", &format!("http://{}", server.addr())])
            .env("OLLAMA_LOW_LATENCY", "1")
            .env("OLLAMA_TIMEOUT_SECS", "5")
            .env("OLLAMA_EARLY_EXIT", "0")
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped()),
    );
    let status = loop {
        if let Some(status) = child.try_wait().expect("wait") {
            break status;
        }
        if deadline_exceeded(started.elapsed(), std::time::Duration::from_secs(3)) {
            child.kill_and_reap();
            panic!("empty NDJSON lines were still streaming");
        }
        std::thread::sleep(std::time::Duration::from_millis(20));
    };
    let output = child.wait_with_output().expect("output");
    let stdout = String::from_utf8_lossy(&output.stdout);
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(
        !status.success(),
        "empty lines succeeded: {stdout} {stderr}"
    );
    assert!(
        format!("{stdout} {stderr}").contains("model stream exceeds"),
        "{stdout} {stderr}"
    );
    drop(server);
}

fn hermes_token_line(token: &str, done: bool) -> String {
    format!(
        r#"{{"model":"adrienbrault/nous-hermes2pro:Q4_K_M","created_at":"2026-10-23T00:00:00.000000000Z","message":{{"role":"assistant","content":"{token}"}},"done":{done}}}"#
    )
}

fn serve_512_token_reply() -> MockServer {
    let (flag, reads, joined, pins, park_tx, park_rx) = fresh_flags();
    let mut server = start_server(move |listener, shutdown| {
        let Some(mut sock) = accept_client(&listener, &shutdown) else {
            return;
        };
        note_drained(&flag, &mut sock);
        let mut body = String::new();
        for i in 0..512 {
            let done = i == 511;
            body.push_str(&hermes_token_line(&format!("t{i:03}"), done));
            body.push('\n');
        }
        let bytes = body.into_bytes();
        let header = format!(
            "HTTP/1.1 200 OK\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
            bytes.len()
        );
        write_response(sock, header.as_bytes(), &bytes, &joined);
        park_listener(&shutdown, &park_tx);
    });
    bind_server_state(&mut server, reads, pins, Some(park_rx));
    server
}

#[test]
fn a_512_token_reply_is_kept() {
    let sample = hermes_token_line("t000", false);
    assert!(
        sample.len() >= 140 && sample.len() <= 180,
        "envelope drifted from a Hermes line: {}",
        sample.len()
    );
    assert!(
        512 * sample.len() > 64 * 1024,
        "512 tokens fit in the old 64 KiB raw cap"
    );
    assert!(512 * (sample.len() + 1) < astraweave_llm::MAX_MODEL_STREAM_BYTES);
    let server = serve_512_token_reply();
    let exe = probe_exe(env!("CARGO_BIN_EXE_ollama_chat_probe"));
    let started = std::time::Instant::now();
    let mut child = ReapedChild::spawn(
        std::process::Command::new(&exe)
            .args(["complete", &format!("http://{}", server.addr())])
            .env("OLLAMA_LOW_LATENCY", "1")
            .env("OLLAMA_TIMEOUT_SECS", "5")
            .env("OLLAMA_EARLY_EXIT", "0")
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped()),
    );
    let status = loop {
        if let Some(status) = child.try_wait().expect("wait") {
            break status;
        }
        if deadline_exceeded(started.elapsed(), std::time::Duration::from_secs(3)) {
            child.kill_and_reap();
            panic!("512-token reply was still open");
        }
        std::thread::sleep(std::time::Duration::from_millis(20));
    };
    let output = child.wait_with_output().expect("output");
    let stdout = String::from_utf8_lossy(&output.stdout);
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(
        status.success(),
        "512-token reply was capped: {stdout} {stderr}"
    );
    assert!(stdout.contains("t000"), "missing first token: {stdout}");
    assert!(stdout.contains("t511"), "missing last token: {stdout}");
    drop(server);
}

#[test]
fn plain_text_over_64kib_is_rejected() {
    for early in ["0", "1"] {
        let server = serve_body(vec![b'a'; 80 * 1024]);
        let output = run_complete(server.addr(), early);
        let stdout = String::from_utf8_lossy(&output.stdout);
        let stderr = String::from_utf8_lossy(&output.stderr);
        assert!(
            !output.status.success(),
            "80 KiB plain text succeeded with early_exit={early}: {stdout} {stderr}"
        );
        assert!(
            format!("{stdout} {stderr}").contains("64 KiB"),
            "early_exit={early}: {stdout} {stderr}"
        );
        assert!(
            stdout.len() < 4 * 1024,
            "80 KiB plain text was returned with early_exit={early}: {} bytes",
            stdout.len()
        );
        drop(server);
    }
}

#[test]
fn plain_text_of_exactly_64kib_is_kept() {
    let server = serve_body(vec![b'a'; astraweave_llm::MAX_MODEL_JSON_BYTES]);
    let output = run_complete(server.addr(), "1");
    let stdout = String::from_utf8_lossy(&output.stdout);
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(
        output.status.success(),
        "exactly 64 KiB was rejected: {stderr} stdout_len={}",
        stdout.len()
    );
    let body = stdout.rsplit_once('\n').expect("log line").1;
    assert_eq!(body.len(), astraweave_llm::MAX_MODEL_JSON_BYTES, "{stderr}");
    assert!(body.bytes().all(|byte| byte == b'a'), "{stderr}");
    drop(server);
}

#[test]
fn message_content_over_64kib_without_a_newline_is_rejected() {
    for early in ["0", "1"] {
        let mut body = br#"{"message":{"content":""#.to_vec();
        body.extend(std::iter::repeat(b'q').take(70 * 1024));
        body.extend(br#""}}"#);
        assert!(!body.contains(&b'\n'));
        let server = serve_body(body);
        let output = run_complete(server.addr(), early);
        let stdout = String::from_utf8_lossy(&output.stdout);
        let stderr = String::from_utf8_lossy(&output.stderr);
        assert!(
            !output.status.success(),
            "70 KiB content succeeded with early_exit={early}: {} bytes {stderr}",
            stdout.len()
        );
        assert!(
            format!("{stdout} {stderr}").contains("64 KiB"),
            "early_exit={early}: {stdout} {stderr}"
        );
        assert!(
            stdout.len() < 4 * 1024,
            "70 KiB content was returned with early_exit={early}: {} bytes",
            stdout.len()
        );
        drop(server);
    }
}

#[test]
fn a_mebibyte_of_newlines_finishes() {
    let server = serve_body(vec![b'\n'; astraweave_llm::MAX_MODEL_STREAM_BYTES]);
    let started = std::time::Instant::now();
    let output = run_complete(server.addr(), "0");
    assert!(
        started.elapsed() < std::time::Duration::from_secs(4),
        "newline drain took {:?}",
        started.elapsed()
    );
    let stdout = String::from_utf8_lossy(&output.stdout);
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(
        !output.status.success(),
        "newline body succeeded: {stdout} {stderr}"
    );
    assert!(
        !format!("{stdout} {stderr}").contains("model stream exceeds"),
        "the inclusive raw budget rejected an exact 1 MiB body: {stdout} {stderr}"
    );
    assert!(stdout.len() < 4 * 1024, "{}", stdout.len());
    drop(server);
}

fn serve_bad_utf8_line() -> MockServer {
    let (flag, reads, joined, pins, park_tx, park_rx) = fresh_flags();
    let mut server = start_server(move |listener, shutdown| {
        let Some(mut sock) = accept_client(&listener, &shutdown) else {
            return;
        };
        note_drained(&flag, &mut sock);
        let body = b"\xff\n";
        let header = format!(
            "HTTP/1.1 200 OK\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
            body.len()
        );
        write_response(sock, header.as_bytes(), body, &joined);
        park_listener(&shutdown, &park_tx);
    });
    bind_server_state(&mut server, reads, pins, Some(park_rx));
    server
}

#[test]
fn invalid_utf8_line_is_an_error() {
    let server = serve_bad_utf8_line();
    let exe = probe_exe(env!("CARGO_BIN_EXE_ollama_chat_probe"));
    let started = std::time::Instant::now();
    let mut child = ReapedChild::spawn(
        std::process::Command::new(&exe)
            .args(["complete", &format!("http://{}", server.addr())])
            .env("OLLAMA_LOW_LATENCY", "1")
            .env("OLLAMA_TIMEOUT_SECS", "2")
            .env("OLLAMA_EARLY_EXIT", "0")
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped()),
    );
    let status = loop {
        if let Some(status) = child.try_wait().expect("wait") {
            break status;
        }
        if deadline_exceeded(started.elapsed(), std::time::Duration::from_secs(2)) {
            child.kill_and_reap();
            panic!("invalid utf-8 line was still open");
        }
        std::thread::sleep(std::time::Duration::from_millis(20));
    };
    let output = child.wait_with_output().expect("output");
    let stdout = String::from_utf8_lossy(&output.stdout);
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(
        !status.success(),
        "invalid utf-8 succeeded: {stdout} {stderr}"
    );
    assert!(
        format!("{stdout} {stderr}")
            .to_lowercase()
            .contains("utf-8"),
        "{stdout} {stderr}"
    );
    drop(server);
}

fn serve_good_line_then_bad_utf8() -> MockServer {
    let (flag, reads, joined, pins, park_tx, park_rx) = fresh_flags();
    let mut server = start_server(move |listener, shutdown| {
        let Some(mut sock) = accept_client(&listener, &shutdown) else {
            return;
        };
        note_drained(&flag, &mut sock);
        let body = b"{\"message\":{\"content\":\"hello\"}}\n\xff\n";
        let header = format!(
            "HTTP/1.1 200 OK\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
            body.len()
        );
        write_response(sock, header.as_bytes(), body, &joined);
        park_listener(&shutdown, &park_tx);
    });
    bind_server_state(&mut server, reads, pins, Some(park_rx));
    server
}

#[test]
fn good_line_before_bad_utf8_is_kept() {
    let server = serve_good_line_then_bad_utf8();
    let exe = probe_exe(env!("CARGO_BIN_EXE_ollama_chat_probe"));
    let started = std::time::Instant::now();
    let mut child = ReapedChild::spawn(
        std::process::Command::new(&exe)
            .args(["complete", &format!("http://{}", server.addr())])
            .env("OLLAMA_LOW_LATENCY", "1")
            .env("OLLAMA_TIMEOUT_SECS", "2")
            .env("OLLAMA_EARLY_EXIT", "0")
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped()),
    );
    let status = loop {
        if let Some(status) = child.try_wait().expect("wait") {
            break status;
        }
        if deadline_exceeded(started.elapsed(), std::time::Duration::from_secs(2)) {
            child.kill_and_reap();
            panic!("good line then bad utf-8 was still open");
        }
        std::thread::sleep(std::time::Duration::from_millis(20));
    };
    let output = child.wait_with_output().expect("output");
    let stdout = String::from_utf8_lossy(&output.stdout);
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(
        status.success(),
        "good token was dropped: {stdout} {stderr}"
    );
    assert!(
        stdout.contains("hello"),
        "kept token missing: {stdout} {stderr}"
    );
    drop(server);
}

#[test]
fn silent_accept_fails_near_the_header_timeout() {
    let check = |mode: &str, first_not_found: bool| {
        let (_elapsed, output) = probe_headers_near_timeout(mode, first_not_found);
        let stdout = String::from_utf8_lossy(&output.stdout);
        let stderr = String::from_utf8_lossy(&output.stderr);
        assert!(
            !output.status.success(),
            "{mode} succeeded: {stdout} {stderr}"
        );
        let msg = format!("{stdout} {stderr}").to_lowercase();
        assert!(
            msg.contains("headers")
                || msg.contains("timeout")
                || msg.contains("timed out")
                || msg.contains("error sending request"),
            "{mode}: {stdout} {stderr}"
        );
    };
    check("complete", false);
    check("complete", true);
    check("qwen-stream", false);
    check("hermes-stream", false);
}

fn run_until(
    mode: &str,
    addr: std::net::SocketAddr,
    idle_secs: &str,
    lifetime_ms: &str,
    kill_after: std::time::Duration,
) -> (std::time::Duration, std::process::Output) {
    let exe = probe_exe(env!("CARGO_BIN_EXE_ollama_chat_probe"));
    let started = std::time::Instant::now();
    let (mut child, stdout_task, stderr_task) = piped_child(
        std::process::Command::new(&exe)
            .args([mode, &format!("http://{addr}")])
            .env("OLLAMA_LOW_LATENCY", "1")
            .env("OLLAMA_TIMEOUT_SECS", idle_secs)
            .env("OLLAMA_STREAM_LIFETIME_MS", lifetime_ms)
            .env("OLLAMA_EARLY_EXIT", "0")
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped()),
    );
    let status = wait_for_exit(&mut child, kill_after, mode);
    let elapsed = started.elapsed();
    (elapsed, joined_output(status, stdout_task, stderr_task))
}

/// Headers arrive and the declared body never does.
/// `first_not_found` answers `/api/chat` with an empty 404 so `complete`
/// reads the withheld body from `/api/generate`.
fn serve_withheld_body(status_line: &'static str, first_not_found: bool) -> MockServer {
    serve_withheld_body_watched(status_line, first_not_found, None)
}

fn serve_withheld_body_watched(
    status_line: &'static str,
    first_not_found: bool,
    phase: Option<std::sync::mpsc::Sender<u8>>,
) -> MockServer {
    let (_flag, reads, joined, pins, park_tx, park_rx) = fresh_flags();
    drop(park_tx);
    drop(park_rx);
    let mut server = start_server(move |listener, shutdown| {
        let mut drains = Vec::new();
        let mut first = true;
        loop {
            let Some(mut sock) = accept_client(&listener, &shutdown) else {
                break;
            };
            read_http_request(&mut sock);
            use std::io::Write;
            if not_found_on_first(first, first_not_found) {
                first = false;
                let _ = sock.write_all(NOT_FOUND_RESPONSE);
                let _ = sock.flush();
                notify(&phase, PHASE_NOT_FOUND);
                push_drain(&mut drains, sock, &joined, PIN_WITHHELD_404);
                continue;
            }
            let _ = write!(
                sock,
                "{status_line}\r\nContent-Length: 64\r\nConnection: close\r\n\r\n"
            );
            let _ = sock.flush();
            notify(&phase, PHASE_STATUS);
            let _ = shutdown.recv();
            push_drain(&mut drains, sock, &joined, PIN_WITHHELD_STATUS);
            break;
        }
        pin_drains(drains, &joined, PIN_WITHHELD_JOIN);
    });
    bind_server_state(&mut server, reads, pins, None);
    server
}

#[test]
fn withheld_error_body_ends_at_the_lifetime() {
    // Thinking mode reads the JSON body only after a success status, so
    // that path withholds a 200. `complete` withholds the 500, including
    // the `/api/generate` fallback.
    for (mode, status_line, first_not_found) in [
        ("complete", "HTTP/1.1 500 Internal Server Error", false),
        ("complete", "HTTP/1.1 500 Internal Server Error", true),
        ("qwen-think", "HTTP/1.1 200 OK", false),
    ] {
        let server = serve_withheld_body(status_line, first_not_found);
        let (elapsed, out) = run_until(
            mode,
            server.addr(),
            "20",
            "400",
            std::time::Duration::from_secs(2),
        );
        let stdout = String::from_utf8_lossy(&out.stdout);
        let stderr = String::from_utf8_lossy(&out.stderr);
        assert!(
            !out.status.success(),
            "{mode} first_not_found={first_not_found} succeeded: {stdout} {stderr}"
        );
        assert!(
            elapsed >= std::time::Duration::from_millis(250),
            "{mode} returned before the lifetime ({elapsed:?}): {stdout} {stderr}"
        );
        assert!(
            elapsed < std::time::Duration::from_secs(2),
            "{mode} waited out the idle timeout ({elapsed:?}): {stdout} {stderr}"
        );
        let msg = format!("{stdout} {stderr}");
        assert!(msg.contains("streaming lifetime deadline"), "{mode}: {msg}");
        assert!(
            !msg.contains("operation timed out"),
            "{mode} used the idle read timeout: {msg}"
        );
        drop(server);
    }
}

#[test]
fn withheld_headers_end_at_the_lifetime() {
    for (mode, first_not_found) in [
        ("complete", false),
        ("complete", true),
        ("hermes-stream", false),
        ("qwen-stream", false),
    ] {
        let server = serve_no_headers(first_not_found);
        let (elapsed, out) = run_until(
            mode,
            server.addr(),
            "20",
            "400",
            std::time::Duration::from_secs(2),
        );
        let stdout = String::from_utf8_lossy(&out.stdout);
        let stderr = String::from_utf8_lossy(&out.stderr);
        assert!(
            !out.status.success(),
            "{mode} first_not_found={first_not_found} succeeded: {stdout} {stderr}"
        );
        assert!(
            elapsed >= std::time::Duration::from_millis(250),
            "{mode} returned before the lifetime ({elapsed:?}): {stdout} {stderr}"
        );
        assert!(
            elapsed < std::time::Duration::from_secs(2),
            "{mode} waited out the idle timeout ({elapsed:?}): {stdout} {stderr}"
        );
        let msg = format!("{stdout} {stderr}");
        assert!(msg.contains("streaming lifetime deadline"), "{mode}: {msg}");
        drop(server);
    }
}

/// Headers and a token are written only after the probe has already returned.
/// The call fails on the header wait and does not accept the body.
fn serve_late_headers() -> MockServer {
    let (flag, reads, joined, pins, park_tx, park_rx) = fresh_flags();
    drop(park_tx);
    drop(park_rx);
    let mut server = start_server(move |listener, shutdown| {
        let mut held = Vec::new();
        accept_until_shutdown(&listener, &shutdown, |mut sock| {
            note_drained(&flag, &mut sock);
            held.push(sock);
        });
        for mut sock in held {
            use std::io::Write;
            pin_on(&joined, PIN_LATE_HOLD);
            let body = "{\"message\":{\"content\":\"late-token\"},\"done\":true}\n";
            let _ = write!(
                sock,
                "HTTP/1.1 200 OK\r\nContent-Type: application/x-ndjson\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                body.len()
            );
            let _ = sock.flush();
            pin_on(&joined, PIN_LATE_WRITE);
            pin_join(&joined, PIN_LATE_JOIN, finish_response(sock));
        }
    });
    bind_server_state(&mut server, reads, pins, None);
    server
}

#[test]
fn late_headers_fail_cleanly() {
    for mode in ["complete", "qwen-stream"] {
        let server = serve_late_headers();
        let (elapsed, out) = run_until(
            mode,
            server.addr(),
            "10",
            "300",
            std::time::Duration::from_secs(2),
        );
        let stdout = String::from_utf8_lossy(&out.stdout);
        let stderr = String::from_utf8_lossy(&out.stderr);
        assert!(
            !out.status.success(),
            "{mode} accepted late headers: {stdout} {stderr}"
        );
        assert!(
            elapsed >= std::time::Duration::from_millis(250),
            "{mode} returned before the lifetime ({elapsed:?}): {stdout} {stderr}"
        );
        assert!(
            elapsed < std::time::Duration::from_secs(2),
            "{mode} waited out the idle timeout ({elapsed:?}): {stdout} {stderr}"
        );
        assert!(
            !stdout.contains("late-token"),
            "{mode} kept the late body: {stdout} {stderr}"
        );
        let msg = format!("{stdout} {stderr}");
        assert!(msg.contains("streaming lifetime deadline"), "{mode}: {msg}");
        drop(server);
    }
}

#[test]
fn lifetime_after_a_token_returns_the_token() {
    let server = serve_slow_chunks(1, Some(1));
    let (elapsed, out) = run_until(
        "complete",
        server.addr(),
        "10",
        "400",
        std::time::Duration::from_secs(2),
    );
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert!(
        out.status.success(),
        "token before the lifetime was dropped: {stdout} {stderr}"
    );
    assert!(
        elapsed >= std::time::Duration::from_millis(250),
        "returned before the lifetime ({elapsed:?}): {stdout} {stderr}"
    );
    assert!(
        elapsed < std::time::Duration::from_secs(2),
        "waited out the idle timeout ({elapsed:?}): {stdout} {stderr}"
    );
    assert!(
        stdout.contains("n00"),
        "kept token missing: {stdout} {stderr}"
    );
    drop(server);
}

#[test]
fn idle_timeout_keeps_partial_chunks() {
    assert!(
        5 * CHUNK_GAP < std::time::Duration::from_secs(2),
        "five chunk gaps are not inside the 2s idle timeout"
    );
    let server = serve_slow_chunks(5, Some(5));
    let (_elapsed, out) = run_against("complete", server.addr(), std::time::Duration::from_secs(4));
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert!(
        out.status.success(),
        "partial stream failed: {stdout} {stderr}"
    );
    for i in 0..5 {
        assert!(
            stdout.contains(&format!("n{i:02}")),
            "dropped partial token n{i:02}: {stdout}"
        );
    }
    drop(server);
}

fn read_exact_n(sock: &mut std::net::TcpStream, len: usize) -> Vec<u8> {
    sock.set_read_timeout(Some(MOCK_READ_TIMEOUT))
        .expect("read timeout");
    let mut buf = vec![0u8; len];
    std::io::Read::read_exact(sock, &mut buf).expect("response");
    buf
}

fn collect_queued(mut read: impl FnMut(&mut [u8]) -> std::io::Result<usize>) -> (Vec<u8>, u32) {
    let mut buf = [0u8; 2048];
    let mut got = Vec::new();
    let mut spins = 0u32;
    let mut turns = 0u32;
    loop {
        turns += 1;
        if turns > QUEUED_TURN_CAP {
            panic!("collect_queued exceeded {QUEUED_TURN_CAP} turns");
        }
        match read(&mut buf) {
            Ok(0) => break,
            Ok(n) => got.extend_from_slice(&buf[..n]),
            Err(err) if err.kind() == std::io::ErrorKind::Interrupted => {
                spins += 1;
                assert!(spins <= 4, "queued read made no progress");
                continue;
            }
            Err(err)
                if err.kind() == std::io::ErrorKind::WouldBlock
                    || err.kind() == std::io::ErrorKind::TimedOut =>
            {
                break;
            }
            Err(err) => panic!("queued read: {err}"),
        }
    }
    (got, spins)
}

fn queued_bytes(sock: &mut std::net::TcpStream) -> Vec<u8> {
    // A deleted `set_nonblocking` must not block the suite. `PEEK_WAIT` is the
    // ceiling for that blocking read. The byte tests still see data that is
    // already queued.
    let _ = sock.set_read_timeout(Some(PEEK_WAIT));
    sock.set_nonblocking(true).expect("nonblocking");
    let (got, _) = collect_queued(|buf| std::io::Read::read(sock, buf));
    let _ = sock.set_nonblocking(false);
    got
}

fn command_from_spec(specs: &[(&str, &[&str])], extra: Option<&str>) -> std::process::Command {
    let index = if cfg!(windows) { 1 } else { 0 };
    let (program, args) = specs[index];
    let mut cmd = std::process::Command::new(program);
    cmd.args(args);
    if let Some(extra) = extra {
        cmd.arg(extra);
    }
    cmd
}

fn hang_command() -> std::process::Command {
    // About 5 s (`sleep 5` / `ping -n 6`). A deadline that never fires used to
    // sit in `sleep 30` until the mutant runner's own cap. The child still
    // outlives a zero limit.
    let mut cmd = command_from_spec(HANG_SPECS, None);
    cmd.stdout(std::process::Stdio::null())
        .stderr(std::process::Stdio::null());
    cmd
}

fn process_alive(pid: u32) -> bool {
    if cfg!(windows) {
        let output = std::process::Command::new("tasklist")
            .args(["/FI", &format!("PID eq {pid}"), "/FO", "CSV", "/NH"])
            .output()
            .expect("tasklist");
        String::from_utf8_lossy(&output.stdout).contains(&format!("\"{pid}\""))
    } else {
        std::process::Command::new("kill")
            .args(["-0", &pid.to_string()])
            .stdout(std::process::Stdio::null())
            .stderr(std::process::Stdio::null())
            .status()
            .map(|status| status.success())
            .unwrap_or(false)
    }
}

#[test]
fn collect_queued_returns_bytes_and_stops_when_the_socket_is_quiet() {
    let mut steps = vec![
        Err(std::io::ErrorKind::Interrupted),
        Ok(&b"ab"[..]),
        Err(std::io::ErrorKind::WouldBlock),
        Ok(&b"no"[..]),
    ];
    let mut calls = 0;
    let (got, spins) = collect_queued(|buf| {
        calls += 1;
        match steps.remove(0) {
            Ok(data) => {
                buf[..data.len()].copy_from_slice(data);
                Ok(data.len())
            }
            Err(kind) => Err(std::io::Error::new(kind, "queued")),
        }
    });
    assert_eq!(got, b"ab");
    assert_eq!(spins, 1, "the interrupted read was not counted");
    assert_eq!(calls, 3, "a quiet read was retried");

    let (got, spins) =
        collect_queued(|_| Err(std::io::Error::new(std::io::ErrorKind::TimedOut, "quiet")));
    assert!(
        got.is_empty(),
        "a timed-out read was treated as queued data"
    );
    assert_eq!(spins, 0);
}

#[test]
#[should_panic(expected = "queued read")]
fn collect_queued_panics_when_the_peer_resets() {
    let (_got, _spins) = collect_queued(|_| {
        Err(std::io::Error::new(
            std::io::ErrorKind::ConnectionReset,
            "reset",
        ))
    });
}

/// Wait until `want` is in `sock`'s receive buffer. `peek` does not consume
/// the bytes, so [`queued_bytes`] still has to drain them.
///
/// `write_all` returns when the local stack accepts the bytes. On macOS the
/// peer can still read an empty nonblocking queue. The wait is bounded at 2s.
fn wait_until_queued(sock: &std::net::TcpStream, want: &[u8]) {
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(2);
    let mut buf = vec![0u8; want.len()];
    loop {
        let left = deadline.saturating_duration_since(std::time::Instant::now());
        assert!(
            !left.is_zero(),
            "peer bytes {want:?} were not queued within 2s"
        );
        sock.set_read_timeout(Some(left.min(PEEK_WAIT)))
            .expect("peek timeout");
        match sock.peek(&mut buf) {
            Ok(n) if n >= want.len() => {
                assert_eq!(&buf[..want.len()], want, "queued prefix");
                return;
            }
            Ok(0) => panic!("peer closed before {want:?} was queued"),
            Ok(_) => {}
            Err(err)
                if matches!(
                    err.kind(),
                    std::io::ErrorKind::Interrupted
                        | std::io::ErrorKind::WouldBlock
                        | std::io::ErrorKind::TimedOut
                ) => {}
            Err(err) => panic!("peek failed: {err}"),
        }
    }
}

#[test]
fn queued_bytes_returns_bytes_the_peer_already_wrote() {
    let listener = std::net::TcpListener::bind("127.0.0.1:0").expect("bind");
    let addr = listener.local_addr().expect("addr");
    let mut client = std::net::TcpStream::connect(addr).expect("connect");
    let (mut server, _) = listener.accept().expect("accept");
    use std::io::Write;
    client.write_all(b"hello").expect("write");
    client.flush().expect("flush");
    wait_until_queued(&server, b"hello");
    assert_eq!(queued_bytes(&mut server), b"hello");
    drop(client);
}

fn stop_command(pid: u32) -> std::process::Command {
    let mut cmd = command_from_spec(STOP_SPECS, Some(&pid.to_string()));
    cmd.stdout(std::process::Stdio::null())
        .stderr(std::process::Stdio::null());
    cmd
}

fn stop_pid(pid: u32) {
    let _ = stop_command(pid).status();
}

#[test]
fn stop_pid_kills_the_hang_process() {
    let mut child = hang_command().spawn().expect("spawn");
    let pid = child.id();
    assert!(process_alive(pid), "hang child was not alive");
    stop_pid(pid);
    let mut reaped = false;
    for _ in 0..100_000 {
        match child.try_wait() {
            Ok(Some(_)) => {
                reaped = true;
                break;
            }
            Ok(None) => std::thread::yield_now(),
            Err(err) => panic!("wait after stop_pid: {err}"),
        }
    }
    if !reaped {
        let _ = child.kill();
        let _ = child.wait();
    }
    assert!(reaped, "stop_pid left the process running");
}

const EMPTY_POST: &[u8] =
    b"POST /api/chat HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 0\r\n\r\n";

#[test]
fn buffered_result_wait_is_three_seconds() {
    assert_eq!(buffered_result_wait(), std::time::Duration::from_secs(3));
    assert!(buffered_result_wait() > MOCK_READ_TIMEOUT);
}

#[test]
fn deadline_exceeded_is_strictly_after_the_limit() {
    let limit = std::time::Duration::from_secs(4);
    assert!(!deadline_exceeded(limit, limit));
    assert!(!deadline_exceeded(
        limit.saturating_sub(std::time::Duration::from_nanos(1)),
        limit
    ));
    assert!(deadline_exceeded(
        limit + std::time::Duration::from_nanos(1),
        limit
    ));
}

struct CountingReader {
    hits: u32,
}

impl std::io::Read for CountingReader {
    fn read(&mut self, buf: &mut [u8]) -> std::io::Result<usize> {
        self.hits += 1;
        buf[0] = b'q';
        Ok(1)
    }
}

#[test]
fn drain_reads_stops_at_exactly_the_read_cap() {
    let mut reader = CountingReader { hits: 0 };
    let reads = drain_reads(&mut reader, DRAIN_READ_CAP);
    assert_eq!(reads, DRAIN_READ_CAP);
    assert_eq!(reader.hits, DRAIN_READ_CAP);
    assert_eq!(DRAIN_READ_CAP, 8192);
}

struct QuietReader;

impl std::io::Read for QuietReader {
    fn read(&mut self, _buf: &mut [u8]) -> std::io::Result<usize> {
        Err(std::io::Error::new(std::io::ErrorKind::TimedOut, "quiet"))
    }
}

#[test]
fn drain_reads_returns_on_the_first_quiet_read() {
    assert_eq!(drain_reads(&mut QuietReader, DRAIN_READ_CAP), 1);
}

#[test]
fn accept_client_sets_read_and_write_timeouts() {
    let listener = std::net::TcpListener::bind("127.0.0.1:0").expect("bind");
    let addr = listener.local_addr().expect("addr");
    let _client = std::net::TcpStream::connect(addr).expect("connect");
    let (_tx, rx) = std::sync::mpsc::channel();
    let sock = accept_client(&listener, &rx).expect("accepted");
    assert_eq!(
        sock.read_timeout().expect("read timeout"),
        Some(MOCK_READ_TIMEOUT)
    );
    assert_eq!(
        sock.write_timeout().expect("write timeout"),
        Some(MOCK_READ_TIMEOUT)
    );
    assert!(
        sock.nodelay().expect("nodelay"),
        "accepted socket nagle is on"
    );
}

#[test]
fn fail_deadline_records_the_shared_miss() {
    let miss = DeadlineMiss::new();
    let mut child = ReapedChild::spawn(&mut hang_command());
    let panicked = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
        wait_for_exit_sharing(
            &mut child,
            &miss,
            std::time::Duration::from_millis(40),
            "short",
        );
    }));
    let text = panic_text(panicked.expect_err("deadline did not fail").as_ref());
    assert!(text.contains("short still running"), "{text}");
    assert!(miss.already(), "fail_deadline did not record the miss");
}

#[test]
fn start_server_join_bound_is_six_seconds() {
    assert_eq!(MOCK_JOIN_BOUND, std::time::Duration::from_secs(6));
    let server = start_server(|_listener, shutdown| {
        let _ = shutdown.recv();
    });
    assert_eq!(server.join_bound, MOCK_JOIN_BOUND);
}

#[test]
fn wait_or_stop_consumes_a_queued_shutdown() {
    let (_value_tx, value_rx) = std::sync::mpsc::channel::<u8>();
    let (shut_tx, shut_rx) = std::sync::mpsc::channel();
    shut_tx.send(()).expect("queue shutdown");
    let started = std::time::Instant::now();
    assert!(wait_or_stop(&value_rx, &shut_rx).is_none());
    assert!(
        started.elapsed() < std::time::Duration::from_millis(200),
        "queued shutdown was not observed"
    );
    assert!(shut_rx.try_recv().is_err(), "shutdown was still queued");
}

fn stderr_flood_command() -> std::process::Command {
    let mut cmd = command_from_spec(STDERR_FLOOD_SPECS, None);
    cmd.stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::piped());
    cmd
}

#[test]
fn stderr_larger_than_the_pipe_buffer_is_drained() {
    // The kill covers process start. The size assert is the drain. Job
    // 141098758407 failed the old 2s bound while PowerShell was still starting.
    let (mut child, _stdout, stderr_task) = piped_child(&mut stderr_flood_command());
    let status = wait_for_exit(
        &mut child,
        std::time::Duration::from_secs(10),
        "stderr flood",
    );
    let err = stderr_task.join().expect("stderr thread");
    assert!(status.success(), "stderr flood exited {status}");
    assert_eq!(
        err.len(),
        128 * 1024,
        "stderr drain kept {} bytes",
        err.len()
    );
}

#[test]
fn try_wait_observes_a_child_that_has_exited() {
    let mut cmd = if cfg!(windows) {
        let mut cmd = std::process::Command::new("cmd");
        cmd.args(["/C", "exit", "0"]);
        cmd
    } else {
        let cmd = std::process::Command::new("true");
        cmd
    };
    let mut child = ReapedChild::spawn(&mut cmd);
    let started = std::time::Instant::now();
    let status = loop {
        if let Some(status) = child.try_wait().expect("wait") {
            break status;
        }
        if started.elapsed() > std::time::Duration::from_millis(500) {
            panic!("try_wait did not observe the exit");
        }
        std::thread::sleep(std::time::Duration::from_millis(10));
    };
    assert!(status.success(), "exited child was a failure");
}

#[test]
fn gap_elapsed_follows_the_shutdown_channel() {
    let (tx, rx) = std::sync::mpsc::channel();
    assert!(gap_elapsed(&rx, std::time::Duration::ZERO));
    tx.send(()).expect("queue shutdown");
    assert!(!gap_elapsed(&rx, std::time::Duration::ZERO));
    drop(tx);
    assert!(!gap_elapsed(&rx, std::time::Duration::from_secs(30)));
}

#[test]
fn chunk_gap_wakes_inside_the_kill_slack() {
    // CHUNK_GAP is 50 ms. The lower bound is that gap. The upper bound is
    // CHUNK_GAP + CHUNK_GAP, just under 100 ms. A coalesced macOS condvar
    // wake of about 130 ms fails this upper bound. Sixty gaps are not part
    // of this assertion. The 8s kill stays on
    // `slow_chunks_longer_than_the_timeout_are_kept`.
    let (_tx, rx) = std::sync::mpsc::channel();
    let started = std::time::Instant::now();
    assert!(gap_elapsed(&rx, CHUNK_GAP));
    let elapsed = started.elapsed();
    assert!(elapsed >= CHUNK_GAP, "gap returned early ({elapsed:?})");
    assert!(
        elapsed < CHUNK_GAP + CHUNK_GAP,
        "gap ran long ({elapsed:?})"
    );
}

#[test]
fn not_found_on_first_is_only_the_fallback_request() {
    assert!(!not_found_on_first(true, false));
    assert!(not_found_on_first(true, true));
    assert!(!not_found_on_first(false, true));
    assert!(!not_found_on_first(false, false));
}

#[test]
fn should_signal_child_only_when_it_has_not_exited() {
    assert!(should_signal_child(false));
    assert!(!should_signal_child(true));
}

#[test]
fn shutdown_requested_tracks_the_channel() {
    let (tx, rx) = std::sync::mpsc::channel();
    assert!(!shutdown_requested(&rx));
    tx.send(()).expect("shutdown");
    assert!(shutdown_requested(&rx));
    drop(tx);
    assert!(shutdown_requested(&rx));
}

#[test]
fn peek_again_retries_only_the_three_transient_errors() {
    assert!(peek_again(std::io::ErrorKind::Interrupted));
    assert!(peek_again(std::io::ErrorKind::TimedOut));
    assert!(peek_again(std::io::ErrorKind::WouldBlock));
    assert!(!peek_again(std::io::ErrorKind::ConnectionReset));
}

#[test]
fn wait_until_peek_retries_transient_errors_and_stops_otherwise() {
    let retry = |kind: std::io::ErrorKind| {
        let (tx, rx) = std::sync::mpsc::channel();
        let mut calls = 0;
        let saw = wait_until_peek(
            |_| {
                calls += 1;
                if calls == 1 {
                    Err(std::io::Error::new(kind, "again"))
                } else {
                    // Queued before the not-ready arm waits, so a `ready` guard
                    // that never matches returns instead of polling.
                    let _ = tx.send(());
                    Ok(3)
                }
            },
            &rx,
            |_| true,
        );
        (saw, calls)
    };
    for kind in [
        std::io::ErrorKind::Interrupted,
        std::io::ErrorKind::TimedOut,
        std::io::ErrorKind::WouldBlock,
    ] {
        let (saw, calls) = retry(kind);
        assert!(saw, "{kind:?} was not retried");
        assert_eq!(calls, 2, "{kind:?}");
    }

    let (_tx, rx) = std::sync::mpsc::channel();
    let mut calls = 0;
    let saw = wait_until_peek(
        |_| {
            calls += 1;
            if calls == 1 {
                Err(std::io::Error::new(
                    std::io::ErrorKind::ConnectionReset,
                    "reset",
                ))
            } else {
                Ok(3)
            }
        },
        &rx,
        |_| true,
    );
    assert!(!saw, "a reset was retried");
    assert_eq!(calls, 1);

    let (tx, rx) = std::sync::mpsc::channel();
    tx.send(()).expect("shutdown");
    let mut calls = 0;
    let saw = wait_until_peek(
        |_| {
            calls += 1;
            Ok(4)
        },
        &rx,
        |_| true,
    );
    assert!(!saw);
    assert_eq!(calls, 0, "peek ran after shutdown");

    let (_tx, rx) = std::sync::mpsc::channel();
    let mut calls = 0;
    let saw = wait_until_peek(
        |_| {
            calls += 1;
            if calls == 1 {
                Ok(0)
            } else {
                Ok(4)
            }
        },
        &rx,
        |_| true,
    );
    assert!(!saw, "a closed peer was treated as ready");
    assert_eq!(calls, 1);

    let (tx, rx) = std::sync::mpsc::channel();
    let mut calls = 0;
    let saw = wait_until_peek(
        |buf| {
            calls += 1;
            if calls == 1 {
                let _ = tx.send(());
                buf[..2].copy_from_slice(b"xx");
                Ok(2)
            } else {
                buf[..5].copy_from_slice(b"ready");
                Ok(5)
            }
        },
        &rx,
        |buf| buf == b"ready",
    );
    assert!(!saw, "an unready buffer ignored shutdown");
    assert_eq!(calls, 1);
}

#[test]
fn read_http_request_sets_the_socket_read_timeout() {
    let (done_tx, done_rx) = std::sync::mpsc::channel();
    let server = start_server(move |listener, shutdown| {
        let Some(mut sock) = accept_client(&listener, &shutdown) else {
            return;
        };
        // `accept_if` already set this timeout. Clear it so the assert sees
        // the call inside `read_http_request`. A deleted call leaves `None`.
        sock.set_read_timeout(None).expect("clear read timeout");
        read_http_request(&mut sock);
        let timeout = sock.read_timeout().expect("read timeout");
        let _ = done_tx.send(timeout);
        let _ = shutdown.recv();
    });
    let mut client = std::net::TcpStream::connect(server.addr()).expect("connect");
    use std::io::Write;
    client.write_all(EMPTY_POST).expect("request");
    let timeout = done_rx
        .recv_timeout(buffered_result_wait())
        .expect("server read the request");
    assert_eq!(timeout, Some(MOCK_READ_TIMEOUT));
    drop(client);
    drop(server);
}

#[test]
fn wait_until_socket_peek_sets_the_read_timeout() {
    let (tx, rx) = std::sync::mpsc::channel();
    tx.send(()).expect("shutdown");
    let listener = std::net::TcpListener::bind("127.0.0.1:0").expect("bind");
    let addr = listener.local_addr().expect("addr");
    let client = std::net::TcpStream::connect(addr).expect("connect");
    let (mut sock, _) = listener.accept().expect("accept");
    // The peer has shut its write side, so a peek is `Ok(0)` even when the
    // shutdown flag is ignored. The timeout is set before that peek.
    client
        .shutdown(std::net::Shutdown::Write)
        .expect("shut client write");
    assert!(!wait_until_socket_peek(&mut sock, &rx, |_| true));
    let timeout = sock.read_timeout().expect("timeout");
    // SO_RCVTIMEO rounds a 50 ms value up by a few milliseconds. A deleted
    // `set_read_timeout` leaves `None`. Another cap is outside this range.
    assert!(
        timeout.is_some_and(|value| {
            value >= PEEK_WAIT && value < PEEK_WAIT + std::time::Duration::from_millis(20)
        }),
        "peek read timeout was {timeout:?}"
    );
}

#[test]
fn timeout_after_first_keeps_bytes_past_the_callers_buffer() {
    use std::io::Read;
    let mut reader = TimeoutAfterFirst {
        first: Some(b"abcdefghij".to_vec()),
        timeouts: 0,
        delivered: 0,
    };
    let mut buf = [0u8; 4];
    assert_eq!(reader.read(&mut buf).expect("first"), 4);
    assert_eq!(&buf, b"abcd");
    assert_eq!(reader.read(&mut buf).expect("second"), 4);
    assert_eq!(&buf, b"efgh");
    assert_eq!(reader.read(&mut buf).expect("tail"), 2);
    assert_eq!(&buf[..2], b"ij");
    assert_eq!(reader.delivered, 10);
    assert_eq!(reader.timeouts, 0);
    assert_eq!(
        reader.read(&mut buf).expect_err("stalled").kind(),
        std::io::ErrorKind::TimedOut
    );
    assert_eq!(reader.timeouts, 1);
}

#[test]
#[should_panic(expected = "mock server thread did not exit")]
fn join_bounded_panics_when_the_worker_is_still_blocked() {
    let (abandon_tx, abandon_rx) = std::sync::mpsc::channel::<()>();
    let handle = std::thread::spawn(move || {
        let _ = abandon_rx.recv();
    });
    let _abandon = abandon_tx;
    join_bounded(handle, std::time::Duration::ZERO);
}

#[test]
#[should_panic(expected = "worker blew up")]
fn join_bounded_propagates_a_worker_panic() {
    let handle = std::thread::spawn(|| panic!("worker blew up"));
    join_bounded(handle, MOCK_JOIN_BOUND);
}

#[test]
#[should_panic(expected = "drain blew up")]
fn join_drains_propagates_a_drain_panic() {
    let handle = std::thread::spawn(|| panic!("drain blew up"));
    join_drains(vec![ResponseTail {
        handle,
        report: std::sync::Arc::new(DrainReport::new()),
    }]);
}

#[test]
fn mock_server_drop_signals_shutdown() {
    let (abandon_tx, abandon_rx) = std::sync::mpsc::channel();
    let saw = std::sync::Arc::new(std::sync::atomic::AtomicBool::new(false));
    let flag = std::sync::Arc::clone(&saw);
    let server = start_server(move |_listener, shutdown| loop {
        match shutdown.try_recv() {
            Ok(()) => {
                flag.store(true, std::sync::atomic::Ordering::SeqCst);
                return;
            }
            Err(std::sync::mpsc::TryRecvError::Disconnected) => return,
            Err(std::sync::mpsc::TryRecvError::Empty) => {}
        }
        match abandon_rx.try_recv() {
            Ok(()) | Err(std::sync::mpsc::TryRecvError::Disconnected) => return,
            Err(std::sync::mpsc::TryRecvError::Empty) => std::thread::yield_now(),
        }
    });
    drop(server);
    let signaled = saw.load(std::sync::atomic::Ordering::SeqCst);
    drop(abandon_tx);
    assert!(signaled, "drop did not signal shutdown");
}

#[test]
fn mock_server_drop_joins_a_worker_that_stays_blocked() {
    let started = std::time::Instant::now();
    let panicked = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
        let (park_tx, park_rx) = std::sync::mpsc::channel::<()>();
        let mut server = start_server(move |_listener, shutdown| {
            while !shutdown_requested(&shutdown) {
                std::thread::yield_now();
            }
            let _ = park_rx.recv();
        });
        server.join_bound = std::time::Duration::ZERO;
        std::mem::forget(park_tx);
        drop(server);
    }));
    let elapsed = started.elapsed();
    let text = panic_text(
        panicked
            .expect_err("drop returned while the worker stayed blocked")
            .as_ref(),
    );
    assert!(
        text.contains("within 0ns"),
        "join bound was not zero: {text}"
    );
    assert!(
        elapsed < std::time::Duration::from_secs(1),
        "drop join waited {elapsed:?}"
    );
}

#[test]
fn mock_server_drop_unblocks_a_blocked_accept() {
    let barrier = std::sync::Arc::new(std::sync::Barrier::new(2));
    let entered = std::sync::Arc::clone(&barrier);
    let mut server = start_server(move |listener, _shutdown| {
        entered.wait();
        let _ = listener.accept();
    });
    server.join_bound = MOCK_JOIN_BOUND;
    barrier.wait();
    drop(server);
}

struct ParkedJoin {
    handle: Option<std::thread::JoinHandle<()>>,
    ran: std::sync::Arc<std::sync::atomic::AtomicBool>,
    elapsed_ns: std::sync::Arc<std::sync::atomic::AtomicU64>,
}

impl Drop for ParkedJoin {
    fn drop(&mut self) {
        if let Some(handle) = self.handle.take() {
            let started = std::time::Instant::now();
            join_bounded(handle, std::time::Duration::ZERO);
            let elapsed = u64::try_from(started.elapsed().as_nanos()).unwrap_or(u64::MAX);
            self.elapsed_ns
                .store(elapsed.max(1), std::sync::atomic::Ordering::SeqCst);
            self.ran.store(true, std::sync::atomic::Ordering::SeqCst);
        }
    }
}

#[test]
fn join_timeout_during_unwind_keeps_the_original_panic() {
    reset_join_hits();
    let ran = std::sync::Arc::new(std::sync::atomic::AtomicBool::new(false));
    let elapsed_ns = std::sync::Arc::new(std::sync::atomic::AtomicU64::new(0));
    let flag = std::sync::Arc::clone(&ran);
    let elapsed_flag = std::sync::Arc::clone(&elapsed_ns);
    let started = std::time::Instant::now();
    let panicked = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
        let (park_tx, park_rx) = std::sync::mpsc::channel::<()>();
        let _parked = ParkedJoin {
            handle: Some(std::thread::spawn(move || {
                let _ = park_rx.recv();
            })),
            ran: flag,
            elapsed_ns: elapsed_flag,
        };
        std::mem::forget(park_tx);
        panic!("original failure");
    }));
    let text = panic_text(
        panicked
            .expect_err("the original panic was swallowed")
            .as_ref(),
    );
    assert!(text.contains("original failure"), "{text}");
    assert!(
        ran.load(std::sync::atomic::Ordering::SeqCst),
        "ParkedJoin::drop did not run"
    );
    assert_eq!(join_hits(), 1, "join_bounded did not run from drop");
    let waited =
        std::time::Duration::from_nanos(elapsed_ns.load(std::sync::atomic::Ordering::SeqCst));
    assert!(
        waited > std::time::Duration::ZERO,
        "join elapsed was not recorded"
    );
    assert!(
        waited < std::time::Duration::from_secs(1),
        "unwind join waited {waited:?}"
    );
    assert!(
        started.elapsed() < std::time::Duration::from_secs(1),
        "unwind join waited {:?}",
        started.elapsed()
    );
}

#[test]
fn accept_client_returns_none_when_shutdown_is_already_signaled() {
    let listener = std::net::TcpListener::bind("127.0.0.1:0").expect("bind");
    let addr = listener.local_addr().expect("addr");
    let (tx, rx) = std::sync::mpsc::channel();
    tx.send(()).expect("shutdown");
    let (done_tx, done_rx) = std::sync::mpsc::channel();
    let worker = std::thread::spawn(move || {
        let missed = accept_client(&listener, &rx).is_none();
        let _ = done_tx.send(missed);
    });
    match done_rx.recv_timeout(MOCK_READ_TIMEOUT) {
        Ok(true) => worker.join().expect("accept thread"),
        Ok(false) => panic!("shutdown before accept still returned a socket"),
        Err(_) => {
            let _ = std::net::TcpStream::connect_timeout(&addr, MOCK_READ_TIMEOUT);
            let _ = worker.join();
            panic!("accept_client ignored shutdown signaled before accept");
        }
    }
}

#[test]
fn accept_client_returns_none_when_shutdown_arrives_after_accept() {
    let listener = std::net::TcpListener::bind("127.0.0.1:0").expect("bind");
    let addr = listener.local_addr().expect("addr");
    let _client = std::net::TcpStream::connect(addr).expect("connect");
    let mut calls = 0u32;
    let sock = accept_if(&listener, || {
        calls += 1;
        calls > 1
    });
    assert!(
        sock.is_none(),
        "a shutdown after accept still returned the socket"
    );
    assert!(calls >= 2, "the post-accept check did not run");
}

#[test]
fn finish_response_drain_returns_when_the_peer_stays_silent() {
    let listener = std::net::TcpListener::bind("127.0.0.1:0").expect("bind");
    let addr = listener.local_addr().expect("addr");
    let client = std::net::TcpStream::connect(addr).expect("connect");
    let (sock, _) = listener.accept().expect("accept");
    let drain = finish_response(sock);
    let report = std::sync::Arc::clone(&drain.report);
    let (done_tx, done_rx) = std::sync::mpsc::channel();
    std::thread::spawn(move || {
        let _ = drain.handle.join();
        let _ = done_tx.send(());
    });
    done_rx
        .recv_timeout(MOCK_READ_TIMEOUT + std::time::Duration::from_secs(1))
        .expect("drain did not return while the peer stayed open");
    assert_drain_site(&report.sweep);
    assert_drain_site(&report.blocking);
    assert_drain_site(&report.tail);
    assert_eq!(
        report
            .blocking
            .reads
            .load(std::sync::atomic::Ordering::SeqCst),
        1,
        "a silent peer was not one blocking read"
    );
    assert_eq!(
        report
            .read_timeout_ms
            .load(std::sync::atomic::Ordering::SeqCst),
        2_000,
        "blocking drain did not use MOCK_READ_TIMEOUT"
    );
    drop(client);
}

fn assert_drain_site(site: &DrainSite) {
    assert_eq!(
        site.cap.load(std::sync::atomic::Ordering::SeqCst),
        DRAIN_READ_CAP
    );
    assert!(
        site.reads.load(std::sync::atomic::Ordering::SeqCst) >= 1,
        "finish_response did not read this drain"
    );
}

#[test]
fn finish_response_drain_stops_at_the_read_cap() {
    let listener = std::net::TcpListener::bind("127.0.0.1:0").expect("bind");
    let addr = listener.local_addr().expect("addr");
    let mut client = std::net::TcpStream::connect(addr).expect("connect");
    let (sock, _) = listener.accept().expect("accept");
    let buf = vec![b'x'; READ_CHUNK];
    std::io::Write::write_all(&mut client, &buf).expect("prime");
    let writer = std::thread::spawn(move || loop {
        if std::io::Write::write_all(&mut client, &buf).is_err() {
            break;
        }
    });
    let drain = finish_response(sock);
    let report = std::sync::Arc::clone(&drain.report);
    let (done_tx, done_rx) = std::sync::mpsc::channel();
    std::thread::spawn(move || {
        let _ = drain.handle.join();
        let _ = done_tx.send(());
    });
    done_rx
        .recv_timeout(MOCK_READ_TIMEOUT + std::time::Duration::from_secs(1))
        .expect("drain did not stop at the read cap");
    let reads = [
        report.sweep.reads.load(std::sync::atomic::Ordering::SeqCst),
        report
            .blocking
            .reads
            .load(std::sync::atomic::Ordering::SeqCst),
        report.tail.reads.load(std::sync::atomic::Ordering::SeqCst),
    ];
    assert!(
        reads.contains(&DRAIN_READ_CAP),
        "no drain site stopped at {DRAIN_READ_CAP}: {reads:?}"
    );
    assert_drain_site(&report.sweep);
    assert_drain_site(&report.blocking);
    assert_drain_site(&report.tail);
    writer.join().expect("writer");
}

#[test]
fn unread_byte_restores_blocking_reads() {
    let listener = std::net::TcpListener::bind("127.0.0.1:0").expect("bind");
    let addr = listener.local_addr().expect("addr");
    let _client = std::net::TcpStream::connect(addr).expect("connect");
    let (mut sock, _) = listener.accept().expect("accept");
    assert!(!unread_byte(&mut sock), "an empty socket reported a byte");
    sock.set_read_timeout(Some(std::time::Duration::from_millis(200)))
        .expect("timeout");
    let started = std::time::Instant::now();
    let mut buf = [0u8; 1];
    let err = std::io::Read::read(&mut sock, &mut buf).expect_err("empty read");
    // Linux reports a timed-out blocking read as `WouldBlock`. A socket left
    // nonblocking returns that kind immediately, so the wait is the pin.
    assert!(
        matches!(
            err.kind(),
            std::io::ErrorKind::WouldBlock | std::io::ErrorKind::TimedOut
        ),
        "{err}"
    );
    assert!(
        started.elapsed() >= std::time::Duration::from_millis(100),
        "the read returned in {:?} while the socket was still nonblocking",
        started.elapsed()
    );
}

#[test]
fn declared_body_answers_a_second_connection() {
    let server = serve_declared_body("HTTP/1.1 200 OK");
    let header = b"HTTP/1.1 200 OK\r\nContent-Length: 64\r\nConnection: close\r\n\r\n";
    for _ in 0..2 {
        let mut client = std::net::TcpStream::connect(server.addr()).expect("connect");
        use std::io::Write;
        client.write_all(EMPTY_POST).expect("request");
        assert_eq!(read_exact_n(&mut client, header.len()), header);
    }
    drop(server);
}

fn panic_text(payload: &(dyn std::any::Any + Send)) -> String {
    if let Some(msg) = payload.downcast_ref::<String>() {
        return msg.clone();
    }
    if let Some(msg) = payload.downcast_ref::<&str>() {
        return (*msg).to_string();
    }
    "non-string panic".to_string()
}

#[test]
#[should_panic(expected = "hang still running")]
fn wait_for_exit_panics_when_the_deadline_is_already_past() {
    let mut child = ReapedChild::spawn(&mut hang_command());
    wait_for_exit(&mut child, std::time::Duration::ZERO, "hang");
}

#[test]
fn wait_for_exit_reaps_the_child_when_the_deadline_is_already_past() {
    let mut child = ReapedChild::spawn(&mut hang_command());
    let pid = child.child.as_ref().expect("child").id();
    let panicked = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
        wait_for_exit(&mut child, std::time::Duration::ZERO, "hang");
    }));
    let text = panic_text(panicked.expect_err("deadline was not a failure").as_ref());
    assert!(text.contains("hang still running"), "{text}");
    assert!(!process_alive(pid), "deadline arm left the child running");
}

#[test]
fn deadline_miss_stays_on_its_invocation() {
    let started = std::time::Instant::now();
    let long = std::time::Duration::from_secs(30);
    let miss = DeadlineMiss::new();
    assert!(!miss.past(started, long));
    miss.note(std::time::Duration::from_secs(4));
    assert!(miss.past(started, long));
    let other = DeadlineMiss::new();
    assert!(
        !other.past(started, long),
        "a miss was visible on a new invocation"
    );
    let zero = DeadlineMiss::new();
    zero.note(std::time::Duration::ZERO);
    assert!(!zero.already());
    assert!(!zero.past(started, long));
}

#[test]
fn wait_for_exit_stops_when_its_miss_is_already_set() {
    let miss = DeadlineMiss::new();
    miss.note(std::time::Duration::from_secs(4));
    // Spawn stays outside the timed window. `Command::spawn` cost follows
    // machine load; on macos-latest the full suite measured 271–368 ms for
    // this test even though the already-set miss stopped the wait before the
    // 300 ms limit. The 150 ms bound is the wait, not the spawn.
    let mut child = ReapedChild::spawn(&mut hang_command());
    let started = std::time::Instant::now();
    let panicked = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
        wait_for_exit_sharing(
            &mut child,
            &miss,
            std::time::Duration::from_millis(300),
            "sleep",
        );
    }));
    let elapsed = started.elapsed();
    let text = panic_text(
        panicked
            .expect_err("a recorded miss did not stop the wait")
            .as_ref(),
    );
    assert!(text.contains("sleep still running after 300ms"), "{text}");
    assert_eq!(
        child.waits, 1,
        "an already-set miss polled try_wait {} times",
        child.waits
    );
    assert!(
        elapsed < std::time::Duration::from_millis(150),
        "the shared miss waited {elapsed:?}"
    );
    let fresh = DeadlineMiss::new();
    assert!(!fresh.past(
        std::time::Instant::now(),
        std::time::Duration::from_secs(30)
    ));
    let out = ollama_chat_probe("complete");
    assert!(
        !out.status.success(),
        "a prior miss failed the closed-port probe"
    );
}

#[test]
fn wait_for_exit_zero_limit_does_not_mark_its_miss() {
    let miss = DeadlineMiss::new();
    let mut child = ReapedChild::spawn(&mut hang_command());
    let panicked = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
        wait_for_exit_sharing(&mut child, &miss, std::time::Duration::ZERO, "hang");
    }));
    let text = panic_text(panicked.expect_err("zero limit did not fail").as_ref());
    assert!(text.contains("hang still running"), "{text}");
    assert!(!miss.already(), "a zero limit marked the miss");
    assert!(!miss.past(
        std::time::Instant::now(),
        std::time::Duration::from_secs(30)
    ));
}

#[test]
fn dropping_a_live_child_kills_and_reaps_it() {
    let wrapped = ReapedChild::spawn(&mut hang_command());
    let pid = wrapped.child.as_ref().expect("child").id();
    assert!(process_alive(pid), "hang child was not alive");
    drop(wrapped);
    assert!(!process_alive(pid), "drop left the child running");
}

#[test]
fn kill_and_reap_kills_a_live_child() {
    let mut wrapped = ReapedChild::spawn(&mut hang_command());
    let pid = wrapped.child.as_ref().expect("child").id();
    assert!(process_alive(pid), "hang child was not alive");
    wrapped.kill_and_reap();
    assert!(!process_alive(pid), "kill_and_reap left the child running");
}

#[test]
fn serve_no_headers_answers_404_only_for_the_fallback() {
    let request = EMPTY_POST;
    let (tx, rx) = std::sync::mpsc::channel();
    let server = serve_no_headers_watched(true, Some(tx));
    let mut first = std::net::TcpStream::connect(server.addr()).expect("connect");
    use std::io::Write;
    first.write_all(request).expect("first request");
    assert_eq!(
        rx.recv_timeout(MOCK_READ_TIMEOUT).expect("first phase"),
        PHASE_NOT_FOUND
    );
    assert_eq!(
        read_exact_n(&mut first, NOT_FOUND_RESPONSE.len()),
        NOT_FOUND_RESPONSE
    );
    let mut second = std::net::TcpStream::connect(server.addr()).expect("second");
    second.write_all(request).expect("second request");
    assert_eq!(
        rx.recv_timeout(MOCK_READ_TIMEOUT).expect("second phase"),
        PHASE_WITHHOLD
    );
    assert!(
        queued_bytes(&mut second).is_empty(),
        "the withheld request got a status line"
    );
    drop(first);
    drop(second);
    drop(server);

    let (tx, rx) = std::sync::mpsc::channel();
    let server = serve_no_headers_watched(false, Some(tx));
    let mut client = std::net::TcpStream::connect(server.addr()).expect("connect");
    client.write_all(request).expect("request");
    assert_eq!(
        rx.recv_timeout(MOCK_READ_TIMEOUT).expect("phase"),
        PHASE_WITHHOLD
    );
    assert!(
        queued_bytes(&mut client).is_empty(),
        "a non-fallback request was answered"
    );
    drop(client);
    drop(server);
}

#[test]
fn serve_withheld_body_keeps_the_status_line_for_the_generate_fallback() {
    let status_line = "HTTP/1.1 500 Internal Server Error";
    let header = format!("{status_line}\r\nContent-Length: 64\r\nConnection: close\r\n\r\n");
    let (tx, rx) = std::sync::mpsc::channel();
    let server = serve_withheld_body_watched(status_line, true, Some(tx));
    let mut first = std::net::TcpStream::connect(server.addr()).expect("connect");
    use std::io::Write;
    first.write_all(EMPTY_POST).expect("first request");
    assert_eq!(
        rx.recv_timeout(MOCK_READ_TIMEOUT).expect("first phase"),
        PHASE_NOT_FOUND
    );
    assert_eq!(
        read_exact_n(&mut first, NOT_FOUND_RESPONSE.len()),
        NOT_FOUND_RESPONSE
    );
    let mut second = std::net::TcpStream::connect(server.addr()).expect("second");
    second.write_all(EMPTY_POST).expect("second request");
    assert_eq!(
        rx.recv_timeout(MOCK_READ_TIMEOUT).expect("second phase"),
        PHASE_STATUS
    );
    assert_eq!(read_exact_n(&mut second, header.len()), header.as_bytes());
    drop(first);
    drop(second);
    drop(server);

    let (tx, rx) = std::sync::mpsc::channel();
    let server = serve_withheld_body_watched(status_line, false, Some(tx));
    let mut client = std::net::TcpStream::connect(server.addr()).expect("connect");
    client.write_all(EMPTY_POST).expect("request");
    assert_eq!(
        rx.recv_timeout(MOCK_READ_TIMEOUT).expect("phase"),
        PHASE_STATUS
    );
    assert_eq!(read_exact_n(&mut client, header.len()), header.as_bytes());
    drop(client);
    drop(server);
}

fn command_args(cmd: &std::process::Command) -> Vec<std::ffi::OsString> {
    cmd.get_args().map(|arg| arg.to_os_string()).collect()
}

fn assert_spec(specs: &[(&str, &[&str])], row: usize, program: &str, args: &[&str]) {
    assert_eq!(specs[row].0, program);
    assert_eq!(specs[row].1, args);
}

#[test]
fn probe_constants_match_their_values() {
    assert_eq!(WAIT_OR_STOP_POLLS, 750);
    assert_eq!(READ_ONCE_INTERRUPT_CAP, 8);
    assert_eq!(CHUNK_GAP, std::time::Duration::from_millis(50));
    assert_eq!(PEEK_WAIT, std::time::Duration::from_millis(50));
    assert_eq!(READ_CHUNK, 1024);
    assert_eq!(DRAIN_READ_CAP, 8192);
    assert_eq!(MOCK_READ_TIMEOUT, std::time::Duration::from_secs(2));
    assert_eq!(MOCK_JOIN_BOUND, std::time::Duration::from_secs(6));
    assert_eq!(WAIT_POLL, std::time::Duration::from_millis(20));
    assert_eq!(HEADER_READ_CAP, 8193);
    assert_eq!(PEEK_SPIN_CAP, 128);
    assert_eq!(QUEUED_TURN_CAP, 64);
    assert_spec(HANG_SPECS, 0, "sleep", &["5"]);
    assert_spec(HANG_SPECS, 1, "ping", &["-n", "6", "127.0.0.1"]);
    assert_spec(STOP_SPECS, 0, "kill", &["-9"]);
    assert_spec(STOP_SPECS, 1, "taskkill", &["/F", "/PID"]);
    assert_spec(
        STDERR_FLOOD_SPECS,
        0,
        "sh",
        &["-c", "dd if=/dev/zero bs=1024 count=128 status=none >&2"],
    );
    assert_spec(
        STDERR_FLOOD_SPECS,
        1,
        "powershell.exe",
        &[
            "-NoProfile",
            "-Command",
            "$b = New-Object byte[] 131072; [Console]::OpenStandardError().Write($b, 0, $b.Length)",
        ],
    );
    let hang = hang_command();
    let stop = stop_command(7);
    let flood = stderr_flood_command();
    let index = if cfg!(windows) { 1 } else { 0 };
    assert_eq!(hang.get_program(), HANG_SPECS[index].0);
    assert_eq!(
        command_args(&hang),
        command_args(&command_from_spec(HANG_SPECS, None))
    );
    let mut expected_stop = command_from_spec(STOP_SPECS, Some("7"));
    assert_eq!(stop.get_program(), STOP_SPECS[index].0);
    assert_eq!(command_args(&stop), command_args(&mut expected_stop));
    assert_eq!(flood.get_program(), STDERR_FLOOD_SPECS[index].0);
    assert_eq!(
        command_args(&flood),
        command_args(&command_from_spec(STDERR_FLOOD_SPECS, None))
    );
}

#[test]
fn hang_command_exits_within_six_seconds() {
    let mut child = ReapedChild::spawn(&mut hang_command());
    #[cfg(target_os = "linux")]
    {
        let pid = child.child.as_ref().expect("child").id();
        let stdout = std::fs::read_link(format!("/proc/{pid}/fd/1")).expect("stdout fd");
        let stderr = std::fs::read_link(format!("/proc/{pid}/fd/2")).expect("stderr fd");
        assert_eq!(stdout, std::path::Path::new("/dev/null"));
        assert_eq!(stderr, std::path::Path::new("/dev/null"));
    }
    let status = wait_for_exit(&mut child, std::time::Duration::from_secs(6), "hang");
    assert!(status.success(), "hang command failed: {status}");
}

#[test]
fn wait_for_exit_polls_at_most_ten_times_in_100ms() {
    let mut child = ReapedChild::spawn(&mut hang_command());
    let panicked = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
        wait_for_exit(&mut child, std::time::Duration::from_millis(100), "poll");
    }));
    assert!(panicked.is_err(), "a 100ms wait on a live child returned");
    assert!(child.waits >= 2, "try_wait ran {} times", child.waits);
    assert!(
        child.waits <= 10,
        "try_wait ran {} times in 100ms",
        child.waits
    );
}

#[test]
fn drain_capped_reads_the_cap_on_every_site() {
    let report = DrainReport::new();
    for site in [&report.sweep, &report.blocking, &report.tail] {
        let mut reader = CountingReader { hits: 0 };
        let reads = drain_capped(&mut reader, site);
        assert_eq!(reads, 8192);
        assert_eq!(reader.hits, 8192);
        assert_eq!(site.cap.load(std::sync::atomic::Ordering::SeqCst), 8192);
        assert_eq!(site.reads.load(std::sync::atomic::Ordering::SeqCst), 8192);
    }
}

#[test]
fn finish_response_sweep_reads_each_queued_chunk() {
    let listener = std::net::TcpListener::bind("127.0.0.1:0").expect("bind");
    let addr = listener.local_addr().expect("addr");
    let mut client = std::net::TcpStream::connect(addr).expect("connect");
    client.set_nodelay(true).expect("nodelay");
    let (sock, _) = listener.accept().expect("accept");
    let payload = vec![b'z'; READ_CHUNK * 3];
    std::io::Write::write_all(&mut client, &payload).expect("write");
    std::io::Write::flush(&mut client).expect("flush");
    sock.set_read_timeout(Some(MOCK_READ_TIMEOUT))
        .expect("timeout");
    let mut buf = vec![0u8; payload.len()];
    let deadline = std::time::Instant::now() + MOCK_READ_TIMEOUT;
    loop {
        match sock.peek(&mut buf) {
            Ok(n) if n >= payload.len() => break,
            _ if std::time::Instant::now() < deadline => {
                std::thread::sleep(std::time::Duration::from_millis(10));
            }
            other => panic!("queued chunks were not visible: {other:?}"),
        }
    }
    let drain = finish_response(sock);
    assert_eq!(
        drain
            .report
            .sweep
            .cap
            .load(std::sync::atomic::Ordering::SeqCst),
        8192
    );
    assert!(
        drain
            .report
            .sweep
            .reads
            .load(std::sync::atomic::Ordering::SeqCst)
            >= 3,
        "sweep stopped after {} reads",
        drain
            .report
            .sweep
            .reads
            .load(std::sync::atomic::Ordering::SeqCst)
    );
    drop(client);
    drain.handle.join().expect("drain");
}

#[test]
#[should_panic(expected = "queued read made no progress")]
fn collect_queued_stops_a_spinning_interrupt() {
    let mut left = 5u32;
    let _ = collect_queued(|_| {
        if left > 0 {
            left -= 1;
            Err(std::io::Error::new(std::io::ErrorKind::Interrupted, "spin"))
        } else {
            Err(std::io::Error::new(std::io::ErrorKind::WouldBlock, "quiet"))
        }
    });
}

#[test]
fn read_exact_n_sets_the_read_timeout() {
    let listener = std::net::TcpListener::bind("127.0.0.1:0").expect("bind");
    let addr = listener.local_addr().expect("addr");
    let mut client = std::net::TcpStream::connect(addr).expect("connect");
    let (mut server, _) = listener.accept().expect("accept");
    std::io::Write::write_all(&mut client, b"ping").expect("write");
    assert_eq!(read_exact_n(&mut server, 4), b"ping");
    assert_eq!(
        server.read_timeout().expect("timeout"),
        Some(MOCK_READ_TIMEOUT)
    );
}

#[test]
fn queued_bytes_restores_blocking_reads() {
    let listener = std::net::TcpListener::bind("127.0.0.1:0").expect("bind");
    let addr = listener.local_addr().expect("addr");
    let _client = std::net::TcpStream::connect(addr).expect("connect");
    let (mut server, _) = listener.accept().expect("accept");
    assert!(queued_bytes(&mut server).is_empty());
    server
        .set_read_timeout(Some(std::time::Duration::from_millis(80)))
        .expect("timeout");
    let started = std::time::Instant::now();
    let mut buf = [0u8; 1];
    let err = std::io::Read::read(&mut server, &mut buf).expect_err("empty");
    assert!(
        matches!(
            err.kind(),
            std::io::ErrorKind::WouldBlock | std::io::ErrorKind::TimedOut
        ),
        "{err}"
    );
    assert!(
        started.elapsed() >= std::time::Duration::from_millis(40),
        "blocking was not restored; the read returned in {:?}",
        started.elapsed()
    );
}

fn post_body(addr: std::net::SocketAddr) -> std::net::TcpStream {
    let mut client = std::net::TcpStream::connect(addr).expect("connect");
    let body = b"hello-body";
    let header = format!(
        "POST /api/chat HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: {}\r\n\r\n",
        body.len()
    );
    use std::io::Write;
    client.write_all(header.as_bytes()).expect("headers");
    client.write_all(body).expect("body");
    client.flush().expect("flush");
    client
}

fn wait_counter(counter: &std::sync::atomic::AtomicUsize) {
    let started = std::time::Instant::now();
    while counter.load(std::sync::atomic::Ordering::SeqCst) == 0 {
        if started.elapsed() > MOCK_READ_TIMEOUT {
            panic!("request drain did not run");
        }
        std::thread::yield_now();
    }
    assert_eq!(counter.load(std::sync::atomic::Ordering::SeqCst), 1);
}

fn wait_bit(pins: &std::sync::atomic::AtomicU64, bit: u64) {
    let started = std::time::Instant::now();
    while pins.load(std::sync::atomic::Ordering::SeqCst) & bit == 0 {
        if started.elapsed() > MOCK_JOIN_BOUND {
            panic!("pin {bit:#x} was not set");
        }
        std::thread::yield_now();
    }
}

fn read_to_fin(sock: &mut std::net::TcpStream) -> Vec<u8> {
    use std::io::Read;
    sock.set_read_timeout(Some(MOCK_READ_TIMEOUT))
        .expect("timeout");
    let mut got = Vec::new();
    let mut buf = [0u8; 2048];
    loop {
        match sock.read(&mut buf) {
            Ok(0) => break,
            Ok(n) => got.extend_from_slice(&buf[..n]),
            Err(err)
                if err.kind() == std::io::ErrorKind::TimedOut
                    || err.kind() == std::io::ErrorKind::WouldBlock =>
            {
                break;
            }
            Err(err) => panic!("response ended with {err}"),
        }
    }
    got
}

fn wait_parked(server: &MockServer) {
    server
        .parked
        .as_ref()
        .expect("park channel")
        .recv_timeout(MOCK_JOIN_BOUND)
        .expect("listener did not stay up");
}

#[test]
fn note_drained_sets_the_flag_only_after_the_request_is_gone() {
    let listener = std::net::TcpListener::bind("127.0.0.1:0").expect("bind");
    let addr = listener.local_addr().expect("addr");
    let mut client = std::net::TcpStream::connect(addr).expect("connect");
    use std::io::Write;
    client.write_all(EMPTY_POST).expect("request");
    client.flush().expect("flush");
    let (mut sock, _) = listener.accept().expect("accept");
    let flag = std::sync::atomic::AtomicUsize::new(0);
    note_drained(&flag, &mut sock);
    assert_eq!(
        flag.load(std::sync::atomic::Ordering::SeqCst),
        1,
        "a finished request did not set the drain flag"
    );
    assert!(
        !unread_byte(&mut sock),
        "the flag was set while request bytes were still queued"
    );
    drop(client);
}

#[test]
fn note_drained_stays_clear_when_bytes_follow_content_length() {
    // Bytes past `Content-Length` that fit in the header read are dropped
    // with that buffer. A tail longer than `READ_CHUNK` stays in the socket.
    // `still_queued` must leave the flag at 0. Forcing it false sets the flag.
    let listener = std::net::TcpListener::bind("127.0.0.1:0").expect("bind");
    let addr = listener.local_addr().expect("addr");
    let mut client = std::net::TcpStream::connect(addr).expect("connect");
    let mut request = EMPTY_POST.to_vec();
    request.extend(std::iter::repeat_n(b'x', READ_CHUNK));
    assert!(
        request.len() > READ_CHUNK,
        "the tail fits in the header read"
    );
    use std::io::Write;
    client.write_all(&request).expect("request");
    client.flush().expect("flush");
    let (mut sock, _) = listener.accept().expect("accept");
    let flag = std::sync::atomic::AtomicUsize::new(0);
    note_drained(&flag, &mut sock);
    assert_eq!(
        flag.load(std::sync::atomic::Ordering::SeqCst),
        0,
        "trailing bytes after Content-Length set the drain flag"
    );
    assert!(
        unread_byte(&mut sock),
        "the tail after Content-Length was not still queued"
    );
    drop(client);
}

#[test]
fn mocked_requests_are_drained_before_the_reply() {
    let readable = serve_readable_error("nope");
    let mut client = post_body(readable.addr());
    wait_counter(&readable.request_reads);
    let body = read_to_fin(&mut client);
    assert!(
        body.windows(4).any(|window| window == b"nope"),
        "readable error body missing: {}",
        String::from_utf8_lossy(&body)
    );
    assert!(
        !String::from_utf8_lossy(&body).contains("hello-body"),
        "the request body was written back"
    );
    drop(client);
    wait_parked(&readable);
    second_connection_stays_unread(readable.addr());
    wait_bit(&readable.pins, PIN_READABLE_JOIN);
    drop(readable);

    for server in [
        serve_oversized_ok(),
        serve_empty_lines(),
        serve_512_token_reply(),
        serve_bad_utf8_line(),
        serve_good_line_then_bad_utf8(),
    ] {
        let mut client = post_body(server.addr());
        wait_counter(&server.request_reads);
        let reader = std::thread::spawn(move || read_to_fin(&mut client));
        wait_bit(&server.pins, PIN_WRITE_JOIN);
        wait_parked(&server);
        second_connection_stays_unread(server.addr());
        reader.join().expect("response");
        drop(server);
    }

    let late = serve_late_headers();
    let mut client = post_body(late.addr());
    wait_counter(&late.request_reads);
    let pins = std::sync::Arc::clone(&late.pins);
    let reader = std::thread::spawn(move || read_to_fin(&mut client));
    drop(late);
    let got = reader.join().expect("late response");
    assert!(
        got.windows(10).any(|window| window == b"late-token"),
        "late bytes missing: {}",
        String::from_utf8_lossy(&got)
    );
    wait_bit(&pins, PIN_LATE_HOLD);
    wait_bit(&pins, PIN_LATE_WRITE);
    wait_bit(&pins, PIN_LATE_JOIN);
}

#[test]
fn listeners_stay_up_for_a_second_connection() {
    let slow = serve_slow_chunks(1, Some(0));
    let mut client = post_body(slow.addr());
    client
        .set_read_timeout(Some(MOCK_READ_TIMEOUT))
        .expect("timeout");
    let mut buf = [0u8; 16];
    assert!(std::io::Read::read(&mut client, &mut buf).expect("headers") > 0);
    wait_parked(&slow);
    second_connection_stays_unread(slow.addr());
    drop(client);
    drop(slow);

    let body = serve_body(b"pong".to_vec());
    let mut client = post_body(body.addr());
    let got = read_to_fin(&mut client);
    assert!(got.windows(4).any(|window| window == b"pong"), "{got:?}");
    drop(client);
    wait_parked(&body);
    second_connection_stays_unread(body.addr());
    wait_bit(&body.pins, PIN_WRITE_JOIN);
    drop(body);
}

#[test]
fn mock_writes_and_joins_are_visible() {
    let slow = serve_slow_chunks(1, None);
    let mut client = post_body(slow.addr());
    let got = read_to_fin(&mut client);
    let text = String::from_utf8_lossy(&got);
    assert!(
        text.contains("\"done\":true"),
        "final chunk missing: {text}"
    );
    assert!(
        got.windows(5).any(|window| window == b"0\r\n\r\n"),
        "chunk terminator missing"
    );
    let _ = client.shutdown(std::net::Shutdown::Write);
    wait_bit(&slow.pins, PIN_SLOW_DONE_CHUNK);
    wait_bit(&slow.pins, PIN_SLOW_TERMINATOR);
    wait_bit(&slow.pins, PIN_SLOW_FINAL_JOIN);
    drop(client);
    drop(slow);

    let early = serve_slow_chunks(8, None);
    let mut client = post_body(early.addr());
    client
        .set_read_timeout(Some(MOCK_READ_TIMEOUT))
        .expect("timeout");
    let mut buf = [0u8; 128];
    let _ = std::io::Read::read(&mut client, &mut buf);
    let pins = std::sync::Arc::clone(&early.pins);
    drop(client);
    drop(early);
    wait_bit(&pins, PIN_SLOW_EARLY_JOIN);

    let headers = serve_no_headers_watched(true, None);
    let mut first = post_body(headers.addr());
    let got = read_to_fin(&mut first);
    assert_eq!(&got[..NOT_FOUND_RESPONSE.len()], NOT_FOUND_RESPONSE);
    let second = post_body(headers.addr());
    let pins = std::sync::Arc::clone(&headers.pins);
    drop(first);
    drop(second);
    drop(headers);
    wait_bit(&pins, PIN_NO_HEADERS_404);
    wait_bit(&pins, PIN_NO_HEADERS_HOLD);
    wait_bit(&pins, PIN_NO_HEADERS_JOIN);

    let declared = serve_declared_body("HTTP/1.1 200 OK");
    let mut client = post_body(declared.addr());
    let header = b"HTTP/1.1 200 OK\r\nContent-Length: 64\r\nConnection: close\r\n\r\n";
    assert_eq!(read_exact_n(&mut client, header.len()), header);
    let pins = std::sync::Arc::clone(&declared.pins);
    drop(client);
    drop(declared);
    wait_bit(&pins, PIN_DECLARED_LOOP);
    wait_bit(&pins, PIN_DECLARED_JOIN);

    let withheld = serve_withheld_body_watched("HTTP/1.1 500 Internal Server Error", true, None);
    let mut first = post_body(withheld.addr());
    let got = read_to_fin(&mut first);
    assert_eq!(&got[..NOT_FOUND_RESPONSE.len()], NOT_FOUND_RESPONSE);
    let mut second = post_body(withheld.addr());
    let status =
        b"HTTP/1.1 500 Internal Server Error\r\nContent-Length: 64\r\nConnection: close\r\n\r\n";
    assert_eq!(read_exact_n(&mut second, status.len()), status);
    let pins = std::sync::Arc::clone(&withheld.pins);
    drop(first);
    drop(second);
    drop(withheld);
    wait_bit(&pins, PIN_WITHHELD_404);
    wait_bit(&pins, PIN_WITHHELD_STATUS);
    wait_bit(&pins, PIN_WITHHELD_JOIN);
}
