"""
Saves cache.db rows on a short-lived thread, so the caller does not wait for the disk.

State is per interpreter. A run calls reopen() when it starts and flush() when it ends; after flush() a save is
written on the caller's own thread, so no new thread appears while the interpreter is being torn down.
No atexit and no shared connection: DatabaseCache.write_rows() opens its own.
"""
import threading
import time

from resources.lib.modules.globals import g

PENDING_MAX = 16 * 1024 * 1024  # a scrape result alone can be several MB
READS_MAX = 300
FLUSH_BUDGET = 3.0

_lock = threading.Lock()
_drain_lock = threading.RLock()
_wake = threading.Event()
_pending = {}  # id: (expires, value, checksum, generation, stamp, size)
_reads = set()
_saver = None
_store = None
_closed = False


def reopen():
    global _closed
    with _lock:
        _closed = False


def add(store, cache_id, row):
    global _store
    with _lock:
        _store = store
        _pending.pop(cache_id, None)
        _pending[cache_id] = row
        waiting = sum(waiting_row[5] for waiting_row in _pending.values())
    if not _start_saver() or waiting > PENDING_MAX:
        _drain(5.0)


def pending(cache_id, generation):
    """The row still waiting to be written, or None. A row made before Clear Cache does not count."""
    with _lock:
        row = _pending.get(cache_id)
    return row if row and row[3] == generation else None


def discard(cache_id):
    with _lock:
        _pending.pop(cache_id, None)


def clear():
    with _lock:
        _pending.clear()
        _reads.clear()


def marker(cache_id):
    return f"cache.read.{cache_id}"


def note_read(store, cache_id):
    """Count an item at most once a day per Kodi session, so most runs that only read write nothing"""
    global _store
    day = str(int(time.time() // 86400))
    key = marker(cache_id)
    if g.get_runtime_setting(key) == day:
        return
    g.set_runtime_setting(key, day)
    with _lock:
        _store = store
        if len(_reads) < READS_MAX:
            _reads.add(cache_id)


def _start_saver():
    global _saver
    with _lock:
        if _closed:
            return False
        if _saver is not None:
            return True
        saver = threading.Thread(target=_save_loop, name="seren-cache-save", daemon=False)
        try:
            saver.start()
        except RuntimeError:
            return False
        _saver = saver
        return True


def _save_loop():
    global _saver
    try:
        while True:
            _wake.wait(0.05)
            _drain(5.0)
            with _lock:  # the same lock add() uses: a row cannot be left behind
                if not _pending:
                    _saver = None
                    return
    except Exception as e:
        g.log(f"Cache background save stopped: {type(e).__name__}", "warning")
        with _lock:
            _saver = None


def _drain(busy):
    if not _drain_lock.acquire(timeout=max(busy, 0.05)):
        return
    try:
        with _lock:
            rows = list(_pending.items())
            store = _store
        if not rows:
            return
        try:
            store.write_rows(rows, busy)
        except Exception as e:  # never ids or data in the log
            g.log(f"Cache save failed for {len(rows)} item(s): {type(e).__name__}", "warning")
        with _lock:
            for cache_id, row in rows:
                if _pending.get(cache_id) is row:  # a newer save of the same id stays
                    del _pending[cache_id]
    finally:
        _drain_lock.release()


def flush(budget=FLUSH_BUDGET):
    """End of a run: write what is waiting and the read counts. Never raises."""
    global _closed
    try:
        with _lock:
            _closed = True
            saver = _saver
            if not (_pending or saver or _reads):
                return
        if g.abort_requested():
            budget = 1.5  # Kodi kills a script about 5 s after asking it to stop
        end = time.monotonic() + budget
        _wake.set()
        if saver:
            saver.join(budget)
        if _pending:
            _drain(max(end - time.monotonic(), 0.05))
        with _lock:
            reads = list(_reads)
            _reads.clear()
            store = _store
        if reads and store:
            store.write_reads(reads)
    except Exception as e:
        g.log(f"Cache flush failed: {type(e).__name__}", "warning")
    finally:
        _wake.clear()
