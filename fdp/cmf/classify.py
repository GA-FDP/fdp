"""Does a path look like data or code? For hints and guards only: fdp never
moves a file into git or into data by itself."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

from . import CmfError
from .repo import config_get

DEFAULT_LARGE = 10 * 1024 ** 2      # git config fdp.largeFile
SMALL_DATA = 100 * 1024             # data and table types below this are fixtures
BINARY_MIN = 1024 ** 2              # binaries below this are icons, logos, ...
SNIFF = 8000                        # git's binary test: a NUL in the first 8000 bytes
MAX_WALK = 10_000                   # a directory with more files than this is data

DATA_EXTS = frozenset("""
    .h5 .hdf5 .he5 .hdf .nc .nc4 .cdf .parquet .feather .arrow .npy .npz .mat
    .fits .fit .fts .pkl .pickle .joblib .pt .pth .ckpt .onnx .safetensors .h5ad
    .tfrecord .sqlite .sqlite3 .db .root .tif .tiff .bin .dat .raw .gz .bz2 .xz
    .zst .zip .tar .tgz .7z
""".split())
TABLE_EXTS = frozenset(".csv .tsv .jsonl .ndjson".split())
CODE_EXTS = frozenset("""
    .py .pyx .pyi .ipynb .m .jl .r .c .h .cc .cpp .cxx .hpp .f .for .f77 .f90 .f95
    .sh .bash .zsh .pro .js .ts .java .rs .go .lua .pl .md .rst .txt .tex .bib
    .yaml .yml .toml .json .cfg .ini .sql .cmake .mk .html .css
""".split())

_SIZE = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*([kmgt]?)b?", re.I)


@dataclass(frozen=True)
class Verdict:
    kind: str        # "data", "code" (a code or text file type) or "other"
    reason: str      # why, for messages; empty for "other"
    size: int        # bytes (a directory: its files' total, as far as it was walked)


def human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} B" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def parse_size(text: str) -> int:
    m = _SIZE.fullmatch(text.strip())
    if not m:
        raise CmfError(f"not a size: {text!r} (use e.g. 500K, 10M, 1G)")
    n = int(float(m.group(1)) * 1024 ** " kmgt".index(m.group(2).lower() or " "))
    if n <= 0:
        raise CmfError(f"not a size: {text!r} (must be more than 0)")
    return n


def large_file_bytes(repo) -> int:
    raw = config_get(repo, "fdp.largeFile")
    if raw is None:
        return DEFAULT_LARGE
    try:
        return parse_size(raw)
    except CmfError as exc:
        raise CmfError(f"git config fdp.largeFile: {exc}") from None


def _head(path: Path) -> bytes:
    try:
        with open(path, "rb") as f:
            return f.read(SNIFF)
    except OSError:
        return b""


def classify_content(name: str, size: int, head, large: int = DEFAULT_LARGE) -> Verdict:
    """The verdict for a file called name of size bytes; head() returns its
    first SNIFF bytes and is called only when the binary test is needed."""
    ext = Path(name).suffix.lower()
    if size >= large:
        return Verdict("data", human(size), size)
    if ext in DATA_EXTS and size >= SMALL_DATA:
        return Verdict("data", f"{ext} file, {human(size)}", size)
    if ext in TABLE_EXTS and size >= SMALL_DATA:
        return Verdict("data", f"{ext} table, {human(size)}", size)
    if ext in CODE_EXTS:
        return Verdict("code", f"{ext} file", size)
    if size >= BINARY_MIN and b"\0" in head():
        return Verdict("data", f"binary, {human(size)}", size)
    return Verdict("other", "", size)


def _classify_file(path: Path, large: int) -> Verdict:
    return classify_content(path.name, path.lstat().st_size, lambda: _head(path), large)


def _classify_dir(path: Path, large: int) -> Verdict:
    if path.suffix.lower() == ".zarr":
        return Verdict("data", "Zarr store", 0)
    total, count, inner = 0, 0, None
    for dirpath, dirnames, filenames in os.walk(path):
        dirnames[:] = [d for d in dirnames if d not in (".git", ".dvc")]
        dirnames[:] = [d for d in dirnames if not os.path.islink(os.path.join(dirpath, d))]
        for d in dirnames:
            if d.lower().endswith(".zarr"):
                return Verdict("data", f"holds a Zarr store ({d})", total)
        for name in filenames:
            p = Path(dirpath) / name
            if p.is_symlink():
                continue
            try:
                v = _classify_file(p, large)
            except OSError:          # gone or unreadable mid-walk
                continue
            total += v.size
            count += 1
            if v.kind == "data" and inner is None:
                inner = f"{p.relative_to(path)}: {v.reason}"
            if count > MAX_WALK:
                return Verdict("data", f"directory, over {MAX_WALK} files", total)
    if total >= large:
        return Verdict("data", f"directory, {human(total)}", total)
    if inner is not None:
        return Verdict("data", f"directory holding data ({inner})", total)
    return Verdict("other", "", total)


def classify(path, large: int = DEFAULT_LARGE) -> Verdict:
    path = Path(path)
    if path.is_symlink() or not path.exists():
        return Verdict("other", "", 0)
    if path.is_dir():
        return _classify_dir(path, large)
    return _classify_file(path, large)
