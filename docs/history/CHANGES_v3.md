# v3 change guide: session folders, safe abort, transfer summary

All three files (`common.py`, `host.py`, `client.py`) are already updated in this folder. This guide lists
the changes in case you want to patch your v2 copy by hand. Anchors are v2 code you can search for.
Nothing from v2 (permission modes, launch detector, adaptation) was touched.

## common.py (5 edits)

**1. Import.** Add `import re` after `import os`.

**2. Constants + helper.** Paste directly above `class FileReceiver:`

```python
# ---- v3: per-session folders, partial files, transfer summary ----------------
SUMMARY_NAME = "transfer_summary.txt"
INCOMPLETE_EXT = ".incomplete"


def session_folder_name(peer=None):
    """'session_<peer>_<YYYYMMDD_HHMMSS>', or 'session_<YYYYMMDD_HHMMSS>' when peer is None."""
    stamp = time.strftime("%Y%m%d_%H%M%S")
    if peer:
        peer = re.sub(r"[^0-9A-Za-z.\-]", "-", str(peer))     # ':' (IPv6) is illegal in Windows paths
        return f"session_{peer}_{stamp}"
    return f"session_{stamp}"
```

**3. `FileReceiver.__init__` + new `start_session`.** Replace the body of `__init__` with the block below and
paste `start_session` right after it.

```python
    def __init__(self, folder, progress, log, enabled=lambda: True):
        self.base = folder              # v3: parent folder; files go to self.folder (the session folder)
        self.folder, self.progress, self.log, self.enabled = folder, progress, log, enabled
        self.active = {}
        self.session_dir = None         # v3: set by start_session()
        self.peer, self.started = "", None
        self.received = []              # v3: finished files {"name","path","size","ok"}
        self.incomplete = []            # v3: partial files kept on abort {"name","size","expected"}

    def start_session(self, name, peer=""):
        """v3: create a dedicated sub-folder under the receive folder; all files of this
        session are routed into it. A numeric suffix keeps two same-second sessions apart."""
        os.makedirs(self.base, exist_ok=True)
        path, i = os.path.join(self.base, name), 1
        while os.path.exists(path):
            path = os.path.join(self.base, f"{name}_{i}")
            i += 1
        os.makedirs(path)
        self.folder = self.session_dir = path
        self.peer, self.started = peer, time.time()
        self.received.clear()
        self.incomplete.clear()
        return path
```

**4. `_unique_path` and `on_end`.**

In `_unique_path`, change the loop condition so an incoming file can never collide with the summary:

```python
        while os.path.exists(path) or os.path.basename(path) == SUMMARY_NAME:
```

In `on_end`, replace the checksum `if/else` (the part after `e["f"].close()`) with:

```python
        ok = e["sha"].hexdigest() == meta.get("sha256")
        if ok:
            self.log(f"Saved '{e['name']}' -> {e['path']} (checksum OK)")
        else:
            self.log(f"WARNING: checksum mismatch for '{e['name']}'; file may be corrupt")
        try:
            size = os.path.getsize(e["path"])
        except OSError:
            size = e["done"]
        self.received.append({"name": e["name"], "path": e["path"], "size": size, "ok": ok})
```

**5. `abort_all` + two new methods.** Replace the whole `abort_all` method with the three methods below.

```python
    def abort_all(self):
        """Session dropped mid-transfer: keep every partial file, renamed '<name>.incomplete'."""
        for e in self.active.values():
            try:
                e["f"].close()
            except OSError:
                pass
            new, i = e["path"] + INCOMPLETE_EXT, 1
            while os.path.exists(new):
                new = f"{e['path']}_{i}{INCOMPLETE_EXT}"
                i += 1
            try:
                os.rename(e["path"], new)
            except OSError:
                new = e["path"]                      # rename failed: the partial file is still kept
            self.incomplete.append({"name": os.path.basename(new), "size": e["done"],
                                    "expected": e["size"]})
            self.log(f"Kept partial file '{os.path.basename(new)}' "
                     f"({e['done']:,} of {e['size']:,} bytes)")
        self.active.clear()

    def write_summary(self):
        """v3: write transfer_summary.txt into the session folder. Returns its path or None."""
        if not self.session_dir:
            return None
        fmt = "%Y-%m-%d %H:%M:%S"
        rows = ["Transfer summary", "================",
                f"Session folder : {self.session_dir}",
                f"Peer           : {self.peer or '-'}",
                f"Started        : {time.strftime(fmt, time.localtime(self.started))}",
                f"Ended          : {time.strftime(fmt)}",
                "", f"Received files ({len(self.received)})", "-" * 40]
        if self.received:
            for n, r in enumerate(self.received, 1):
                rows.append(f"{n:>3}. {r['name']} | {r['size']:,} bytes | "
                            f"{'checksum OK' if r['ok'] else 'mismatch'}")
            rows.append(f"Total: {sum(r['size'] for r in self.received):,} bytes")
        else:
            rows.append("(no files received)")
        if self.incomplete:
            rows += ["", f"Incomplete files kept ({len(self.incomplete)})", "-" * 40]
            for n, r in enumerate(self.incomplete, 1):
                rows.append(f"{n:>3}. {r['name']} | {r['size']:,} of {r['expected']:,} bytes")
        path = os.path.join(self.session_dir, SUMMARY_NAME)
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write("\n".join(rows) + "\n")
        except OSError as ex:
            self.log(f"Could not write {SUMMARY_NAME}: {ex}")
            return None
        return path

    def close_session(self):
        """v3: call once when the session ends (clean or dropped): keep partials, write summary."""
        self.abort_all()
        path = self.write_summary()
        if path:
            self.log(f"Transfer summary written: {path}")
        return path
```

## host.py (2 edits, both in `HostServer._session`)

| # | Where (v2 anchor) | Change |
|---|---|---|
| 1 | right after the `receiver = C.FileReceiver(... enabled=lambda: self.allow_files)` statement, before the `_frame_loop` thread starts | add the two lines below |
| 2 | `finally:` block, `if receiver:` | replace `receiver.abort_all()` with `receiver.close_session()` |

```python
            folder = receiver.start_session(C.session_folder_name(addr[0]), peer=addr[0])   # v3
            self.log(f"Files from this client go to {folder}")
```

Result: `received_from_client/session_<client_ip>_<YYYYMMDD_HHMMSS>/`

## client.py (2 edits, both in `RemoteClient._run`)

| # | Where (v2 anchor) | Change |
|---|---|---|
| 1 | right after `self.receiver = C.FileReceiver(...)`, before `self.ui.put(("connected", host))` | add the line below |
| 2 | `finally:` block, `if self.receiver:` | replace `self.receiver.abort_all()` with `self.receiver.close_session()` |

```python
            self.receiver.start_session(C.session_folder_name(), peer=host)   # v3
```

Result: `received_from_host/session_<YYYYMMDD_HHMMSS>/`

## Behaviour notes

* The folder is created when the client connects (host) / when the connection is authenticated (client), so a
  session with no transfers still gets a folder containing a summary that says "(no files received)".
* `close_session()` runs from the `finally:` blocks, so the summary is written on a clean BYE, a dropped
  socket, a 10 s timeout, and when the host window is closed.
* Partial files are named `file.mp4.incomplete` (`file.mp4_1.incomplete` if that name is taken).
  They are listed in an extra "Incomplete files kept" section of the summary. Delete that `if self.incomplete:`
  block in `write_summary` if you want the summary to list completed files only.
* A file that finished but failed SHA-256 verification is kept under its real name and listed as `mismatch`.
* An incoming file called `transfer_summary.txt` is saved as `transfer_summary_1.txt`, so it can never be
  overwritten by the report.
* The "Open received folder" buttons still open the parent folder (`received_from_client/`,
  `received_from_host/`), where the session folders are listed.
