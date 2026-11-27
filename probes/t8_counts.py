"""T8: the capture measurement table, counts only, read from the capture state (plan: T8).

Prints the fixed-column table that tests/test_capture_table.py validates. Reads only metadata and counters: snapshot.json
(host, chunks, unreadable), result-*.json (token counts, seconds, proposal and dropped counts), candidate host fields,
decision kinds and cursor hosts. Never prints a candidate, a record name or transcript text.

The runs recorded wall time and peak memory only in last-run.json, which each run replaced. wall_seconds is therefore
a lower bound: the unrounded sum of the model's own per-piece seconds, rounded down (a run asks one piece at a time).
--server-peak-mb is passed in. --skipped-at runs discovery at that time with the agent's own window (3 days, idle
30 minutes) once per host.
"""

import argparse
import math
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from memsync.capture import state, transcripts  # noqa: E402
from memsync.capture.exclude import Exclusions  # noqa: E402

COLUMNS = ["host", "eligible", "skipped", "snapshots", "chunks", "pieces", "split", "quarantined", "unreadable", "proposals",
           "dropped", "candidates", "accepted", "rejected", "prompt_tokens", "eval_tokens", "model_seconds", "wall_seconds",
           "server_peak_mb"]
HOSTS = ["claude", "codex"]
DIRS = {"claude": ".claude", "codex": ".codex"}


def skipped_by_host(home: Path, at: float) -> dict[str, int]:
    out = {}
    for host in HOSTS:
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / DIRS[host]).symlink_to(home / DIRS[host])
            _, skipped = transcripts.discover(Path(tmp), at, 3 * 86400, 30 * 60, Exclusions())
            out[host] = sum(skipped.values())
    return out


def counts(lay: state.Layout) -> dict[str, dict[str, int]]:
    rows = {h: {c: 0 for c in COLUMNS[1:]} for h in HOSTS}
    seconds = {h: 0.0 for h in HOSTS}
    for path in sorted(lay.cursors.glob("*.json")):
        rows[state.read_json(path)["host"]]["eligible"] += 1
    for sdir in sorted(p for p in lay.snapshots.glob("*/*") if (p / "snapshot.json").exists()):
        meta = state.read_json(sdir / "snapshot.json")
        row = rows[meta["host"]]
        row["snapshots"] += 1
        row["chunks"] += len(meta["chunks"])
        row["unreadable"] += len(meta.get("unreadable", ()))
        row["quarantined"] += (sdir / "quarantine.json").exists()
        failed = sorted(sdir.glob("failed-*.json"))
        row["split"] += len(failed) - (sdir / "quarantine.json").exists()
        row["pieces"] += len(failed)
        for result in sorted(sdir.glob("result-*.json")):
            r = state.read_json(result)
            row["pieces"] += 1
            row["proposals"] += len(r["proposals"])
            row["dropped"] += sum(r["dropped"].values())
            row["prompt_tokens"] += r["prompt_eval_count"]
            row["eval_tokens"] += r["eval_count"]
            row["model_seconds"] += int(round(r["seconds"]))
            seconds[meta["host"]] += r["seconds"]
    host_of = {}
    for path in sorted(lay.candidates.glob("*.json")):
        c = state.read_json(path)
        host_of[c["id"]] = c["host"]
        rows[c["host"]]["candidates"] += 1
    for path in sorted(lay.decisions.glob("*.json")):
        d = state.read_json(path)
        rows[host_of[d["id"]]]["accepted" if d["decision"].startswith("accept") else "rejected"] += 1
    for host in HOSTS:
        rows[host]["wall_seconds"] = math.floor(seconds[host])
    return rows


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--state", type=Path, default=Path("~/.memu/silex").expanduser())
    p.add_argument("--home", type=Path, default=Path.home())
    p.add_argument("--skipped-at", type=float, required=True, help="epoch seconds for the discovery pass")
    p.add_argument("--server-peak-mb", type=int, required=True)
    args = p.parse_args()
    lay = state.Layout((args.state / "capture").resolve())
    rows = counts(lay)
    for host, n in skipped_by_host(args.home, args.skipped_at).items():
        rows[host]["skipped"] = n
    for host in HOSTS:
        rows[host]["server_peak_mb"] = args.server_peak_mb
    total = {c: sum(rows[h][c] for h in HOSTS) for c in COLUMNS[1:]}
    total["server_peak_mb"] = args.server_peak_mb
    rows["total"] = total
    print("| " + " | ".join(COLUMNS) + " |")
    print("|" + "---|" * len(COLUMNS))
    for host in [*HOSTS, "total"]:
        print("| " + " | ".join([host] + [str(rows[host][c]) for c in COLUMNS[1:]]) + " |")
    return 0


if __name__ == "__main__":
    sys.exit(main())
