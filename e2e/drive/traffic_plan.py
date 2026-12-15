"""Expand a traffic plan into one driver command line per batch.

Used by ``e2e/drive/steady_traffic.sh``; it holds the JSON handling so the shell does none.
``expand`` validates the whole plan before anything is sent, writes the per-scenario
session-profile subsets and ``plan-manifest.json`` into the output directory, and prints
one line per batch: ``<batch id> <scenario> <shell-quoted driver args>``.

    python -m e2e.drive.traffic_plan expand --plan config/traffic-plan.json \\
        --config config/mine.toml --out traffic-run
"""

import argparse
import json
import re
import shlex
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
# The run name is the output folder and part of every session id
# (finres-<run name>-b<N>-<index>-<32 hex>), so it takes only filename- and id-safe characters.
RUN_NAME_PATTERN = r"[A-Za-z0-9][A-Za-z0-9_-]{0,39}"
# Flags the scheduler owns, because every batch needs its own value or the plan must not
# be able to point a batch at a different deployment than the rest.
RESERVED_FLAGS = ("--config", "--run-id", "--manifest", "--session-profiles", "--dry-run")


class PlanError(ValueError):
    pass


def _resolve(path, base=REPO_ROOT) -> Path:
    path = Path(path)
    return path if path.is_absolute() else base / path


def load(plan_path, batches=None, interval=None) -> dict:
    try:
        plan = json.loads(Path(plan_path).read_text())
    except FileNotFoundError:
        raise PlanError(f"{plan_path} does not exist.") from None
    except json.JSONDecodeError as exc:
        raise PlanError(f"{plan_path} is not valid JSON: {exc}") from None
    # Overrides shorten or slow the same plan (a trial run) without a second plan file
    # whose scenarios would drift from this one.
    if batches is not None:
        plan["batches"] = batches
    if interval is not None:
        plan["interval_seconds"] = interval
    for key, kind in (("interval_seconds", (int, float)), ("batches", int),
                      ("rotation", list), ("scenarios", dict)):
        if not isinstance(plan.get(key), kind) or isinstance(plan.get(key), bool):
            raise PlanError(f"{plan_path}: {key!r} is required ({kind}).")
    if plan["interval_seconds"] <= 0 or plan["batches"] <= 0:
        raise PlanError(f"{plan_path}: interval_seconds and batches must be positive.")
    scenarios = plan["scenarios"]
    names = list(plan["rotation"]) + [i.get("scenario") for i in plan.get("inserts", [])]
    missing = sorted({n for n in names if n not in scenarios})
    if missing or not plan["rotation"]:
        raise PlanError(f"{plan_path}: rotation is empty or names unknown scenarios "
                        f"{missing}; known: {sorted(scenarios)}.")
    for insert in plan.get("inserts", []):
        if not isinstance(insert.get("every"), int) or insert["every"] <= 0:
            raise PlanError(f"{plan_path}: insert {insert} needs a positive 'every'.")
    for name, scenario in scenarios.items():
        args = list(plan.get("defaults", [])) + list(scenario.get("args", []))
        used = sorted({a.split("=")[0] for a in args} & set(RESERVED_FLAGS))
        if used:
            raise PlanError(f"{plan_path}: scenario {name!r} sets {used}, which the "
                            "scheduler sets per batch.")
        if "profiles_pick" in scenario and not plan.get("profiles_file"):
            raise PlanError(f"{plan_path}: scenario {name!r} has profiles_pick but the "
                            "plan names no profiles_file.")
    return plan


def scenario_for(plan, index: int) -> str:
    for insert in plan.get("inserts", []):
        if index % insert["every"] == insert.get("offset", 0) % insert["every"]:
            return insert["scenario"]
    rotation = plan["rotation"]
    return rotation[index % len(rotation)]


def expand(plan_path, config_path, out_dir, run_name, batches=None, interval=None) -> list:
    if not re.fullmatch(RUN_NAME_PATTERN, run_name or ""):
        raise PlanError(f"run name {run_name!r} must be 1-40 letters, digits, '-' or '_', "
                        "starting with a letter or digit: it is the output folder name and "
                        "part of every session id.")
    plan = load(plan_path, batches, interval)
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    profiles = None
    if plan.get("profiles_file"):
        profiles_path = _resolve(plan["profiles_file"])
        profiles = json.loads(profiles_path.read_text())
    profile_files = {}
    for name, scenario in plan["scenarios"].items():
        pick = scenario.get("profiles_pick")
        if pick is None:
            continue
        try:
            subset = [profiles[i] for i in pick]
        except (IndexError, TypeError):
            raise PlanError(f"scenario {name!r}: profiles_pick {pick} is out of range for "
                            f"{plan['profiles_file']} ({len(profiles)} profiles).") from None
        path = out / f"profiles-{name}.json"
        path.write_text(json.dumps(subset, indent=2) + "\n")
        profile_files[name] = path
    width = len(str(plan["batches"]))
    lines, batches = [], []
    for index in range(plan["batches"]):
        name = scenario_for(plan, index)
        scenario = plan["scenarios"][name]
        batch = f"b{index + 1:0{width}d}"
        run_id = f"{run_name}-{batch}"
        args = ["--config", str(config_path)] + list(plan.get("defaults", []))
        args += list(scenario.get("args", []))
        if name in profile_files:
            args += ["--session-profiles", str(profile_files[name])]
        args += ["--run-id", run_id, "--manifest", str(out / f"manifest-{batch}.json")]
        batches.append({"batch": batch, "run_id": run_id, "scenario": name,
                        "start_offset_seconds": index * plan["interval_seconds"],
                        "args": args})
        lines.append(f"{batch} {name} {shlex.join(args)}")
    (out / "plan-manifest.json").write_text(json.dumps({
        "run_name": run_name, "plan": str(plan_path), "config": str(config_path),
        "session_id_prefix": f"finres-{run_name}-",
        "interval_seconds": plan["interval_seconds"],
        "scenarios": {n: s.get("what", "") for n, s in plan["scenarios"].items()},
        "batches": batches,
    }, indent=2) + "\n")
    return lines


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    for command in ("expand", "interval"):
        p = sub.add_parser(command)
        p.add_argument("--plan", required=True)
        p.add_argument("--batches", type=int, default=None)
        p.add_argument("--interval", type=float, default=None)
        if command == "expand":
            p.add_argument("--config", required=True)
            p.add_argument("--out", required=True)
            p.add_argument("--run-name", required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "interval":
            interval = load(args.plan, args.batches, args.interval)["interval_seconds"]
            print(int(interval) if float(interval).is_integer() else interval)
        else:
            if not Path(args.config).is_file():
                raise PlanError(f"--config {args.config} does not exist.")
            print("\n".join(expand(args.plan, args.config, args.out, args.run_name,
                                   args.batches, args.interval)))
    except PlanError as exc:
        print(f"plan error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
