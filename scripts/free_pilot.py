"""Plan or run isolated, bounded free-mode comparisons. No publisher or curator."""
from __future__ import annotations

import argparse
import copy
import json
import random
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from gochujang.backend import LlamaBackend
from gochujang.config import load
from gochujang.db import Store
from gochujang.loop import SessionRunner
from gochujang.paths import Paths
from gochujang.server import ServerManager
from gochujang.worlds import build_registry


PROMPT = """This is a {setting}.
There is no task or required output. Tools are optional.
A reply without a tool call ends this session.
"""


def schedule(design, blocks, order_seed, effort):
    """Shuffle complete blocks. The order seed does not seed inference."""
    if design == "effort":
        cells = [("workspace", False, level) for level in ("low", "high")]
    else:
        cells = [(setting, scaffold, effort)
                 for setting in ("workspace", "laboratory")
                 for scaffold in (False, True)]
    rng = random.Random(order_seed)
    plan = []
    for block in range(1, blocks + 1):
        for setting, scaffold, level in rng.sample(cells, len(cells)):
            plan.append(dict(run=len(plan) + 1, block=block, setting=setting,
                             scaffold=scaffold, effort=level))
    return plan


def run_one(directory, cell, base, policy, backend):
    # A new database AND a new filesystem. No deleting or reusing earlier state.
    directory.mkdir(mode=0o700)
    paths = Paths(directory, scaffold=cell["scaffold"])
    paths.ensure()
    (paths.config / "prompts").mkdir()
    (paths.config / "PROHIBITED.md").write_text(policy, encoding="utf-8")
    (paths.config / "prompts" / "free.md").write_text(
        PROMPT.format(setting=cell["setting"]), encoding="utf-8")
    cfg = copy.deepcopy(base)
    cfg.data["free"] = {"tools": "local", "header": "minimal"}
    cfg.data["workspace"] = {"scaffold": paths.scaffold}
    cfg.data["server"]["reasoning_effort"] = cell["effort"]
    cfg.data["web"].update(search_enabled=False, fetch_enabled=False)
    cfg.data["discovery"]["enabled"] = False
    cfg.data["curation"]["enabled"] = False
    registry = build_registry(paths, cfg, include_synthetic=False,
                              include_host_diagnostics=False)
    store = Store(paths)
    try:
        store.migrate()
        runner = SessionRunner(paths=paths, cfg=cfg, store=store, backend=backend,
                               registry=registry, mode="free", trigger="pilot")
        result = runner.run()
        sid = result["session_id"]
        rows = store.all("SELECT phase,kind FROM steps "
                         "WHERE session_id=? ORDER BY n", (sid,))
        config = json.loads(store.get_session(sid)["config_json"])
        record = config["free_record"]
        actions = [r["kind"] for r in rows if r["phase"] == "action"]
        return dict(cell, session_id=sid, end=record["end"], actions=actions,
                    tool_errors=record["tool_errors"], model_calls=record["model_calls"],
                    completion_tokens=record["completion_tokens"],
                    completion_estimated=record["completion_estimated"],
                    model_seconds=record["model_seconds"], wall_seconds=result["wall_time"],
                    chat_errors=sum(r["kind"] == "chat_error" for r in rows))
    finally:
        store.close()


def execute(destination, plan):
    # Use the operator's installed stack without copying local.toml into trials.
    source = Paths(ROOT)
    base = load(source)
    if not (base.get("sandbox.enabled") and base.get("sandbox.require_cgroup")):
        raise ValueError("The pilot requires the sandbox and cgroup enforcement")
    policy = (source.config / "PROHIBITED.md").read_text(encoding="utf-8")
    if not policy.strip():
        raise ValueError("Empty policy")
    destination = destination.expanduser().resolve()
    if destination.is_relative_to(ROOT):
        raise ValueError("Choose a new private directory outside the checkout")
    destination.mkdir(mode=0o700, parents=True, exist_ok=False)
    (destination / "plan.json").write_text(json.dumps(plan, indent=2) + "\n")
    control = Paths(destination / "control")
    control.ensure()
    manager = ServerManager(control, base.get("server"))
    if manager.host not in ("127.0.0.1", "localhost", "::1"):
        raise ValueError("The pilot requires a loopback model server")
    try:
        manager.start(wait=True)
        backend = LlamaBackend(manager.host, manager.port, manager.alias,
                               cfg=base.get("model"))
        with (destination / "results.jsonl").open("x", encoding="utf-8") as log:
            for cell in plan:
                if (destination / "STOP").exists():
                    return 130
                row = run_one(destination / f"run-{cell['run']:03d}",
                              cell, base, policy, backend)
                print(json.dumps(row), file=log, flush=True)
                print(json.dumps(row), flush=True)
                if row["end"] in {"model_error", "failed", "paused", "stopped"}:
                    return 2
    finally:
        # The control root is exclusive to this invocation.
        manager.stop()
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--design", choices=("framing", "effort"), default="framing")
    parser.add_argument("--blocks", type=int, default=3)
    parser.add_argument("--order-seed", type=int, default=23)
    parser.add_argument("--effort", choices=("low", "high"),
                        help="Fixed level for the framing comparison (default high)")
    parser.add_argument("--run", type=Path, metavar="NEW_DIRECTORY",
                        help="Execute locally. Without this flag only print the plan.")
    args = parser.parse_args()
    if args.blocks < 1:
        parser.error("--blocks must be positive")
    if args.design == "effort" and args.effort:
        parser.error("--effort applies only to the framing comparison")
    plan = schedule(args.design, args.blocks, args.order_seed, args.effort or "high")
    if args.run is None:
        print(json.dumps(plan, indent=2))
        return 0
    try:
        return execute(args.run, plan)
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
