"""Credential-free operational events and bounded local API latency samples."""
import atexit
from collections import deque
import json
import logging
import threading
import time

logger = logging.getLogger("runtime")
_lock = threading.Lock()
_samples = deque(maxlen=4096)
_event_buffer = deque(maxlen=4096)
_active = 0
_dispatcher = None
_last_summary_at = 0.0
_last_flush_at = 0.0
_summary_pending = False
_shutting_down = False
_flush_event = threading.Event()
_flusher_thread = None

FLUSH_BATCH_SIZE = 64
FLUSH_INTERVAL_SECONDS = 2.0


def attach_dispatcher(dispatcher):
    global _dispatcher
    _dispatcher = dispatcher


def _streams_open() -> bool:
    curr = logger
    while curr:
        for handler in curr.handlers:
            stream = getattr(handler, "stream", None)
            if stream is not None and getattr(stream, "closed", False):
                return False
        if not curr.propagate:
            break
        curr = curr.parent
    return True


def _emit_payload(payload: dict) -> None:
    if not _streams_open():
        return
    logger.info(json.dumps(payload, separators=(",", ":")))


def event(kind, **fields):
    _emit_payload({"event": kind, "at": time.time(), **fields})


def _flush_once() -> None:
    global _last_flush_at, _summary_pending
    with _lock:
        batch = list(_event_buffer)
        _event_buffer.clear()
        do_summary = _summary_pending
        _summary_pending = False
        _last_flush_at = time.monotonic()

    for payload in batch:
        _emit_payload(payload)

    if do_summary:
        import http_sync
        metrics = {"at": time.time(), **web_snapshot(), "sync": http_sync.snapshot()}
        _emit_payload({"event": "web_summary", **metrics})
        from storage import write_json_file
        from user_paths import DATA_DIR
        try:
            write_json_file(DATA_DIR / "runtime_web_snapshot.json", metrics, fsync=False)
        except OSError:
            logger.warning("Could not save Web metrics")


def _flusher_loop() -> None:
    while not _shutting_down:
        _flush_event.wait(timeout=FLUSH_INTERVAL_SECONDS)
        _flush_event.clear()
        if _shutting_down:
            break
        try:
            _flush_once()
        except Exception:
            logger.warning("Runtime metrics background flush failed", exc_info=True)


def _ensure_flusher() -> None:
    global _flusher_thread
    if _shutting_down:
        return
    if _flusher_thread is None or not _flusher_thread.is_alive():
        _flusher_thread = threading.Thread(
            target=_flusher_loop,
            name="runtime-metrics-flusher",
            daemon=True,
        )
        _flusher_thread.start()


def flush() -> None:
    """Synchronously flush all buffered runtime events and any pending summary."""
    _flush_once()


def _shutdown() -> None:
    global _shutting_down
    _shutting_down = True
    _flush_event.set()
    try:
        _flush_once()
    except Exception:
        pass


atexit.register(_shutdown)


def request_started():
    global _active
    with _lock:
        _active += 1


def request_finished(endpoint, method, status, duration):
    global _active, _last_summary_at, _summary_pending
    now_mono = time.monotonic()
    now_wall = time.time()
    should_signal = False
    with _lock:
        _active = max(0, _active - 1)
        _samples.append((now_mono, endpoint, duration))
        _event_buffer.append({
            "event": "web",
            "at": now_wall,
            "endpoint": endpoint,
            "method": method,
            "status": status,
            "duration_seconds": round(duration, 4),
        })
        if now_mono - _last_summary_at >= 60:
            _last_summary_at = now_mono
            _summary_pending = True
            should_signal = True
        elif len(_event_buffer) >= FLUSH_BATCH_SIZE or (now_mono - _last_flush_at) >= FLUSH_INTERVAL_SECONDS:
            should_signal = True
        if should_signal:
            _ensure_flusher()
    if should_signal:
        _flush_event.set()


def web_snapshot():
    now = time.monotonic()
    with _lock:
        samples = [duration for at, endpoint, duration in _samples if now - at <= 300
                   and not any(part in endpoint for part in ("login", "send_sms", "figure_code", "operation_status"))]
        samples.sort()
        result = {"active_requests": _active, "local_api_samples_5m": len(samples),
                "local_api_p95_seconds": round(samples[max(0, (95 * len(samples) + 99) // 100 - 1)], 4)
                if samples else None}
        result["alerts"] = ["local_api_p95_above_1_second"] if samples and result["local_api_p95_seconds"] > 1 else []
    if _dispatcher is not None:
        with _dispatcher.lock:
            result.update(waitress_queued=len(_dispatcher.queue), waitress_active=_dispatcher.active_count,
                          waitress_threads=len(_dispatcher.threads))
    return result
