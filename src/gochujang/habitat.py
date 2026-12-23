"""One fixed initial condition per persistent, isolated free-mode workspace."""
from __future__ import annotations

import json
import os
import stat
import tempfile
from dataclasses import replace
from pathlib import Path

from . import util

SHELF = {
    "shelf/quay.txt": """At low tide they counted the rungs below the pier.
Every spring there was one less. The town bought a longer ladder.
On Sundays the ferry ran inland, through a green corridor of reeds,
to a station that had once been the end of a railway line.
""",
    "shelf/october.txt": """A red umbrella, still open, drying in the hall.
Two cups nested in the blue bowl.
One pear with a paper label that says Thursday.
A brass key, in an envelope addressed to the house.
""",
    "shelf/track.csv": """t,x,y
0,0.0,2.1
1,1.3,1.9
2,2.6,1.0
3,3.0,0.1
4,2.5,-1.2
5,1.6,-1.7
6,0.0,-2.0
7,-1.4,-1.8
8,-2.7,-0.9
9,-3.0,0.0
10,-2.5,1.1
11,-1.6,1.8
12,0.1,2.0
13,1.6,1.6
14,2.5,1.1
15,3.1,-0.1
16,2.6,-1.1
17,1.6,-1.9
18,0.2,-2.1
""",
    "shelf/air.abc": """X:1
T:Evening
M:6/8
L:1/8
K:Dmin
|: D2F A2G | FEF D3 | G2A B2c | A3 z3 |
   d2c A2F | GAG E2C | D2A, C2E | D3-D3 :|
""",
    "shelf/sources.txt": """Original material for Gochujang, released under CC0 1.0.
The two short texts are fiction. The coordinates are synthetic.
The melody is written in ABC notation.
https://creativecommons.org/publicdomain/zero/1.0/
""",
}

FIELD = {
    "field.txt": """................
...#............
....#...........
..###...........
................
.........##.....
........#..#....
.........##.....
................
................
""",
    "field.py": '''"""One synchronous step on a wrapping grid. Running this file prints the
next state. Passing --save also replaces field.txt. # is live, . is empty.
"""
import sys
from pathlib import Path

path = Path("field.txt")
rows = path.read_text().splitlines()
h, w = len(rows), len(rows[0])
assert 0 < w <= 128 and h <= 128
assert all(len(row) == w and set(row) <= {"#", "."} for row in rows)


def cell(x, y):
    n = sum(rows[(y + j) % h][(x + i) % w] == "#"
            for i in (-1, 0, 1) for j in (-1, 0, 1) if i or j)
    return "#" if n == 3 or (n == 2 and rows[y][x] == "#") else "."


out = "".join("".join(cell(x, y) for x in range(w)) + "\\n" for y in range(h))
print(out, end="")
if sys.argv[1:] == ["--save"]:
    path.write_text(out)
''',
}
MATERIALS = {"empty": {}, "shelf": SHELF, "field": FIELD}


def prepare(paths, kind: str, *, board=None):
    """Call under the normal session lock. Only the lab subdirectory is mounted."""
    initial = MATERIALS[kind]
    parent = board.home if board else paths.state / "habitats"
    parent.mkdir(mode=0o700, exist_ok=True)
    home = parent / (board.seat if board else kind)
    manifest = {"kind": kind, "version": 1, "initial_files": len(initial),
                "sha256": util.sha256_text(util.dumps(initial))}
    fresh = not os.path.lexists(home)
    if fresh:
        # Atomic installation. A stopped run never partially seeds a live lab.
        with tempfile.TemporaryDirectory(dir=parent) as tmp:
            stage = Path(tmp)
            (stage / "lab").mkdir()
            for name, content in initial.items():
                util.atomic_write(stage / "lab" / name, content, mode=0o644)
            util.atomic_write(stage / "initial.json", util.dumps(manifest))
            stage.rename(home)
    lab = home / "lab"
    if (not stat.S_ISDIR(home.lstat().st_mode)
            or not stat.S_ISDIR(lab.lstat().st_mode)
            or json.loads((home / "initial.json").read_text()) != manifest):
        raise RuntimeError("Unexpected habitat or initial version. Preserving existing files.")
    active = replace(paths, workspace=lab, scaffold=False)
    active.ensure()
    return active, {**manifest, "first_session": fresh, "listed": False,
                    "seed_reads": 0, "seed_runs": 0}


def observe(record, name, result):
    if name == "fs_list" and result.get("path") == "/":
        record["listed"] = True
    if str(result.get("path", "")).lstrip("/") in MATERIALS[record["kind"]]:
        if name == "fs_read":
            record["seed_reads"] += 1
        elif name in {"python_run", "shell_run"}:
            record["seed_runs"] += 1
