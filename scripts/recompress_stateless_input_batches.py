#!/usr/bin/env python3
"""Recompress the batch archives of a stateless-inputs dataset with a 128 MiB zstd window.

Since #339 `export` writes batch archives with zstd level 1, a 128 MiB window and long distance
matching. This script brings the archives written before that to the same settings, which leaves
them at about 28% of their size. Only the compression changes: the tar inside an archive stays
byte for byte the same, and so do the file names.

The publisher treats the local archives as the source of truth. `export` builds the catalog from
the files in `exports/batches`, and `publish-r2` syncs that directory and the catalog to R2. So
this script never writes to R2 or to a catalog file. It replaces local archives and then runs
`export` and `publish-r2` itself, holding the lock that the exporter and publisher units share.

It works in chunks:

1. Stage each batch outside the lock: decompress the archive, compress the same tar into the work
   directory, and check the result (see `Recompressor.stage`).
2. Take the lock, put the staged archives in place and run `export`. Compare the new catalog with
   the old one. If anything changed besides the size and sha256 of the chunk's batches, put the
   old archives back and stop.
3. Run `publish-r2` and check that the public catalog is the local one. Release the lock.
4. Download each batch of the chunk from the public URL and check its size and sha256.

The old archives are kept in `<work-dir>/old`. A run can be stopped at any point and started
again, and a run over a finished dataset does nothing. To stop one, send SIGTERM or create
`<work-dir>/STOP`. A commit in progress is finished first.

Run it as the user of the exporter and publisher units, with the publisher's R2 credentials in
the environment. See docs/stateless-input-publication.md.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import http.client
import json
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
# The largest window `zstd -d` and `tar --zstd` decode without `--long`.
WINDOW_BYTES = 1 << 27
# The settings `export` uses (BATCH_ZSTD_* in export.rs). zstd 1.5.7 picks several threads by
# default, and `-T1` keeps the compressor at about 210 MB of memory.
COMPRESS = ["zstd", "-1", "-T1", "--long=27", "--zstd=lhlog=23,lhrlog=4,lmml=24", "-q", "-c"]
CATALOG_FILES = ("batches.jsonl", "SHA256SUMS", "manifest.json", "index.html")
CATALOG_CACHE = "exports/catalog-cache.json"
ARCHIVE_NAME = re.compile(r"^(\d+)-(\d+)\.tar\.zst$")
# `out_root` of the CLI when the config doesn't set it.
DEFAULT_OUT_ROOT = "/var/lib/stateless-inputs"
READ_SIZE = 1 << 20
ATTEMPTS = 5
USER_AGENT = "zkevm-benchmark-workload-recompress-batches/1.0"


class Failure(Exception):
    """Something is not as expected. The run stops without swapping anything else."""


def log(message: str) -> None:
    print(f"{datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ} {message}", flush=True)


def file_sha256(path: Path) -> str:
    with open(path, "rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def frame_header(path: Path) -> tuple[int, bool]:
    """The window size in bytes and the checksum flag that the first zstd frame declares."""
    with open(path, "rb") as file:
        head = file.read(18)
    if len(head) < 6 or head[:4] != ZSTD_MAGIC:
        raise Failure(f"{path} doesn't start with a zstd frame")
    descriptor = head[4]
    checksum = bool(descriptor & 0x04)
    if descriptor & 0x20:
        # A single segment frame has no window descriptor. Its window is the content size.
        start = 5 + (0, 1, 2, 4)[descriptor & 0x03]
        width = (1, 2, 4, 8)[descriptor >> 6]
        size = int.from_bytes(head[start : start + width], "little")
        return (size + 256 if width == 2 else size), checksum
    base = 1 << (10 + (head[5] >> 3))
    return base + (base >> 3) * (head[5] & 0x07), checksum


def zstd_list(path: Path) -> tuple[int, int, str]:
    """The frame count, window size in bytes and checksum type that `zstd -lv` reports."""
    result = subprocess.run(["zstd", "-lv", str(path)], capture_output=True, text=True)
    text = result.stdout + result.stderr
    frames = re.search(r"^# Zstandard Frames: (\d+)", text, re.M)
    window = re.search(r"^Window Size: .*\((\d+) B\)", text, re.M)
    check = re.search(r"^Check: (\w+)", text, re.M)
    if result.returncode or not (frames and window and check):
        raise Failure(f"couldn't read the output of `zstd -lv {path}`:\n{text}")
    return int(frames[1]), int(window[1]), check[1]


def tar_sha256(path: Path) -> tuple[str, int]:
    """The sha256 and size of the tar in an archive, decoded with zstd's default limits."""
    digest, size = hashlib.sha256(), 0
    with subprocess.Popen(["zstd", "-dc", str(path)], stdout=subprocess.PIPE) as decoder:
        while data := decoder.stdout.read(READ_SIZE):
            digest.update(data)
            size += len(data)
    if decoder.returncode:
        raise Failure(f"`zstd -dc {path}` exited with {decoder.returncode}")
    return digest.hexdigest(), size


def recompress(source: Path, target: Path) -> tuple[str, int]:
    """Compresses the tar of `source` into `target`. Returns the sha256 and size of the tar."""
    digest, size = hashlib.sha256(), 0
    with open(target, "wb") as out:
        decoder = subprocess.Popen(["zstd", "-dc", str(source)], stdout=subprocess.PIPE)
        encoder = subprocess.Popen(COMPRESS, stdin=subprocess.PIPE, stdout=out)
        try:
            while data := decoder.stdout.read(READ_SIZE):
                digest.update(data)
                size += len(data)
                encoder.stdin.write(data)
        except BrokenPipeError:
            pass  # The compressor died. Its exit code is reported below.
        finally:
            decoder.stdout.close()
            try:
                encoder.stdin.close()
            except BrokenPipeError:
                pass
            codes = (decoder.wait(), encoder.wait())
        if any(codes):
            raise Failure(f"recompressing {source} failed: zstd exited with {codes}")
        os.fsync(out.fileno())
    return digest.hexdigest(), size


def format_byte_size(size: int) -> str:
    """A size as `export` prints it in index.html (`format_byte_size` in catalog.rs)."""
    units = ("B", "KiB", "MiB", "GiB", "TiB", "PiB", "EiB")
    value, unit = float(size), 0
    while value >= 1024 and unit < len(units) - 1:
        value /= 1024
        unit += 1
    if unit == 0:
        return f"{size} B"
    return f"{value:.2f}".rstrip("0").rstrip(".") + f" {units[unit]}"


def read_batches(path: Path) -> dict[str, dict]:
    """The entries of a batches.jsonl by archive name, in the order of the file."""
    entries = {}
    for line in path.read_text().splitlines():
        if line.strip():
            entry = json.loads(line)
            entries[entry["path"].rsplit("/", 1)[-1]] = entry
    return entries


def catalog_problems(
    before_dir: Path, root: Path, changed: dict[str, tuple[int, str]]
) -> list[str]:
    """What is wrong in the catalog under `root`, given the one saved in `before_dir`.

    Only the size and sha256 of the batches in `changed` may differ, and they must be the given
    ones. `export` may have added new batches at the end. The other catalog files must agree with
    batches.jsonl.
    """
    before = read_batches(before_dir / "batches.jsonl")
    after = read_batches(root / "batches.jsonl")
    problems = [f"{name} was not in batches.jsonl" for name in changed if name not in before]
    for name, entry in before.items():
        expected = dict(entry)
        if name in changed:
            expected["byteLength"], expected["sha256"] = changed[name][0], "0x" + changed[name][1]
        if after.get(name) != expected:
            problems.append(f"batches.jsonl has {after.get(name)} for {name}, expected {expected}")
    added = [name for name in after if name not in before]
    last_block = max((entry["batchEndBlock"] for entry in before.values()), default=-1)
    if list(after) != list(before) + added or any(
        after[name]["batchStartBlock"] <= last_block for name in added
    ):
        problems.append("batches.jsonl has entries in a new order or new ones before the end")

    total = sum(entry["byteLength"] for entry in after.values())
    sums = "".join(f"{entry['sha256'][2:]}  {name}\n" for name, entry in after.items())
    if (root / "SHA256SUMS").read_text() != sums:
        problems.append("SHA256SUMS doesn't agree with batches.jsonl")
    summary = json.loads((root / "manifest.json").read_text())["batches"]
    if (summary["count"], summary["totalByteLength"]) != (len(after), total):
        problems.append(
            f"manifest.json has {summary}, expected {len(after)} batches, {total} bytes"
        )
    html = (root / "index.html").read_text()
    if f"<strong>{format_byte_size(total)}</strong>" not in html:
        problems.append(f"index.html doesn't show the total size {format_byte_size(total)}")
    problems += [
        f"index.html doesn't show the sha256 of {name}"
        for name, (_, sha256) in changed.items()
        if f"0x{sha256[:16]}..." not in html
    ]
    return problems


def with_retries(what: str, action, pause: float):
    """Runs `action`, trying again after an I/O error."""
    for attempt in range(1, ATTEMPTS + 1):
        try:
            return action()
        except (OSError, http.client.HTTPException) as error:
            if attempt == ATTEMPTS:
                raise Failure(f"{what} failed {ATTEMPTS} times, the last one with: {error}")
            log(f"{what} failed ({error}), trying again")
            time.sleep(pause)


class Recompressor:
    def __init__(self, args: argparse.Namespace) -> None:
        with open(args.config, "rb") as file:
            config = tomllib.load(file)
        out_root = Path(config.get("out_root", DEFAULT_OUT_ROOT))
        self.root = out_root / config["network"]
        self.batches = self.root / "exports" / "batches"
        self.work = args.work_dir or out_root / "recompress"
        self.staging = self.work / "staging"
        self.old = self.work / "old"
        self.snapshots = self.work / "catalog"
        self.journal = self.work / "state.jsonl"
        self.lock_file = args.lock_file or out_root / ".export-publish.lock"
        self.public_url = args.public_url.rstrip("/")
        cli = [args.cli, "--config", str(args.config)]
        self.export_command = shlex.split(args.export_command or "") or [cli[0], "export", *cli[1:]]
        self.publish_command = shlex.split(args.publish_command or "") or [
            cli[0],
            "publish-r2",
            *cli[1:],
        ]
        self.args = args
        # Only `publish-r2` gets the R2 credentials.
        self.plain_env = {k: v for k, v in os.environ.items() if not k.startswith("AWS_")}
        self.signalled = False
        self.records = self.load_journal()
        self.bytes_before = self.bytes_after = 0

    # Journal

    def load_journal(self) -> dict[str, dict]:
        """The last staged archive of each batch, and whether it was verified on the public URL."""
        records: dict[str, dict] = {}
        if not self.journal.exists():
            return records
        lines = self.journal.read_text().splitlines()
        for number, line in enumerate(lines, 1):
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                if number == len(lines):
                    break  # The run died while it wrote the last line.
                raise Failure(f"{self.journal} line {number} is not JSON")
            if entry["event"] == "staged":
                records[entry["batch"]] = entry | {"verified": False}
            elif entry["event"] == "verified" and entry["batch"] in records:
                records[entry["batch"]]["verified"] = True
        return records

    def record(self, event: str, name: str, **fields) -> None:
        entry = {
            "at": f"{datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ}",
            "event": event,
            "batch": name,
        }
        with open(self.journal, "a") as file:
            file.write(json.dumps(entry | fields) + "\n")
            file.flush()
            os.fsync(file.fileno())

    # What there is to do

    def archives(self) -> list[str]:
        names = [entry.name for entry in os.scandir(self.batches) if ARCHIVE_NAME.match(entry.name)]
        return sorted(names, key=lambda name: int(ARCHIVE_NAME.match(name)[1]))

    def survey(self) -> tuple[list[str], list[str], int]:
        """The archives to recompress, the ones an earlier run swapped without finishing (they
        still need `export`, `publish-r2` or the public check), and how many are done."""
        todo, unfinished, done = [], [], 0
        for name in self.archives():
            path = self.batches / name
            window, _ = frame_header(path)
            record = self.records.get(name)
            if window > WINDOW_BYTES:
                raise Failure(f"{name} declares a {window} byte window, which needs `--long`")
            if window < WINDOW_BYTES:
                todo.append(name)
            elif record is None or record["verified"]:
                done += 1
            elif record["newSize"] == path.stat().st_size:
                unfinished.append(name)
            else:
                raise Failure(f"{name} has a 128 MiB window but is not the archive staged for it")
        if self.args.only:
            only = {name.removesuffix(".tar.zst") + ".tar.zst" for name in self.args.only}
            if unknown := sorted(only - set(self.archives())):
                raise Failure(f"no such archives: {', '.join(unknown)}")
            todo = [name for name in todo if name in only]
        return todo, unfinished, done

    def staged_is_valid(self, name: str) -> bool:
        """True if the archive staged for a batch is still the recompression of the one in place."""
        record, staged, old = self.records.get(name), self.staging / name, self.batches / name
        if record is None or not staged.is_file() or not old.is_file():
            return False
        return (staged.stat().st_size, old.stat().st_size, old.stat().st_mtime_ns) == (
            record["newSize"],
            record["oldSize"],
            record["oldMtimeNs"],
        )

    def clean_staging(self) -> None:
        """Removes what an interrupted run left in the staging directory."""
        for name in os.listdir(self.staging):
            if not self.staged_is_valid(name):
                log(f"removing leftover {self.staging / name}")
                os.unlink(self.staging / name)

    # Stage

    def stage(self, name: str, entry: dict | None) -> None:
        """Recompresses one archive into the staging directory and checks the result.

        The archive in place must be the one in the catalog. The new one must hold the same tar,
        be a single frame with a 128 MiB window and a checksum, pass `zstd -t` with no flags, and
        have a size within the expected range of the old one.
        """
        started = time.monotonic()
        old = self.batches / name
        before = old.stat()
        old_sha256 = file_sha256(old)
        if entry is None or (entry["byteLength"], entry["sha256"]) != (
            before.st_size,
            "0x" + old_sha256,
        ):
            raise Failure(f"{name} is not the archive that batches.jsonl describes: {entry}")

        part = self.staging / f"{name}.part"
        tar_digest, tar_size = recompress(old, part)
        if tar_sha256(part) != (tar_digest, tar_size):
            raise Failure(f"{part} doesn't decompress to the tar of {name}")
        frames, window, check = zstd_list(part)
        if (frames, window, check) != (1, WINDOW_BYTES, "XXH64") or frame_header(part) != (
            WINDOW_BYTES,
            True,
        ):
            raise Failure(
                f"{part} has {frames} frames, a {window} byte window and checksum {check}"
            )
        test = subprocess.run(["zstd", "-t", str(part)], capture_output=True, text=True)
        if test.returncode:
            raise Failure(f"`zstd -t {part}` failed: {test.stderr.strip()}")
        new_size = part.stat().st_size
        ratio = new_size / before.st_size
        if not self.args.min_ratio <= ratio <= self.args.max_ratio:
            raise Failure(
                f"{name} went from {before.st_size} to {new_size} bytes ({ratio:.1%}), outside "
                f"{self.args.min_ratio:.0%} to {self.args.max_ratio:.0%}"
            )
        now = old.stat()
        if (now.st_ino, now.st_size, now.st_mtime_ns) != (
            before.st_ino,
            before.st_size,
            before.st_mtime_ns,
        ):
            raise Failure(f"{name} changed while it was recompressed")

        os.chmod(part, stat.S_IMODE(before.st_mode))
        if (part.stat().st_uid, part.stat().st_gid) != (before.st_uid, before.st_gid):
            os.chown(part, before.st_uid, before.st_gid)
        new_sha256 = file_sha256(part)
        os.rename(part, self.staging / name)
        fsync_dir(self.staging)
        fields = {
            "oldSize": before.st_size,
            "oldMtimeNs": before.st_mtime_ns,
            "oldSha256": old_sha256,
            "tarSize": tar_size,
            "tarSha256": tar_digest,
            "newSize": new_size,
            "newSha256": new_sha256,
        }
        self.record("staged", name, **fields)
        self.records[name] = fields | {"verified": False}
        log(
            f"staged {name}: {before.st_size:,} to {new_size:,} bytes ({ratio:.1%}) "
            f"in {time.monotonic() - started:.1f} s"
        )

    # Commit

    @contextmanager
    def lock(self):
        """Holds the lock of the exporter and publisher units, as `flock` does."""
        fd = os.open(self.lock_file, os.O_RDONLY | os.O_CREAT, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield fd
        finally:
            os.close(fd)

    def run_command(self, command: list[str], lock: int, env: dict[str, str]) -> int:
        """Runs `export` or `publish-r2`. The child inherits the lock, so the units can't start
        while it runs even if this script dies. It gets its own session, so a Ctrl-C reaches only
        this script, which finishes the commit."""
        started = time.monotonic()
        try:
            code = subprocess.run(
                command, env=env, pass_fds=(lock,), start_new_session=True
            ).returncode
        except OSError as error:
            log(f"couldn't run `{shlex.join(command)}`: {error}")
            return 127
        log(f"`{shlex.join(command)}` exited with {code} after {time.monotonic() - started:.0f} s")
        return code

    def rebuild_catalog(
        self, lock: int, snapshot: Path, changed: dict[str, tuple[int, str]]
    ) -> list[str]:
        """Runs `export` and returns what is wrong with the catalog it wrote, if anything."""
        code = self.run_command(self.export_command, lock, self.plain_env)
        if code:
            return [f"`export` exited with {code}"]
        try:
            return catalog_problems(snapshot, self.root, changed)
        except (KeyError, TypeError, ValueError, OSError) as error:
            return [f"couldn't read the catalog: {error!r}"]

    def check_ready(self, name: str, catalog: dict[str, dict]) -> None:
        """Fails unless the archive in place and the staged one are as they were when staged."""
        record, kept = self.records[name], self.old / name
        if (
            not self.staged_is_valid(name)
            or file_sha256(self.staging / name) != record["newSha256"]
        ):
            raise Failure(f"{name} or its staged archive changed since it was staged")
        entry = catalog.get(name) or {}
        if (entry.get("byteLength"), entry.get("sha256")) != (
            record["oldSize"],
            "0x" + record["oldSha256"],
        ):
            raise Failure(f"batches.jsonl no longer describes the old {name}: {entry}")
        if kept.exists() and not kept.samefile(self.batches / name):
            raise Failure(f"{kept} exists and is not the archive in place")

    def swap(self, name: str) -> None:
        """Keeps the old archive and puts the staged one in its place. The name exists at every
        moment, so `export` never sees the batch as missing and rebuilds it."""
        if not (self.old / name).exists():
            os.link(self.batches / name, self.old / name)
        os.replace(self.staging / name, self.batches / name)
        self.record("swapped", name)

    def roll_back(self, names: list[str], snapshot: Path, lock: int) -> None:
        """Puts the old archives back, keeps the new ones staged and rebuilds the catalog."""
        for name in names:
            if not (self.staging / name).exists():
                os.link(self.batches / name, self.staging / name)
            os.replace(self.old / name, self.batches / name)
            self.record("rolled_back", name)
        for directory in (self.batches, self.old, self.staging):
            fsync_dir(directory)
        problems = self.rebuild_catalog(lock, snapshot, {})
        if problems:
            log(
                "the catalog is still wrong after putting the old archives back:\n  "
                + "\n  ".join(problems)
            )
        else:
            log(f"put {len(names)} old archives back, and the catalog is the one from before")

    def snapshot_catalog(self, first: str) -> Path:
        """Copies the catalog and its cache, as they are before a chunk, to a new directory."""
        prefix = f"{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}-{first.removesuffix('.tar.zst')}-"
        snapshot = Path(tempfile.mkdtemp(prefix=prefix, dir=self.snapshots))
        for name in (*CATALOG_FILES, CATALOG_CACHE):
            shutil.copy2(self.root / name, snapshot / Path(name).name)
        return snapshot

    def publish(self, lock: int) -> None:
        """Runs `publish-r2` and checks that the public catalog is the local one."""
        for attempt in range(1, ATTEMPTS + 1):
            if self.run_command(self.publish_command, lock, dict(os.environ)) == 0:
                break
            if attempt == ATTEMPTS:
                raise Failure(
                    "`publish-r2` keeps failing. The local archives and catalog agree, so the next "
                    "publisher run or a rerun of this script finishes the upload."
                )
            time.sleep(self.args.retry_pause)

        def compare() -> None:
            for name in CATALOG_FILES:
                with self.open_public(name) as response:
                    if response.read() != (self.root / name).read_bytes():
                        raise OSError(f"the public {name} is not the local one")

        with_retries("checking the public catalog", compare, self.args.retry_pause)

    def commit(self, names: list[str]) -> bool:
        """Swaps a chunk in, rebuilds the catalog and publishes, all under the lock, and then
        checks the public archives. Returns False if a stop was requested before it started."""
        changed = {
            name: (self.records[name]["newSize"], self.records[name]["newSha256"]) for name in names
        }
        waiting = time.monotonic()
        with self.lock() as lock:
            if self.stop_requested():
                log(f"stopping as requested, with {len(names)} archives left for the next run")
                return False
            started = time.monotonic()
            snapshot = self.snapshot_catalog(names[0])
            catalog = read_batches(snapshot / "batches.jsonl")
            # A chunk left by an earlier run is already in place.
            to_swap = [
                name for name in names if frame_header(self.batches / name)[0] != WINDOW_BYTES
            ]
            for name in to_swap:
                self.check_ready(name, catalog)
            try:
                for name in to_swap:
                    self.swap(name)
                for directory in (self.batches, self.old, self.staging):
                    fsync_dir(directory)
            except BaseException:
                # The catalog has to describe the archives in place before the lock is released.
                # Otherwise the publisher could upload a new archive with its old checksum.
                self.run_command(self.export_command, lock, self.plain_env)
                raise

            problems = self.rebuild_catalog(lock, snapshot, changed)
            if problems:
                log("the catalog is not the expected one:\n  " + "\n  ".join(problems))
                if to_swap:
                    self.roll_back(to_swap, snapshot, lock)
                raise Failure(f"stopped before publishing {names[0]} to {names[-1]}")

            self.publish(lock)
            for name in names:
                self.record("published", name)
            log(
                f"published {len(names)} batches, {names[0]} to {names[-1]}: waited "
                f"{started - waiting:.0f} s for the lock and held it for "
                f"{time.monotonic() - started:.0f} s"
            )
        self.verify(names)
        return True

    # Public checks

    def open_public(self, relative: str):
        request = urllib.request.Request(
            f"{self.public_url}/{relative}", headers={"User-Agent": USER_AGENT}
        )
        return urllib.request.urlopen(request, timeout=120)

    def verify(self, names: list[str]) -> None:
        """Downloads each archive from the public URL and checks its size and sha256."""
        started = time.monotonic()
        for name in names:
            record = self.records[name]

            def download() -> None:
                digest, size = hashlib.sha256(), 0
                with self.open_public(f"exports/batches/{name}") as response:
                    while data := response.read(READ_SIZE):
                        digest.update(data)
                        size += len(data)
                if (size, digest.hexdigest()) != (record["newSize"], record["newSha256"]):
                    raise OSError(f"got {size} bytes with sha256 {digest.hexdigest()}")

            with_retries(f"checking the public {name}", download, self.args.retry_pause)
            self.record("verified", name)
            record["verified"] = True
            self.bytes_before += record["oldSize"]
            self.bytes_after += record["newSize"]
        log(f"verified {len(names)} public archives in {time.monotonic() - started:.0f} s")

    # Guard rails

    def stop_requested(self) -> bool:
        return self.signalled or (self.work / "STOP").exists()

    def memory_problems(self) -> list[str]:
        """Why the host is too short on memory to stage another batch, if it is."""
        problems = []
        try:
            lines = Path("/proc/meminfo").read_text().splitlines()
            kib = {line.split(":")[0]: int(line.split()[1]) for line in lines}
            pressure = Path("/proc/pressure/memory").read_text()
        except OSError:
            return problems
        available, swap = kib["MemAvailable"] / 2**20, (kib["SwapTotal"] - kib["SwapFree"]) / 2**20
        stalled = float(re.search(r"^some avg10=([\d.]+)", pressure, re.M)[1])
        if available < self.args.min_available_gib:
            problems.append(f"{available:.1f} GiB of memory available")
        if swap > self.args.max_swap_gib:
            problems.append(f"{swap:.1f} GiB of swap in use")
        if stalled > self.args.max_memory_pressure:
            problems.append(f"memory pressure at {stalled:.0f}%")
        return problems

    def wait_for_memory(self) -> None:
        announced = None
        while (problems := self.memory_problems()) and not self.stop_requested():
            if announced is None or time.monotonic() - announced > 300:
                log("waiting: " + ", ".join(problems))
                announced = time.monotonic()
            time.sleep(15)

    # Run

    def run(self) -> None:
        todo, unfinished, done = self.survey()
        pending = sum((self.batches / name).stat().st_size for name in todo)
        log(
            f"{len(todo)} archives to recompress ({pending:,} bytes), {len(unfinished)} swapped by "
            f"an earlier run and not verified, {done} done"
        )
        if self.args.dry_run:
            for name in todo:
                print(f"would recompress {name} ({(self.batches / name).stat().st_size:,} bytes)")
            for name in unfinished:
                print(f"would run export and publish-r2 for {name}, and check it on the public URL")
            return
        if not todo and not unfinished:
            return

        if shutil.which("zstd") is None:
            raise Failure("the zstd CLI is not installed")
        for directory in (self.staging, self.old, self.snapshots):
            directory.mkdir(parents=True, exist_ok=True)
        if self.work.stat().st_dev != self.batches.stat().st_dev:
            raise Failure(f"{self.work} is not on the filesystem of {self.batches}")
        self.clean_staging()

        size = self.args.chunk_size
        for start in range(0, len(unfinished), size):
            if not self.commit(unfinished[start : start + size]):
                return

        chunk: list[str] = []
        catalog: dict[str, dict] = {}
        for name in todo:
            self.wait_for_memory()
            if self.stop_requested():
                log(
                    f"stopping as requested, with {len(chunk)} staged archives left for the "
                    "next run"
                )
                return
            if not chunk:
                free = shutil.disk_usage(self.work).free / 2**30
                if free < self.args.min_free_gib:
                    raise Failure(f"only {free:.0f} GiB free in {self.work}")
                catalog = read_batches(self.root / "batches.jsonl")
            if not self.staged_is_valid(name):
                self.stage(name, catalog.get(name))
            chunk.append(name)
            if len(chunk) == size:
                if not self.commit(chunk):
                    return
                chunk = []
        if chunk:
            self.commit(chunk)

    def summary(self) -> None:
        if self.bytes_before:
            log(
                f"recompressed {self.bytes_before:,} bytes into {self.bytes_after:,} "
                f"({self.bytes_after / self.bytes_before:.1%}) in this run"
            )


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Recompress the batch archives of a stateless-inputs dataset with a 128 MiB "
        "zstd window."
    )
    parser.add_argument(
        "--config",
        required=True,
        type=Path,
        help="config of the exporter and publisher; `out_root` and `network` are read from it",
    )
    parser.add_argument(
        "--public-url",
        required=True,
        help="public URL of the network's dataset, e.g. https://<public-host>/testnets/sepolia",
    )
    parser.add_argument("--cli", default="/usr/local/bin/witness-generator-spec-cli")
    parser.add_argument("--export-command", help="default: <cli> export --config <config>")
    parser.add_argument("--publish-command", help="default: <cli> publish-r2 --config <config>")
    parser.add_argument(
        "--work-dir",
        type=Path,
        help="where staged and old archives go, on the filesystem of the archives "
        "(default: <out_root>/recompress)",
    )
    parser.add_argument("--lock-file", type=Path, help="default: <out_root>/.export-publish.lock")
    parser.add_argument(
        "--chunk-size", type=int, default=25, help="batches per export and publish (default: 25)"
    )
    parser.add_argument(
        "--only", nargs="+", metavar="BATCH", help="recompress only these, e.g. 12271000-12271099"
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="list what a run would do and touch nothing"
    )
    parser.add_argument(
        "--min-ratio",
        type=float,
        default=0.20,
        help="smallest new/old size accepted (default: 0.20)",
    )
    parser.add_argument(
        "--max-ratio",
        type=float,
        default=0.40,
        help="largest new/old size accepted (default: 0.40)",
    )
    parser.add_argument(
        "--min-available-gib", type=float, default=4.0, help="wait while less memory is available"
    )
    parser.add_argument(
        "--max-swap-gib", type=float, default=10.0, help="wait while more swap is in use"
    )
    parser.add_argument(
        "--max-memory-pressure",
        type=float,
        default=10.0,
        help="wait while `some avg10` of memory pressure is higher",
    )
    parser.add_argument(
        "--min-free-gib",
        type=float,
        default=20.0,
        help="stop when the work directory has less free",
    )
    parser.add_argument(
        "--retry-pause",
        type=float,
        default=30.0,
        help="seconds between retries of a publish or download",
    )
    args = parser.parse_args(argv)
    if args.chunk_size < 1:
        parser.error("--chunk-size must be at least 1")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        recompressor = Recompressor(args)

        def request_stop(signum, _frame) -> None:
            recompressor.signalled = True
            log(f"got {signal.Signals(signum).name}; stopping after the step in progress")

        handlers = {
            number: signal.signal(number, request_stop)
            for number in (signal.SIGTERM, signal.SIGINT)
        }
        try:
            recompressor.run()
        finally:
            recompressor.summary()
            for number, handler in handlers.items():
                signal.signal(number, handler)
    except Failure as failure:
        log(f"error: {failure}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
