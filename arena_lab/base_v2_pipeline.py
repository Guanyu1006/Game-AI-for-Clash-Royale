"""Wait for the paired collection and run bounded four-card pretraining and development games."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import numpy as np
from towerbench import replay, schedule

from .base_v2_corpus import games_written, gpu_devices
from .towerbench_trial import fixtures, scores
from .v1_run import INSTALL, JVM, POOL, ROOT, TABLES, digest, entry, freeze, play, read, valid_game, write


REFERENCE = ROOT / "models/league-main-3.pt"
OPPONENTS = ("scripted", "lily-il", "lily-ppo", "v1-independent")


def child(module, *args):
    return [sys.executable, "-u", "-m", module, *map(str, args)]


def parallel(commands):
    jobs = []
    try:
        for command, env, log in commands:
            log.parent.mkdir(parents=True, exist_ok=True)
            with log.open("a", encoding="utf-8") as stream:
                jobs.append((log, subprocess.Popen(command, env=env, stdout=stream, stderr=subprocess.STDOUT,
                                                    stdin=subprocess.DEVNULL)))
        failures = [str(path) for path, proc in jobs if proc.wait()]
        if failures:
            raise RuntimeError(f"Worker failures, see {failures}")
    finally:
        for _, proc in jobs:
            if proc.poll() is None:
                proc.terminate()
        for _, proc in jobs:
            if proc.poll() is None:
                proc.wait()


def wait_collection(out):
    while not (out / "collection-complete.json").exists():
        file = out / "collector.pid"
        if not file.exists():
            raise RuntimeError("Start the frozen teacher collector before running this pipeline")
        pid = int(file.read_text().strip())
        proc = Path(f"/proc/{pid}")
        try:
            command = (proc / "cmdline").read_bytes().split(b"\0")
            state = (proc / "stat").read_text().rsplit(") ", 1)[1].split()[0]
        except FileNotFoundError:
            state, command = "Z", []
        if state == "Z" or not any(b"base_v2_corpus" in a or a == b"base-corpus" for a in command):
            if (out / "collection-complete.json").exists():
                break
            raise RuntimeError("Teacher collection ended before completion; see collector.log")
        time.sleep(15)


def stage(out, name, **extra):
    write(out / "pipeline-status.json", {"stage": name, "orchestrator_pid": os.getpid(), "ts": time.time(), **extra})
    print(name, extra, flush=True)


def capture(out):
    from .base_v2_replay import finalize

    plan = read(out / "corpus-protocol.json")
    slots = sorted(os.sched_getaffinity(0))
    launch = []
    for j in range(plan["workers"]):
        folder = out / "cache" / f"{j:02d}"
        if (folder / "complete.json").exists():
            continue
        cpu = slots[4 * j:4 * j + 4] or slots[:4]
        command = ["taskset", "-c", ",".join(map(str, cpu)),
                   *child("arena_lab.base_v2_replay", "shard", "--out", out, "--shard", j)]
        launch.append((command, dict(os.environ, CUDA_VISIBLE_DEVICES="", ROYALE_DEVICE="cpu"), folder / "replay.log"))
    parallel(launch)
    finalize(out)


def train(out, directory, args, size, games, seed, equal_updates=0):
    while True:
        cards = gpu_devices(args.gpus)
        if len({c["uuid"] for c in cards}) != 4:
            raise ValueError("This experiment requires four distinct GPUs")
        if all(c["free_mib"] >= args.cap_mib + 600 for c in cards):
            break
        stage(out, "waiting_for_gpu_memory", arm=directory.name, free_mib=[c["free_mib"] for c in cards])
        time.sleep(30)
    env = dict(os.environ, CUDA_VISIBLE_DEVICES=",".join(c["uuid"] for c in cards), ROYALE_DEVICE="cuda")
    command = child("torch.distributed.run", "--standalone", "--nproc_per_node=4", "-m", "arena_lab.base_v2_train",
                    "--corpus", out, "--out", directory, "--size", size, "--games", games, "--seed", seed,
                    "--epochs", 6, "--cap-mib", args.cap_mib, "--target-updates", equal_updates)
    stage(out, "training", arm=directory.name, gpus=[c["index"] for c in cards], log=str(directory / "train.log"))
    parallel([(command, env, directory / "train.log")])
    if read(directory / "status.json")["stage"] != "complete":
        raise ValueError(f"Optimizers exited without completing {directory}")


def dev_worker(out, name, shard, parts):
    protocol = read(out / "development-protocol.json")
    games = [schedule.GameSpec.from_json(g) for i, g in enumerate(protocol["games"]) if i // 2 % parts == shard]
    path = out / "runs" / name / "best.pt"
    if name == "reference-v1":
        agent = entry("agent", REFERENCE)
    else:
        agent = {"id": "agent", "factory": "arena_lab.base_v2_bot:BaseBot",
                 "args": {"checkpoint": str(path), "sha": digest(path), "device": os.environ.get("ROYALE_DEVICE", "cuda")}}
    saved = read(out / "runs" / name / "dev-weight.json")
    if digest(REFERENCE if name == "reference-v1" else path) != saved["sha256"]:
        raise ValueError("Model changed during development fixtures")
    roster = [agent, entry("scripted"), entry("lily-il"), entry("lily-ppo"), entry("v1-independent", REFERENCE)]
    rows = play(games, roster, out / "runs" / name / "dev" / str(shard), True)
    if not all(valid_game(r) for r in rows):
        raise ValueError("Invalid development fixture")


def development(out, name, guids, *, cpu_cores=(), parts=8):
    path = out / "runs" / name
    path.mkdir(parents=True, exist_ok=True)
    checkpoint = REFERENCE if name == "reference-v1" else path / "best.pt"
    freeze(path / "dev-weight.json", {"path": str(checkpoint), "sha256": digest(checkpoint)})
    if (path / "development.json").exists():
        return
    cards = [] if cpu_cores else gpu_devices(guids)
    jobs = []
    for i in range(parts):
        command = child("arena_lab.base_v2_pipeline", "dev-worker", "--out", out, "--arm", name,
                        "--shard", i, "--parts", parts)
        if cpu_cores:
            assigned = cpu_cores[i * 4:i * 4 + 4] or cpu_cores[:4]
            command = ["taskset", "-c", ",".join(map(str, assigned)), *command]
            env = dict(os.environ, CUDA_VISIBLE_DEVICES="", ROYALE_DEVICE="cpu", ROYALE_ENVS="8")
        else:
            env = dict(os.environ, CUDA_VISIBLE_DEVICES=cards[i % len(cards)]["uuid"], ROYALE_DEVICE="cuda", ROYALE_ENVS="12")
        jobs.append((command, env, path / "dev" / str(i) / "eval.log"))
    if not cpu_cores:
        stage(out, "development_games", arm=name, games=512)
    parallel(jobs)
    rows = [g for f in sorted((path / "dev").glob("*/games.jsonl")) for g in games_written(f).values()]
    expected = {r["game"] for r in read(out / "development-protocol.json")["games"]}
    if len(rows) != len(expected) or {r["game"] for r in rows} != expected:
        raise ValueError("Development schedule incomplete")
    checks = replay.check(rows, schedule.load_pool(POOL), INSTALL, TABLES, jvm_args=JVM)
    if len(checks) != len(rows) or not all(r["ok"] for r in checks):
        raise ValueError("Development replay differed")
    by_rival, paired = scores(rows)
    write(path / "dev" / "replay-check.json", checks)
    if set(by_rival) != set(OPPONENTS) or any(len(paired[opp]) != 64 for opp in OPPONENTS):
        raise ValueError("Development comparison needs all four complete paired opponent strata")
    decisions = sum(v["decisions"] for v in by_rival.values())
    late = sum(v["late"] for v in by_rival.values())
    write(path / "development.json", {"games": len(rows), "opponents": by_rival, "paired": paired,
                                      "macro_score": sum(x["score"] for x in by_rival.values()) / len(by_rival),
                                      "late_share": late / decisions, "timing_within_benchmark": late / decisions <= .05})


def summarize(out, arms, extra):
    base = read(out / "runs/reference-v1/development.json")
    reference = base["paired"]
    rng = np.random.default_rng(621781)
    matchups = {r: sorted(reference[r]) for r in OPPONENTS}
    samples = {r: rng.integers(0, len(matchups[r]), size=(10_000, len(matchups[r]))) for r in OPPONENTS}

    def contrast(first, second):
        differences = [np.array([second[r][m] - first[r][m] for m in matchups[r]]) for r in OPPONENTS]
        draws = np.mean([d[samples[r]].mean(1) for r, d in zip(OPPONENTS, differences)], axis=0)
        return {"difference": float(np.mean(differences)), "paired_95": np.quantile(draws, [.025, .975]).tolist()}

    reports = {name: read(out / "runs" / name / "development.json") for name in [a[0] for a in arms] + extra}
    selected = {name: {"macro_score": q["macro_score"], "late_share": q["late_share"],
                      "timing_within_benchmark": q["timing_within_benchmark"],
                      "vs_reference": contrast(reference, q["paired"])} for name, q in reports.items()}
    comparisons = {}
    for seed in (401, 647, 983):
        q = {(size, count): reports[name]["paired"] for name, size, count, sd in arms if sd == seed}
        low, high = sorted({c for _, c in q})
        comparisons[str(seed)] = {f"capacity_at_{count}": contrast(q["small", count], q["base", count])
                                  for count in (low, high)} | {
            f"data_at_{size}": contrast(q[size, low], q[size, high]) for size in ("small", "base")}
        equal = f"base-{low}-{seed}-equal-updates"
        if equal in reports:
            comparisons[str(seed)]["data_at_equal_updates"] = contrast(reports[equal]["paired"], q["base", high])
    write(out / "development-summary.json", {"reference": base["macro_score"], "arms": selected,
                                               "within_seed_comparisons": comparisons})


def execute(args):
    import fcntl

    out = args.out
    cores = gpu_devices(args.gpus)
    if len({c["uuid"] for c in cores}) != 4:
        raise ValueError("Select exactly four distinct GPUs")
    with (out / ".pipeline.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            corpus = read(out / "corpus-protocol.json")
            master = 84261207
            games = fixtures("base-v2-development", corpus["splits"]["validation"], OPPONENTS, 64, master)
            seeds = {seed for row in corpus["schedule"] for seed in row["seeds"]}
            if any(g.seed in seeds for g in games) or len({g.game for g in games}) != 512:
                raise ValueError("Development and corpus use overlapping seeds or an incomplete schedule")
            freeze(out / "development-protocol.json", {"seed": master, "games": [g.to_json() for g in games]})
            arms = [(f"{size}-{count}-{seed}", size, count, seed) for seed in (401, 647, 983)
                    for size, count in (("base", corpus["games"]), ("small", corpus["games"]),
                                        ("base", corpus["prefix_games"]), ("small", corpus["prefix_games"]))]
            sources = {p.name: digest(p) for p in Path(__file__).parent.glob("base_v2_*.py")}
            freeze(out / "training-protocol.json", {"arms": [list(a) for a in arms], "sources": sources,
                   "gpus": args.gpus.split(","), "epochs": 6, "equal_updates": args.equal_updates,
                   "initialization": "from scratch", "selection": "validation joint natural-time NLL, then fixed 512-game development scorecard",
                   "corpus_sha256": digest(out / "corpus-protocol.json")})
            if not (out / "collection-complete.json").exists():
                stage(out, "waiting_for_corpus", expected_games=corpus["games"])
                wait_collection(out)
            if not (out / "cache/index.json").exists():
                stage(out, "replaying_corpus", shards=corpus["workers"])
                capture(out)
            for name, size, count, seed in arms:
                directory = out / "runs" / name
                status = directory / "status.json"
                if not status.exists() or read(status)["stage"] != "complete":
                    train(out, directory, args, size, count, seed)
                development(out, name, args.gpus)
            extra = []
            if args.equal_updates:
                for seed in (401, 647, 983):
                    name = f"base-{corpus['prefix_games']}-{seed}-equal-updates"
                    directory = out / "runs" / name
                    full = out / "runs" / f"base-{corpus['games']}-{seed}"
                    if not (directory / "status.json").exists() or read(directory / "status.json")["stage"] != "complete":
                        train(out, directory, args, "base", corpus["prefix_games"], seed, read(full / "status.json")["updates"])
                    development(out, name, args.gpus)
                    extra.append(name)
            development(out, "reference-v1", args.gpus)
            summarize(out, arms, extra)
            stage(out, "complete", completed_arms=len(arms) + len(extra), validation_games=512)
        except Exception as error:
            stage(out, "failed", error=str(error))
            raise


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("stage", choices=("run", "status", "dev-worker", "dev-cpu"))
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--gpus", default="0,1,2,3")
    p.add_argument("--cap-mib", type=int, default=4400)
    p.add_argument("--equal-updates", action="store_true")
    p.add_argument("--arm")
    p.add_argument("--shard", type=int, default=0)
    p.add_argument("--parts", type=int, default=8)
    p.add_argument("--cpu-cores", default="")
    a = p.parse_args()
    if a.stage == "run":
        execute(a)
    elif a.stage == "dev-worker":
        dev_worker(a.out, a.arm, a.shard, a.parts)
    elif a.stage == "dev-cpu":
        cores = tuple(map(int, a.cpu_cores.split(",")))
        development(a.out, a.arm, a.gpus, cpu_cores=cores, parts=a.parts)
    else:
        print(json.dumps(read(a.out / "pipeline-status.json"), indent=2))


if __name__ == "__main__":
    main()
