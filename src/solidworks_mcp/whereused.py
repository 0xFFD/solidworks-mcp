"""Where a file is used, from the lists of references in the files themselves.

SolidWorks reads that list out of a file without opening it, in a few milliseconds. The lists of all models and drawings
under the allowed folders, turned round, say which assemblies, drawings and derived parts a change reaches. Nothing here
talks to SolidWorks: whoever calls gives a reader.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Collection, Iterable
from pathlib import Path
from typing import Any, NamedTuple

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


def located(parent: Path, stored: Path) -> tuple[Path, bool]:
    """Where a file is that another one refers to, and whether it was found by its name only: files that were moved
    together still hold the old paths, and SolidWorks then takes the one beside the parent."""
    beside = parent.parent / stored.name
    if key(beside) != key(stored) and not stored.exists() and beside.exists():
        return beside, True
    return stored, False


def users(target: Path, references: dict[Path, References | None]) -> list[dict[str, Any]]:
    """The files that use one, directly or through others: {file, kind, direct, via}. `via` are the files (or the
    sub-assemblies kept inside the file) through which it is used."""
    used_by: dict[str, dict[Path, dict[str, Any]]] = {}
    for f, refs in references.items():
        if refs is None:
            continue
        for stored in [*refs.files, *refs.inside]:
            where, by_name = located(f, stored)
            use = used_by.setdefault(key(where), {}).setdefault(f, {"direct": False, "via": []})
            if stored in refs.files:
                use["direct"] = True
            else:
                use["via"] = [f"{n} (kept inside {f.name})" for n in refs.kept]
            if by_name:
                use["by_name"] = True
    out: dict[str, dict[str, Any]] = {}
    seen, todo = {key(target)}, [target]
    while todo:
        used = todo.pop(0)
        for f, use in used_by.get(key(used), {}).items():
            row = out.setdefault(key(f), {"file": f, "kind": KINDS[f.suffix.lower()], "direct": False, "via": []})
            if used is target:
                row.update(direct=use["direct"], via=list(use["via"]))
                if "by_name" in use:
                    row["by_name"] = True
            elif used.name not in row["via"]:
                row["via"].append(used.name)
            if key(f) not in seen:
                seen.add(key(f))
                todo.append(f)
    out.pop(key(target), None)  # files can refer to each other in a circle
    return sorted(({k: v for k, v in r.items() if v != []} for r in out.values()), key=lambda r: (not r["direct"], list(KINDS.values()).index(r["kind"]), key(r["file"])))
