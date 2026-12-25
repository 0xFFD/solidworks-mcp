"""Where a file is used, from the lists of references in the files themselves.

SolidWorks reads that list out of a file without opening it, in a few milliseconds. The lists of all models and drawings
under the allowed folders, turned round, say which assemblies, drawings and derived parts a change reaches. Nothing here
talks to SolidWorks: whoever calls gives a reader.
"""

from __future__ import annotations

import contextlib
import os
from collections.abc import Callable, Collection, Iterable
from pathlib import Path
from typing import Any, NamedTuple

from .registry import is_network_path

KINDS = {".sldasm": "assembly", ".slddrw": "drawing", ".sldprt": "part"}  # in the order they are read in when not all can be


class References(NamedTuple):
    """The files that a document file refers to, by the paths it holds."""
    files: tuple[Path, ...] = ()
    inside: tuple[Path, ...] = ()  # used by sub-assemblies that are kept inside the file
    kept: tuple[str, ...] = ()  # the names of these sub-assemblies
    told: bool = True  # whether it is known what they use


Cache = dict[str, tuple[tuple[int, int], References | None]]


def key(path: str | Path) -> str:
    return os.path.normcase(str(path)).casefold()


class Disk:
    """Where the paths in the files lead, asked of Windows once for each folder. A document that was saved through a mapped drive
    or a junction names files by that, while the allowed folders are those it stands for. To look a network path up is to
    sign in to its server, so one that is not in an allowed folder (as written, or as it is) is left alone."""

    def __init__(self, allowed: Iterable[Path] = ()):
        self.allowed = tuple(allowed)
        self._folders: dict[str, Path | None] = {}
        self._names: dict[str, set[str]] = {}

    def asks(self, path: Path) -> bool:
        return path.is_absolute() and (not is_network_path(path) or any(r == path or r in path.parents for r in self.allowed))

    def real(self, path: str | Path) -> Path:
        """The path of a file in the folder that its own one stands for."""
        path = Path(path)
        k = key(path.parent)
        if k not in self._folders:
            self._folders[k] = None
            if self.asks(path.parent):
                with contextlib.suppress(OSError, RuntimeError):  # a drive that is gone, links in a circle
                    self._folders[k] = path.parent.resolve()
        folder = self._folders[k]
        return path if folder is None else folder / path.name

    def there(self, path: Path) -> bool | None:
        """Whether a file is there, None when that is not to be asked."""
        if not self.asks(path):
            return None
        k = key(path.parent)
        if k not in self._names:
            try:
                self._names[k] = {n.casefold() for n in os.listdir(path.parent)}
            except OSError:  # no such folder, or its server is gone, which can take long to find out
                self._names[k] = set()
        return path.name.casefold() in self._names[k]


def find(folders: Iterable[Path], skip: Collection[Path] = ()) -> list[Path]:
    """The model and drawing files in and below these folders, assemblies first and parts last."""
    left_out, out = {key(p) for p in skip}, {}
    for folder in folders:
        for at, below, names in os.walk(folder):
            below[:] = [d for d in below if key(Path(at) / d) not in left_out]
            for n in names:
                if not n.startswith("~$") and Path(n).suffix.lower() in KINDS:  # ~$ marks a file that somebody has open
                    out.setdefault(key(Path(at) / n), Path(at) / n)
    order = list(KINDS)
    return sorted(out.values(), key=lambda p: (order.index(p.suffix.lower()), key(p)))


def read(files: Iterable[Path], reader: Callable[[Path], References | None], cache: Cache, loaded: Collection[str], most: int) -> tuple[dict[Path, References | None], int]:
    """The references of each file, and how many files were left out because `most` had been read. Files that have not
    changed since they were read last are taken from the cache. Of a `loaded` one SolidWorks tells what it has in memory,
    which may never be saved, so that is not remembered."""
    out: dict[Path, References | None] = {}
    done = left = 0
    for f in files:
        try:
            s = f.stat()
        except OSError:  # gone since the folder was listed
            continue
        stamp, k = (s.st_mtime_ns, s.st_size), key(f)
        if k not in loaded and (had := cache.get(k)) and had[0] == stamp:
            out[f] = had[1]
            continue
        if done >= most:
            left += 1
            continue
        done += 1
        out[f] = reader(f)
        if k not in loaded:
            cache[k] = stamp, out[f]
    return out, left


def located(parent: Path, stored: Path, disk: Disk, loaded: Collection[str] = ()) -> list[tuple[Path, str]]:
    """Where a file may be that another one refers to, and how sure that is: '' for the place it names; 'by_name' for the one
    beside the parent when nothing is at that place, because files that were moved together still hold the old paths and
    SolidWorks then takes that one; 'ambiguous' for both when both are there, as in a folder that was copied. Which of them
    SolidWorks takes depends on how the parent is opened, and is settled when both are among the `loaded` files."""
    beside, named = parent.parent / stored.name, disk.real(stored)
    if key(disk.real(beside)) == key(named) or not disk.there(beside):
        return [(named, "")]
    if disk.there(stored) is False:
        return [(disk.real(beside), "by_name")]
    return [(named, "")] if key(parent) in loaded and key(named) in loaded else [(named, "ambiguous"), (disk.real(beside), "ambiguous")]


def users(target: Path, references: dict[Path, References | None], disk: Disk, loaded: Collection[str] = ()) -> list[dict[str, Any]]:
    """The files that use one, directly or through others: {file, kind, direct, via}. `via` are the files (or the
    sub-assemblies kept inside the file) through which it is used. by_name and ambiguous: see `located`; a file that is used
    through an ambiguous reference only is as ambiguous."""
    used_by: dict[str, dict[Path, dict[str, Any]]] = {}
    for f, refs in references.items():
        if refs is None:
            continue
        for stored in [*refs.files, *refs.inside]:
            for where, how in located(f, stored, disk, loaded):
                use = used_by.setdefault(key(where), {}).setdefault(f, {"direct": False, "via": []})
                if stored in refs.files:
                    use["direct"] = True
                else:
                    use["via"] = [f"{n} (kept inside {f.name})" for n in refs.kept]
                if how:
                    use[how] = True
    out: dict[str, dict[str, Any]] = {}
    sure, todo = {key(target)}, [target]  # what uses it for certain
    while todo:
        for f, use in used_by.get(key(todo.pop()), {}).items():
            if "ambiguous" not in use and key(f) not in sure:
                sure.add(key(f))
                todo.append(f)
    seen, todo = {key(target)}, [target]
    while todo:
        used = todo.pop(0)
        for f, use in used_by.get(key(used), {}).items():
            row = out.setdefault(key(f), {"file": f, "kind": KINDS[f.suffix.lower()], "direct": False, "via": []})
            if used is target:
                row.update(direct=use["direct"], via=list(use["via"]))
                row.update({k: True for k in ("by_name", "ambiguous") if k in use})
            elif used.name not in row["via"]:
                row["via"].append(used.name)
            if key(f) not in sure:
                row["ambiguous"] = True
            if key(f) not in seen:
                seen.add(key(f))
                todo.append(f)
    out.pop(key(target), None)  # files can refer to each other in a circle
    return sorted(({k: v for k, v in r.items() if v != []} for r in out.values()), key=lambda r: (not r["direct"], list(KINDS.values()).index(r["kind"]), key(r["file"])))
