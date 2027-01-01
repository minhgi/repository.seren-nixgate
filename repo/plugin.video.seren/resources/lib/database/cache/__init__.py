import base64
import collections
import datetime
import os
import pickle
import sqlite3
import time
import types
from abc import ABCMeta
from abc import abstractmethod
from functools import reduce
from functools import wraps

import xbmc

from resources.lib.common import tools
from resources.lib.database import (
    PICKLE_TYPES,
    Database,
    _DB_GENERATION,
    _DB_GENERATION_LOCK,
    _evict_thread_connection,
)
from resources.lib.database.cache import write_behind
from resources.lib.modules.exceptions import UnsupportedCacheParamException
from resources.lib.modules.globals import g

# Size-based DB cap constants (ported from POV limit_metacache_database).
# do_cleanup() prunes oldest rows when seren_cache.db exceeds this threshold.
_CACHE_DB_MAX_SIZE_MB = 50
_CACHE_DB_MAX_ROWS = 10_000

# In-process MemCache index cap (window-property-backed - see MemCache class
# docstring). Backstop against unbounded growth over a long Kodi uptime, not
# the primary cleanup mechanism (that's MemCache.do_cleanup()'s 4-hourly expiry
# sweep, wired in via common/maintenance.py). use_cache()'s cache_str hashes
# call args into the key, so cardinality scales with distinct items queried,
# not with the number of @use_cache call sites - a single heavy session's
# metadata browsing can hold hundreds of still-valid (12h default TTL) entries
# the expiry sweep won't touch until they individually age out. Sized well
# above realistic single-session use so it only fires on pathological growth.
_MEM_CACHE_MAX_INDEX_ENTRIES = 2000
_MEM_CACHE_TRIM_TARGET = 1600

# Written at once and never preloaded: remembered releases cannot be fetched again
_AT_ONCE = ("seren.release_pin.", "seren.last_release.")
_SEEN_EPOCH = {}

schema = {
    "cache": {
        "columns": collections.OrderedDict(
            [
                ("id", ["TEXT", "PRIMARY KEY", "NOT NULL"]),
                ("expires", ["INTEGER", "NOT NULL"]),
                ("data", ["PICKLE"]),
                ("checksum", ["INTEGER"]),
            ]
        ),
        "table_constraints": ["UNIQUE(id)"],
        "default_seed": [],
    }
}


class CacheBase(metaclass=ABCMeta):
    """
    Base Class for handling cache calls
    """

    NOT_CACHED = "____NO_CACHED_OBJECT____"
    _exit = False

    def __init__(self):
        self.global_checksum = None
        self.cache_prefix = "cache"

    def _create_key(self, value):
        return f"{self.cache_prefix}.{value}"

    @staticmethod
    def _get_timestamp(timedelta=None):
        """
        Get the current timestamp, optionally offsetting with a provided timedelta

        :param timedelta: The time delta to apply
        :type timedelta: datetime.timedelta
        :return: The timestamp, offet by the time delta if provided
        :rtype: float
        """
        time_stamp = time.time()
        if timedelta:
            time_stamp = time_stamp + timedelta.total_seconds()
        return time_stamp

    def _get_checksum(self, checksum):
        if not checksum and not self.global_checksum:
            return None
        if self.global_checksum:
            checksum = f"{self.global_checksum}-{checksum}"
        else:
            checksum = str(checksum)
        return reduce(lambda x, y: x + y, map(ord, checksum))

    @abstractmethod
    def get(self, cache_id, checksum=None):
        """
        Method for fetching values from cache locations
        :param cache_id: ID of cache item to fetch
        :type cache_id: str
        :param checksum: Optional checksum to compare against
        :type checksum: str,int
        :return: Value of cache object if valid and not expired
                 CacheBase.NOT_CACHED if invalid or expired
        :rtype: Any
        """

    @abstractmethod
    def set(self, cache_id, data, checksum=None, expiration=None):
        """
        Stores new value in cache location
        :param cache_id: ID of cache to create
        :type cache_id: str
        :param data: value to store in cache
        :type data: Any
        :param checksum: Optional checksum to apply to item
        :type checksum: str,int
        :param expiration: Expiration of cache value in seconds since epoch
        :type expiration: int
        :return: None
        :rtype:
        """

    @abstractmethod
    def do_cleanup(self):
        """
        Process cleaning up expired values from cache locations
        :return:
        :rtype:
        """

    @abstractmethod
    def clear_all(self):
        """
        Drop all values in cache locations
        :return:
        :rtype:
        """

    def close(self):
        """
        Close connections to cache location
        :return:
        :rtype:
        """
        self._exit = True


def _text(checksum):
    return "" if checksum is None else str(checksum)


def _float(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _is_damage(exc):
    if not isinstance(exc, sqlite3.DatabaseError):
        return False
    code = getattr(exc, "sqlite_errorcode", None)  # Python 3.11+
    if code is not None:
        return code & 0xFF in (11, 26)  # SQLITE_CORRUPT, SQLITE_NOTADB
    text = str(exc).lower()
    return type(exc) is sqlite3.DatabaseError and ("malformed" in text or "not a database" in text)


class Cache(CacheBase):
    """
    Ease of use class to handle storing and retrieving from both mem and disk cache
    """

    def __init__(self):
        super().__init__()
        self.enable_mem_cache = True
        self._mem_cache = MemCache()
        self._db_cache = DatabaseCache(
            g.CACHE_DB_PATH, schema, rebuild_callback=self._mem_cache.do_cleanup, mem=self._mem_cache
        )
        self._auto_clean_interval = datetime.timedelta(hours=4)

    def set_auto_clean_interval(self, interval):
        """
        Sets the auto clean interval to 4 hours if not interval is provided else set it to the interval provided
        :param interval: Timedelta hours to set for interval
        :type interval: datetime.timedelta
        :return:
        :rtype:
        """
        self._auto_clean_interval = interval or datetime.timedelta(hours=4)

    def get(self, cache_id, checksum=None):
        checksum = self._get_checksum(checksum)
        generation = self._mem_cache.generation()  # before the disk read: Clear Cache in between must win
        if self.enable_mem_cache:
            result = self._mem_cache.get(cache_id, checksum, generation)
            if result != self.NOT_CACHED:
                write_behind.note_read(self._db_cache, cache_id)
                return result

        if row := write_behind.pending(cache_id, generation):
            expires, value, stored = row[:3]
            if expires <= self._get_timestamp() or not (stored is None or stored == checksum):
                return self.NOT_CACHED  # the waiting save replaces whatever is on disk
            return pickle.loads(value) if isinstance(value, bytes) else value

        found = self._db_cache.get_row(cache_id, checksum)
        if found is None:
            return self.NOT_CACHED
        data, expires = found
        if self.enable_mem_cache:
            record = self._mem_cache.peek(cache_id)
            if record is None or record[3] != _text(checksum):
                blob = pickle.dumps(data, protocol=pickle.HIGHEST_PROTOCOL)
                self._mem_cache.put(cache_id, blob, checksum, expires, generation)
        write_behind.note_read(self._db_cache, cache_id)
        return data

    def set(self, cache_id, data, checksum=None, expiration=None):

        if expiration is None:
            expiration = datetime.timedelta(hours=24)

        checksum = self._get_checksum(checksum)
        if self._exit:
            return
        expires = self._get_timestamp(expiration)
        stamp = time.time()
        generation = self._mem_cache.generation()
        # Serialised once, here: the caller may change the object afterwards
        blob = pickle.dumps(data, protocol=pickle.HIGHEST_PROTOCOL)
        if self.enable_mem_cache:
            self._mem_cache.put(cache_id, blob, checksum, expires, generation, stamp)

        pickled = data.__class__.__name__ in PICKLE_TYPES
        value = blob if pickled else data
        if not cache_id.startswith(_AT_ONCE) and (pickled or data is None or isinstance(data, (str, int, float))):
            write_behind.add(self._db_cache, cache_id, (expires, value, checksum, generation, stamp, len(blob)))
        else:
            write_behind.discard(cache_id)
            self._db_cache.set_row(cache_id, expires, value, checksum)

    def preload(self, max_items=100, max_bytes=1048576, max_seconds=1.0):
        """Put the most read items in memory, so the first screens after a start do not go to disk"""
        try:
            started = time.monotonic()
            generation = self._mem_cache.generation()
            added, size = {}, 0
            for cache_id, expires, data, checksum in self._db_cache.popular(max_items):
                if g.abort_requested() or time.monotonic() - started > max_seconds:
                    break
                blob = data if isinstance(data, bytes) else pickle.dumps(data, protocol=pickle.HIGHEST_PROTOCOL)
                if size + len(blob) > max_bytes:
                    break
                if self._mem_cache.generation() != generation:
                    return
                if self._mem_cache.peek(cache_id) is not None:
                    continue
                self._mem_cache.put(cache_id, blob, checksum, expires, generation, index=added)
                size += len(blob)
            self._mem_cache.add_to_index(added)
            self._db_cache.age_reads()
            g.log(
                f"Cache preload: {len(added)} items, {size // 1024} KB in {(time.monotonic() - started) * 1000:.0f} ms",
                "info",
            )
        except Exception as e:
            g.log(f"Cache preload failed: {type(e).__name__}", "warning")

    def check_damage(self):
        self._db_cache.check_damage()

    def _cleanup_required_check(self, lastexecuted, cur_timestamp):
        return lastexecuted == 0 or lastexecuted + self._auto_clean_interval.total_seconds() <= cur_timestamp

    def check_cleanup(self):
        """
        Check if a cleanup should be run according to auto_clean_interval and process if required
        :return:
        :rtype:
        """
        cur_timestamp = CacheBase._get_timestamp()
        lastexecuted = g.get_float_runtime_setting(self._create_key("clean.lastexecuted"))
        if self._cleanup_required_check(lastexecuted, cur_timestamp):
            self.do_cleanup()

    def do_cleanup(self):
        if self._exit or g.abort_requested():
            return
        if g.get_bool_runtime_setting(self._create_key("clean.busy")):
            return
        g.set_runtime_setting(self._create_key("clean.busy"), True)
        try:
            self._db_cache.do_cleanup()
            self._mem_cache.do_cleanup()
            g.set_runtime_setting(self._create_key("clean.lastexecuted"), CacheBase._get_timestamp())
        finally:
            g.clear_runtime_setting(self._create_key("clean.busy"))

    def clear_all(self):
        self._mem_cache.new_generation()  # first: a save waiting for the write lock then drops itself
        write_behind.clear()
        self._db_cache.clear_all()
        self._mem_cache.clear_all()

    def __del__(self):
        if not self._exit:
            self.close()


class DatabaseCache(Database, CacheBase):
    """
    Handles disk stored caching
    """

    def __init__(self, db_file, database_layout, rebuild_callback=None, mem=None):
        self.rebuild_callback = rebuild_callback
        self._mem = mem
        self.cache_table_name = next(iter(database_layout))  # before super(): it may rebuild the file
        super().__init__(db_file, database_layout)
        CacheBase.__init__(self)

    def rebuild_database(self):
        try:
            super().rebuild_database()
        except sqlite3.DatabaseError as e:
            if not _is_damage(e):
                raise
            self._repair(salvage=False)  # this is a clear, nothing is carried over
        if callable(self.rebuild_callback):
            self.rebuild_callback()

    # region damage

    def _disk_off(self):
        return time.time() - _float(g.get_runtime_setting("cache.db.off")) < 600

    def _switch_off(self):
        g.set_runtime_setting("cache.db.off", time.time())
        g.log("Cache DB cannot be used right now, caching in memory only", "warning")

    def _check_epoch(self):
        """Another interpreter replaced the file: drop the connections this one holds"""
        epoch = g.get_runtime_setting("cache.db.epoch")
        if epoch and _SEEN_EPOCH.get(self._db_file) != epoch:
            _SEEN_EPOCH[self._db_file] = epoch
            with _DB_GENERATION_LOCK:
                _DB_GENERATION[self._db_file] = _DB_GENERATION.get(self._db_file, 0) + 1

    def _guarded(self, call):
        """call(), repairing the file once if it turns out damaged; None when the disk cache cannot be used"""
        if self._disk_off():
            return None
        self._check_epoch()
        try:
            return call()
        except sqlite3.DatabaseError as e:
            recovered = self._recover(e)
            if recovered is None:
                raise
            return call() if recovered else None

    def _recover(self, exc):
        """True: try again. False: damaged and not repaired. None: not a damage problem."""
        if str(exc).endswith("no such table: cache"):
            connection = sqlite3.connect(self._db_file, timeout=5, isolation_level=None)
            try:
                self._create_tables(connection)
            finally:
                connection.close()
            return True
        if _is_damage(exc):
            return self._repair()
        return None

    def _state(self):
        connection = None
        try:
            connection = sqlite3.connect(self._db_file, timeout=1, isolation_level=None)
            return "ok" if connection.execute("PRAGMA quick_check(1)").fetchone()[0] == "ok" else "damaged"
        except sqlite3.DatabaseError as e:
            return "damaged" if _is_damage(e) else "busy"
        finally:
            if connection:
                connection.close()

    @staticmethod
    def _take_lock(path):
        end = time.monotonic() + 3
        while True:
            try:
                os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
                return True
            except OSError:
                try:
                    if time.time() - os.path.getmtime(path) > 60:
                        os.remove(path)
                        continue
                except OSError:
                    pass
                if time.monotonic() > end:
                    return False
                time.sleep(0.05)

    @staticmethod
    def _remove_files(path):
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(path + suffix)
            except OSError:
                pass

    def _move_aside(self, aside):
        try:
            os.replace(self._db_file, aside)
        except FileNotFoundError:
            return True
        except OSError:
            return False  # another interpreter holds it (Windows)
        try:
            os.replace(self._db_file + "-wal", aside + "-wal")
        except FileNotFoundError:
            pass
        except OSError:
            os.replace(aside, self._db_file)  # an old WAL must never meet a new file
            return False
        try:
            os.replace(self._db_file + "-shm", aside + "-shm")
        except OSError:
            pass
        return True

    def _repair(self, salvage=True):
        """Replace a damaged cache.db, carrying over release pins and last-played releases where readable"""
        if g.abort_requested() or self._disk_off():
            return False
        _evict_thread_connection(self._db_file)
        lock = f"{self._db_file}.repairlock"
        if not self._take_lock(lock):
            return False
        try:
            state = self._state()
            if state != "damaged":
                return state == "ok"  # another run repaired it while this one waited
            if time.time() - _float(g.get_runtime_setting("cache.db.repaired")) < 600:
                self._switch_off()
                return False
            aside = f"{self._db_file}.damaged"
            self._remove_files(aside)
            if not self._move_aside(aside):
                self._switch_off()
                return False
            connection = sqlite3.connect(self._db_file, timeout=5, isolation_level=None)
            try:
                connection.execute("PRAGMA page_size = 32768")
                connection.execute("PRAGMA journal_mode = WAL")
                self._create_tables(connection)
            finally:
                connection.close()
            if not os.path.exists(f"{self._db_file}.md5"):
                g.write_all_text(f"{self._db_file}.md5", tools.md5_hash(self._database_layout))
            g.set_runtime_setting("cache.db.repaired", time.time())
            g.set_runtime_setting("cache.db.epoch", time.time())
            kept, complete = self._salvage(aside) if salvage else (0, True)
            if complete:
                self._remove_files(aside)
            g.log(f"Cache DB was damaged and has been rebuilt, {kept} remembered release(s) kept", "warning")
            return True
        except Exception as e:
            g.log(f"Cache DB repair failed: {type(e).__name__}", "warning")
            self._switch_off()
            return False
        finally:
            try:
                os.remove(lock)
            except OSError:
                pass

    def _salvage(self, aside):
        """(rows carried over, True when every row could be read)"""
        kept, complete = 0, True
        source = target = None
        try:
            source = sqlite3.connect(aside, timeout=1)
            target = sqlite3.connect(self._db_file, timeout=5, isolation_level=None)
            try:
                top = source.execute(f"SELECT max(rowid) FROM {self.cache_table_name}").fetchone()[0] or 0
            except sqlite3.Error:
                top, complete = 20000, False
            if top > 20000:
                top, complete = 20000, False
            for rowid in range(1, top + 1):
                try:
                    row = source.execute(
                        f"SELECT id, expires, data, checksum FROM {self.cache_table_name} WHERE rowid = ?", (rowid,)
                    ).fetchone()
                    if not row or not str(row[0]).startswith(_AT_ONCE):
                        continue
                    value = pickle.loads(row[2]) if isinstance(row[2], bytes) else row[2]
                    if isinstance(value, (dict, str)):
                        target.execute(f"INSERT OR IGNORE INTO {self.cache_table_name} VALUES (?, ?, ?, ?)", row)
                        kept += 1
                except Exception:
                    complete = False
        except sqlite3.Error:
            complete = False
        finally:
            for connection in (source, target):
                if connection:
                    connection.close()
        return kept, complete

    def check_damage(self):
        """At service start, before anything else opens the file"""
        if not os.path.exists(self._db_file):
            return
        deadline = time.monotonic() + 2
        connection, damaged = None, False
        try:
            connection = sqlite3.connect(self._db_file, timeout=1, isolation_level=None)
            connection.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 1000)
            damaged = connection.execute("PRAGMA quick_check(1)").fetchone()[0] != "ok"
        except sqlite3.DatabaseError as e:
            damaged = _is_damage(e)  # stopped or locked: leave it
        finally:
            if connection:
                connection.close()
        if damaged:
            self._repair()

    # endregion

    def fetchone(self, query, data=None):
        return self._guarded(lambda: Database.fetchone(self, query, data))

    def fetchall(self, query, data=None):
        return self._guarded(lambda: Database.fetchall(self, query, data))

    def execute_sql(self, query, data=None):
        return self._guarded(lambda: Database.execute_sql(self, query, data))

    def do_cleanup(self):
        if self._exit or g.abort_requested():
            return
        if g.get_bool_runtime_setting(self._create_key("db.clean.busy")):
            return
        g.set_runtime_setting(self._create_key("db.clean.busy"), True)
        # VACUUM wants no other connection on this file: drop this thread's own pooled one first
        _evict_thread_connection(self._db_file)
        try:
            self._guarded(self._cleanup)
        except sqlite3.OperationalError as e:
            g.log(f"Cache DB cleanup will be tried again: {e}", "warning")
        finally:
            g.clear_runtime_setting(self._create_key("db.clean.busy"))

    def _cleanup(self):
        table = self.cache_table_name
        connection = sqlite3.connect(self._db_file, timeout=10, isolation_level=None)

        def pragma(name):
            return connection.execute(f"PRAGMA {name}").fetchone()[0]

        try:
            connection.execute("PRAGMA synchronous = NORMAL")
            connection.execute(f"DELETE FROM {table} WHERE expires < ?", (self._get_timestamp(),))
            try:
                connection.execute("DELETE FROM cache_reads WHERE last < ?", (time.time() - 14 * 86400,))
            except sqlite3.OperationalError:
                pass  # nothing read yet

            # Size cap, measured on the pages in use: oldest rows go once they pass 50 MB
            used = (pragma("page_count") - pragma("freelist_count")) * pragma("page_size")
            if used / 1_048_576 > _CACHE_DB_MAX_SIZE_MB:
                g.log(f"Cache DB holds {used / 1_048_576:.1f} MB, pruning to {_CACHE_DB_MAX_ROWS} rows", "info")
                connection.execute(
                    f"DELETE FROM {table} WHERE ROWID IN (SELECT ROWID FROM {table} ORDER BY expires ASC "
                    f"LIMIT MAX(0, (SELECT COUNT(*) FROM {table}) - ?))",
                    (_CACHE_DB_MAX_ROWS,),
                )

            pages, free, size = pragma("page_count"), pragma("freelist_count"), pragma("page_size")
            # bloat: on Windows a memory-mapped connection keeps a compacted file at its old size; try again later
            on_disk = os.path.getsize(self._db_file)
            if (
                ((free * 4 > pages and free * size >= 1_048_576) or on_disk - pages * size >= 1_048_576)
                and not g.abort_requested()
                and not xbmc.getCondVisibility("Player.HasVideo")
            ):
                started = time.monotonic()
                connection.execute("PRAGMA busy_timeout = 2000")
                connection.execute("VACUUM")
                connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
                g.log(
                    f"Cache DB compacted: {on_disk / 1_048_576:.1f} MB -> "
                    f"{os.path.getsize(self._db_file) / 1_048_576:.1f} MB in {(time.monotonic() - started) * 1000:.0f} ms",
                    "info",
                )
        finally:
            connection.close()

    def get_row(self, cache_id, checksum=None):
        """(data, expires) of a valid row, else None"""
        query = f"""
            SELECT expires, data, checksum FROM {self.cache_table_name}
            WHERE id = ? AND expires > ? AND (checksum IS NULL OR checksum = ?)
            """
        try:
            row = self.fetchone(query, (cache_id, self._get_timestamp(), checksum))
        except sqlite3.Error:
            raise
        except Exception as e:  # a value that cannot be unpickled
            g.log(f"Cached item could not be read: {type(e).__name__}", "warning")
            return None
        return (row["data"], row["expires"]) if row else None

    def get(self, cache_id, checksum=None):
        found = self.get_row(cache_id, checksum)
        return found[0] if found else self.NOT_CACHED

    def _upsert(self):
        return f"""
            INSERT
            INTO {self.cache_table_name}(id, expires, data, checksum) VALUES (?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE
                SET (expires, data, checksum) = (?, ?, ?)
        """

    def set_row(self, cache_id, expires, value, checksum):
        self.execute_sql(self._upsert(), (cache_id, expires, value, checksum, expires, value, checksum))

    def set(self, cache_id, data, checksum=None, expiration=None):
        if expiration is None:
            expiration = datetime.timedelta(hours=24)
        self.set_row(cache_id, self._get_timestamp(expiration), data, checksum)

    def write_rows(self, rows, busy):
        """The background saver's write: its own connection, one transaction"""

        def write():
            connection = sqlite3.connect(self._db_file, timeout=busy, isolation_level=None)
            try:
                connection.execute("PRAGMA synchronous = NORMAL")
                connection.execute("BEGIN IMMEDIATE")
                try:
                    generation = self._mem.generation()  # inside the lock: Clear Cache cannot be undone
                    for cache_id, (expires, value, checksum, made_in, stamp, _) in rows:
                        if made_in != generation:
                            continue
                        record = self._mem.peek(cache_id)
                        if record and record[2] > stamp:
                            continue  # another run saved something newer
                        connection.execute(
                            self._upsert(), (cache_id, expires, value, checksum, expires, value, checksum)
                        )
                    connection.execute("COMMIT")
                except BaseException:
                    connection.execute("ROLLBACK")
                    raise
            finally:
                connection.close()

        self._guarded(write)

    def write_reads(self, ids):
        """One read per item and run; only used to choose what to preload, so it gives up easily"""
        if self._disk_off():
            return
        connection = None
        try:
            now = int(time.time())
            connection = sqlite3.connect(self._db_file, timeout=0.25, isolation_level=None)
            connection.execute("PRAGMA synchronous = NORMAL")
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "CREATE TABLE IF NOT EXISTS cache_reads(id TEXT PRIMARY KEY, hits INTEGER NOT NULL, last INTEGER NOT NULL)"
            )
            connection.executemany(
                "INSERT INTO cache_reads VALUES (?, 1, ?) ON CONFLICT(id) DO UPDATE SET hits = hits + 1, last = excluded.last",
                [(cache_id, now) for cache_id in ids],
            )
            connection.execute("COMMIT")
        except sqlite3.Error:
            pass  # closing rolls the transaction back
        finally:
            if connection:
                connection.close()

    def popular(self, max_items):
        """[(id, expires, stored data, checksum)] of the items read most often and most recently"""
        if self._disk_off():
            return []
        connection = None
        try:
            now = time.time()
            connection = sqlite3.connect(self._db_file, timeout=0.5, isolation_level=None)
            return connection.execute(
                f"SELECT c.id, c.expires, c.data, c.checksum FROM {self.cache_table_name} c "
                "JOIN cache_reads r ON r.id = c.id WHERE c.expires > ? AND length(c.data) <= 65536 "
                "AND c.id NOT LIKE 'seren.release_pin.%' AND c.id NOT LIKE 'seren.last_release.%' "
                "ORDER BY r.hits / (1.0 + MAX(? - r.last, 0) / 604800.0) DESC, r.last DESC LIMIT ?",
                (now + 60, now, max_items),
            ).fetchall()
        except sqlite3.OperationalError:
            return []  # nothing read yet, or busy
        finally:
            if connection:
                connection.close()

    def age_reads(self):
        connection = None
        try:
            connection = sqlite3.connect(self._db_file, timeout=0.5, isolation_level=None)
            connection.execute("UPDATE cache_reads SET hits = (hits + 1) / 2")
        except sqlite3.OperationalError:
            pass
        finally:
            if connection:
                connection.close()

    def clear_all(self):
        self.rebuild_database()

    def close(self):
        super().close()


class MemCache(CacheBase):
    """
    Handles in memory caching

    A record is "expires|generation|stamp|checksum|base64(pickle)" in a window property. The index ({id: expires})
    only says which properties exist; expiry and generation are checked in the record itself.
    """

    def __init__(self):
        super().__init__()
        self._index_key = self._create_key("index")
        self._generation_key = self._create_key("generation")

    def generation(self):
        return g.get_runtime_setting(self._generation_key) or "0"

    def new_generation(self):
        g.set_runtime_setting(self._generation_key, f"{time.time():.6f}")

    def _load_index(self):
        index = g.get_runtime_setting(self._index_key)
        return index if isinstance(index, dict) else {}

    def _save_index(self, index):
        if len(index) > _MEM_CACHE_MAX_INDEX_ENTRIES:
            by_expiry = sorted(index, key=lambda item: _float(index[item]))
            for cache_id in by_expiry[: len(by_expiry) - _MEM_CACHE_TRIM_TARGET]:
                self._forget(cache_id)
                del index[cache_id]
        g.set_runtime_setting(self._index_key, index)

    @staticmethod
    def _forget(cache_id):
        """The record and its read marker"""
        g.clear_runtime_setting(cache_id)
        g.clear_runtime_setting(write_behind.marker(cache_id))

    def add_to_index(self, added):
        if added:
            index = self._load_index()
            index.update(added)
            self._save_index(index)

    @staticmethod
    def _read(cache_id):
        raw = g.get_runtime_setting(cache_id)
        if not isinstance(raw, str):
            return None
        parts = raw.split("|", 4)
        if len(parts) != 5:
            return None
        try:
            return float(parts[0]), parts[1], float(parts[2]), parts[3], parts[4]
        except ValueError:
            return None

    def peek(self, cache_id):
        """(expires, generation, stamp, checksum text) or None, without unpickling"""
        record = self._read(cache_id)
        return record[:4] if record else None

    def get(self, cache_id, checksum=None, generation=None):
        record = self._read(cache_id)
        if record is None:
            return self.NOT_CACHED
        expires, made_in, _, stored, blob = record
        if expires <= self._get_timestamp() or made_in != (generation or self.generation()):
            self._forget(cache_id)
            return self.NOT_CACHED
        if checksum and _text(checksum) != stored:
            return self.NOT_CACHED
        try:
            return pickle.loads(base64.standard_b64decode(blob.encode()))
        except Exception:
            self._forget(cache_id)
            return self.NOT_CACHED

    def put(self, cache_id, blob, checksum, expires, generation, stamp=0, index=None):
        """stamp: when the value was saved; 0 for a copy of what is on disk. index: collect instead of saving"""
        record = f"{float(expires)!r}|{generation}|{float(stamp)!r}|{_text(checksum)}|"
        g.set_runtime_setting(cache_id, record + base64.standard_b64encode(blob).decode())
        if index is None:
            self.add_to_index({cache_id: expires})
        else:
            index[cache_id] = expires

    def set(self, cache_id, data, checksum=None, expiration=None):
        if expiration is None:
            expiration = datetime.timedelta(hours=24)
        self.put(
            cache_id,
            pickle.dumps(data, protocol=pickle.HIGHEST_PROTOCOL),
            checksum,
            self._get_timestamp(expiration),
            self.generation(),
            time.time(),
        )

    def do_cleanup(self):
        if self._exit or g.abort_requested():
            return
        busy = self._create_key("mem.clean.busy")
        if g.get_bool_runtime_setting(busy):
            return
        g.set_runtime_setting(busy, True)
        try:
            now = self._get_timestamp()
            generation = self.generation()
            removed, corrected = [], {}
            for cache_id, expires in self._load_index().items():
                if _float(expires) >= now:
                    continue
                record = self._read(cache_id)
                if record and record[0] > now and record[1] == generation:
                    corrected[cache_id] = record[0]  # saved again since this index entry was written
                else:
                    self._forget(cache_id)
                    removed.append(cache_id)
            if removed or corrected:
                index = self._load_index()
                for cache_id in removed:
                    index.pop(cache_id, None)
                index.update(corrected)
                self._save_index(index)
        finally:
            g.clear_runtime_setting(busy)

    def clear_all(self):
        for cache_id in self._load_index():
            self._forget(cache_id)
        g.clear_runtime_setting(self._index_key)

    def close(self):
        super().close()


def _sources_identity(args):
    """What a saved source list belongs to: the item and the extra titles it was searched with, not the shape of the
    request (TMDb Helper, a Seren list, the playlist and the pre-scrape each send different action_args for one episode).
    """
    item = args[0] if args else None
    if not (isinstance(item, dict) and item.get("mediatype") and item.get("trakt_id")):
        return args
    titles = item.get("tmdbhelper_aliases") or []
    return item["mediatype"], str(item["trakt_id"]), sorted({str(title) for title in titles})


def use_cache(cache_hours=12):
    """
    Ease of use decorator to automate caching of method calls
    :param cache_hours: Hours to cache return value for
    :type cache_hours: int
    :return: Functions return value
    :rtype: Any
    """

    def _get_checksum(class_name, func_name):
        relative_methods = {"TraktAPI": {"get_json_cached": ("item.limit",)}}

        settings = relative_methods.get(class_name, {}).get(func_name, [])
        checksum = ""
        for setting in settings:
            checksum += g.get_setting(setting)

        return checksum

    def _decorator(func):
        @wraps(func)
        def _decorated(*args, **kwargs):
            method_class = args[0]

            for a in args[1:]:
                if isinstance(a, types.GeneratorType):
                    raise UnsupportedCacheParamException("generator")

            for k, v in kwargs.items():
                if isinstance(v, types.GeneratorType):
                    raise UnsupportedCacheParamException("generator")

            is_sources = func.__name__ == "get_sources"
            if is_sources:
                overwrite_cache = kwargs.get("overwrite_cache", False) or kwargs.get("skip_saved", False)
                # full_scrape only changes how thoroughly the list is built, so it shares the item's cache entry
                skipped = ("overwrite_cache", "full_scrape", "continuity_base", "stop_check", "skip_saved")
                kwargs_cache_value = {k: v for k, v in kwargs.items() if k not in skipped}

            else:
                overwrite_cache = kwargs.pop("overwrite_cache", False)
                kwargs_cache_value = kwargs

            hours = kwargs.pop("cache_hours", cache_hours)
            global_cache_ignore = g.get_bool_runtime_setting("ignore.cache", False)
            ignore_cache = kwargs.pop("ignore_cache", False)
            if ignore_cache or global_cache_ignore:
                return func(*args, **kwargs)

            checksum = _get_checksum(method_class.__class__.__name__, func.__name__)
            cache_str = "{}.{}.{}.{}".format(
                method_class.__class__.__name__,
                func.__name__,
                tools.md5_hash((_sources_identity(args[1:]), method_class.search_setup()) if is_sources else args[1:]),
                tools.md5_hash(kwargs_cache_value),
            )
            cached_data = CacheBase.NOT_CACHED if overwrite_cache else g.CACHE.get(cache_str, checksum=checksum)
            if is_sources and cached_data != CacheBase.NOT_CACHED:
                cached_data = method_class.reuse_saved(cached_data) or CacheBase.NOT_CACHED

            if cached_data == CacheBase.NOT_CACHED:
                fresh_result = func(*args, **kwargs)
                if func.__name__ == "get_sources" and (
                    not fresh_result or len(fresh_result[1]) == 0 or method_class.not_worth_saving(fresh_result)
                ):
                    return fresh_result
                # A failed resolve (None) must not be cached: with the playback watchdog off, the pre-scrape's
                # failure would otherwise be replayed as a failure when the real episode play reuses this same
                # cache key, for up to cache_hours (SMR18).
                if func.__name__ == "_resolve_with_title" and not fresh_result:
                    return fresh_result
                # A source list is kept for as long as its search earned (SourcesHelper._hours_to_save), stamped with its time
                if is_sources:
                    hours = method_class.save_hours
                    if not hours:
                        return fresh_result
                try:
                    g.CACHE.set(
                        cache_str,
                        method_class.stamp_saved(fresh_result) if is_sources else fresh_result,
                        expiration=datetime.timedelta(hours=hours),
                        checksum=checksum,
                    )
                except TypeError:
                    g.log_stacktrace()
                return fresh_result
            else:
                return cached_data

        return _decorated

    return _decorator
