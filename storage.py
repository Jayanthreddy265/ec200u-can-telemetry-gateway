"""
storage.py - local JSON-line logging with rotation.

Layout:   /usr/DATA/<DD-MM-YYYY>/<DD-MM-YYYY>_<n>.json
          one JSON record per line, flushed after every write

File numbering:
  The next index is max(existing file indexes) + 1. Because uploaded files are
  deleted, a per-folder marker file (.next_idx) also remembers the next index,
  so numbering survives reboots even after every file was uploaded. Without
  it, a reboot would restart at _1 and overwrite an earlier S3 object. The
  marker is written once per file open (every 300 s): negligible flash wear.

Flash / file safety:
  * Append-only, one open file at a time. Files are never rewritten.
  * Flush after every line, so a power cut loses at most the line being
    written. A torn last line is the only possible damage, and the backend
    must skip lines that do not parse.
  * A failed write closes the file, opens a new one and retries the line once.
  * If free space drops below MIN_FREE_BYTES, the oldest closed files are
    purged so logging can continue.
"""

import uos
import utime

from util import log, Throttle, TAG_FILE

try:
    import ql_fs
except ImportError:
    ql_fs = None

DATA_ROOT = "/usr/DATA"
FS_ROOT = "/usr"
FILE_EXT = ".json"
INDEX_MARKER = ".next_idx"
ROTATE_INTERVAL_MS = 300 * 1000
REOPEN_RETRY_MS = 10 * 1000
MIN_FREE_BYTES = 256 * 1024
MIN_VALID_YEAR = 2024             # older folders = unsynced clock, keep their marker
STAT_MODE, STAT_SIZE = 0, 6
S_IFDIR = 0x4000
STATVFS_BSIZE, STATVFS_BAVAIL = 0, 4


# ------------------------------------------------------------------ helpers
def _exists(path):
    try:
        uos.stat(path)
        return True
    except OSError:
        return False


def _is_dir(path):
    try:
        return (uos.stat(path)[STAT_MODE] & S_IFDIR) != 0
    except OSError:
        return False


def _mkdirs(path):
    if ql_fs is not None:
        ql_fs.mkdirs(path)
        return
    cur = ""
    for part in path.split("/"):
        if not part:
            continue
        cur += "/" + part
        if not _exists(cur):
            uos.mkdir(cur)


def file_size(path):
    return uos.stat(path)[STAT_SIZE]


def folder_for_now():
    t = utime.localtime()
    return "%02d-%02d-%04d" % (t[2], t[1], t[0])


def _folder_sort_key(folder):
    """'DD-MM-YYYY' -> YYYYMMDD for chronological sorting; 0 if malformed."""
    try:
        d, m, y = folder.split("-")
        return int(y) * 10000 + int(m) * 100 + int(d)
    except ValueError:
        return 0


def _folder_year(folder):
    return _folder_sort_key(folder) // 10000


def _file_index(folder, name):
    """'<folder>_<n>.json' -> n, or -1 if the name is not one of our logs."""
    prefix = folder + "_"
    if not (name.startswith(prefix) and name.endswith(FILE_EXT)):
        return -1
    try:
        return int(name[len(prefix):-len(FILE_EXT)])
    except ValueError:
        return -1


def split_path(path):
    """'/usr/DATA/<folder>/<file>' -> (folder, file)."""
    parts = path.split("/")
    return parts[-2], parts[-1]


class LogStore:
    def __init__(self, root=DATA_ROOT, rotate_ms=ROTATE_INTERVAL_MS):
        self.root = root
        self._rotate_ms = rotate_ms
        self._f = None
        self.active_path = None
        self.active_folder = None
        self._opened_ms = utime.ticks_ms()
        self._next_open_try = utime.ticks_ms()
        self.lines_written = 0
        self.write_errors = 0
        self._err = Throttle(10000)
        try:
            _mkdirs(root)
        except OSError as e:
            log(TAG_FILE, "cannot create %s: %s" % (root, e))

    # ------------------------------------------------------- index handling
    def _read_marker(self, folder_path):
        try:
            with open(folder_path + "/" + INDEX_MARKER, "r") as f:
                return int(f.read().strip())
        except (OSError, ValueError):
            return 0

    def _write_marker(self, folder_path, next_idx):
        try:
            with open(folder_path + "/" + INDEX_MARKER, "w") as f:
                f.write(str(next_idx))
        except OSError as e:
            log(TAG_FILE, "index marker write failed: %s" % e)

    def _next_index(self, folder, folder_path):
        highest = 0
        for name in uos.listdir(folder_path):
            idx = _file_index(folder, name)
            if idx > highest:
                highest = idx
        return max(highest + 1, self._read_marker(folder_path), 1)

    # ------------------------------------------------------- file lifecycle
    def open_new(self):
        """Open the next log file in today's folder. Returns its path or None."""
        folder = folder_for_now()
        folder_path = "%s/%s" % (self.root, folder)
        try:
            _mkdirs(folder_path)
            idx = self._next_index(folder, folder_path)
            path = "%s/%s_%d%s" % (folder_path, folder, idx, FILE_EXT)
            self._f = open(path, "w")        # new, unique name: never truncates data
            self._write_marker(folder_path, idx + 1)
        except Exception as e:
            self._f = None
            self.active_path = None
            self.active_folder = None
            self._next_open_try = utime.ticks_add(utime.ticks_ms(), REOPEN_RETRY_MS)
            self._err.log(TAG_FILE, "open failed in %s: %s" % (folder_path, e))
            return None
        self.active_path = path
        self.active_folder = folder
        self._opened_ms = utime.ticks_ms()
        log(TAG_FILE, "opened %s" % path)
        return path

    def close(self):
        """Close the active file. Returns its path (now safe to upload) or None."""
        path = self.active_path
        if self._f is not None:
            try:
                self._f.close()
            except Exception:
                pass
        self._f = None
        self.active_path = None
        self.active_folder = None
        if path:
            log(TAG_FILE, "closed %s" % path)
        return path

    def rotate_due(self):
        return self._f is not None and \
            utime.ticks_diff(utime.ticks_ms(), self._opened_ms) >= self._rotate_ms

    def rotate(self):
        """Close the current file, open the next one. Returns the closed path."""
        closed = self.close()
        self.ensure_free_space()
        self.open_new()
        return closed

    def write_line(self, line):
        """Append one JSON line and flush. Never raises.

        Returns the path of a file that had to be closed because of a write
        error (so the caller can queue it for upload), else None.
        """
        if self._f is None:
            if utime.ticks_diff(utime.ticks_ms(), self._next_open_try) < 0:
                return None                      # waiting before reopening
            if self.open_new() is None:
                return None
        data = line + "\n"
        try:
            self._f.write(data)
            self._f.flush()
            self.lines_written += 1
            return None
        except Exception as e:
            self.write_errors += 1
            self._err.log(TAG_FILE, "write failed on %s: %s - reopening" % (self.active_path, e))
        closed = self.close()
        if self.open_new() is not None:
            try:
                self._f.write(data)
                self._f.flush()
                self.lines_written += 1
            except Exception as e:
                self.write_errors += 1
                self._err.log(TAG_FILE, "retry write failed: %s" % e)
                self.close()
        return closed

    # ----------------------------------------------------- leftover handling
    def _folders(self):
        try:
            names = uos.listdir(self.root)
        except OSError:
            return []
        out = [n for n in names if _is_dir(self.root + "/" + n)]
        out.sort(key=_folder_sort_key)
        return out

    def closed_files(self, only_folder=None, exclude_folder=None):
        """Log files that are NOT the active file, oldest first."""
        result = []
        for folder in self._folders():
            if only_folder is not None and folder != only_folder:
                continue
            if exclude_folder is not None and folder == exclude_folder:
                continue
            folder_path = self.root + "/" + folder
            try:
                names = uos.listdir(folder_path)
            except OSError:
                continue
            indexed = []
            for name in names:
                idx = _file_index(folder, name)
                if idx >= 0:
                    indexed.append((idx, name))
            indexed.sort()
            for _, name in indexed:
                path = folder_path + "/" + name
                if path != self.active_path:
                    result.append(path)
        return result

    def delete(self, path):
        if path == self.active_path:
            return False                         # never touch the open file
        try:
            uos.remove(path)
            return True
        except OSError as e:
            log(TAG_FILE, "delete failed %s: %s" % (path, e))
            return False

    def remove_empty_folders(self, keep_folder=None):
        """Remove folders with no log files left (except keep_folder / today).

        Folders from an unsynced clock (year < MIN_VALID_YEAR) keep their index
        marker because that folder name will be reused on the next unsynced boot.
        """
        removed = 0
        for folder in self._folders():
            if folder == keep_folder or folder == self.active_folder:
                continue
            folder_path = self.root + "/" + folder
            try:
                names = uos.listdir(folder_path)
            except OSError:
                continue
            if any(n != INDEX_MARKER for n in names):
                continue
            if _folder_year(folder) < MIN_VALID_YEAR:
                continue
            try:
                if INDEX_MARKER in names:
                    uos.remove(folder_path + "/" + INDEX_MARKER)
                uos.rmdir(folder_path)
                removed += 1
            except OSError as e:
                log(TAG_FILE, "rmdir failed %s: %s" % (folder_path, e))
        if removed:
            log(TAG_FILE, "removed %d empty folder(s)" % removed)
        return removed

    def ensure_free_space(self):
        """Purge oldest closed logs if flash is nearly full (last resort)."""
        try:
            st = uos.statvfs(FS_ROOT)
            free = st[STATVFS_BSIZE] * st[STATVFS_BAVAIL]
        except Exception:
            return
        if free >= MIN_FREE_BYTES:
            return
        for path in self.closed_files():
            try:
                size = file_size(path)
            except OSError:
                size = 0
            if self.delete(path):
                free += size
                log(TAG_FILE, "LOW FLASH: purged unsent %s (%d B)" % (path, size))
            if free >= MIN_FREE_BYTES:
                break
