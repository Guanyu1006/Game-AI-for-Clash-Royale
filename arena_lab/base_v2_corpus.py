"""Collect deterministic, paired teacher matches for the independent base policy."""
import argparse
from collections import Counter
import json
import os
from pathlib import Path
import subprocess
import sys

import numpy as np
from towerbench import runner, schedule

from .towerbench_trial import ENGINE, EVAL_REV
from .v1_run import INSTALL, JVM, POOL, ROOT, TABLES, digest, entry, freeze, read, valid_game, write


STUDENT_TEACHER = ROOT / "models/guided-league-1.pt"
MAX_ATTEMPTS = 3


def teacher_roster():
    from .v1_run import WEIGHTS

    for name, (path, expected) in WEIGHTS.items():
        if digest(path) != expected:
            raise ValueError(f"Wrong frozen teacher weights: {name}")
    return [entry("lily-il"), entry("lily-ppo"), entry("v1-guided", STUDENT_TEACHER)]


def teacher_identities(entries):
    return [{"id": row["id"], "file": row["args"]["checkpoint"], "sha256": row["args"]["sha256"]}
            for row in entries]


def rare_weights(pool, ids):
    features = {}
    for i in ids:
        d = pool[i - 1]["crforge"]
        features[i] = [("tower", d["tower"]), *zip(d["cards"], d["forms"])]
    counts = Counter(f for ids_features in features.values() for f in ids_features)
    return np.array([sum(1 / counts[f] for f in features[i]) for i in ids])


def hard_weights(ids):
    played, losses = Counter(), Counter()
    for path in sorted((ROOT / "league/round-3").glob("roll-*/games.jsonl")):
        for line in path.read_text(encoding="utf-8").splitlines():
            g = json.loads(line)
            if "/main/" in g["game"] and valid_game(g):
                seat = g["seats"].index("agent")
                deck = g["decks"][seat]
                played[deck] += 1
                score = g["score_seat0"] if seat == 0 else 1 - g["score_seat0"]
                losses[deck] += 1 - score
    return np.array([(losses[i] + 2) / (played[i] + 4) for i in ids]) ** 2


def assign_schedule(rng, pool, splits, pairs, valid_pairs, seeds):
    result = []
    for split, count in (("train", pairs), ("validation", valid_pairs)):
        ids = np.asarray(splits[split])
        appearance = np.zeros(len(ids), np.int32)
        rare = rare_weights(pool, ids)
        hard = hard_weights(ids) if split == "train" else np.ones(len(ids))
        for i in range(count):
            if i % 100 == 0:
                strata = rng.permutation(["balanced"] * 70 + ["hard"] * 20 + ["rare"] * 10)
                teachers = rng.permutation([0] * 65 + [1] * 15 + [2] * 10 + [3] * 10)
            kind = str(strata[i % 100]) if split == "train" else "balanced"
            mix = int(teachers[i % 100]) if split == "train" else 0
            pair = (("lily-il", "lily-ppo"), ("v1-guided", "lily-ppo"), ("lily-il", "lily-il"),
                    ("lily-ppo", "lily-ppo"))[mix]
            if kind == "balanced":
                a, b = np.lexsort((rng.random(len(ids)), appearance))[:2]
            else:
                weights = rare if kind == "rare" else hard
                a, b = rng.choice(len(ids), 2, replace=False, p=weights / weights.sum())
            appearance[[a, b]] += 1
            result.append({"split": split, "ordinal": i, "stratum": kind, "decks": [int(ids[a]), int(ids[b])],
                           "teachers": list(pair), "seeds": list(map(int, seeds[len(result)]))})
    return result


def prepare(out, games, prefix, validation, workers, seed):
    if any(n < 2 or n % 2 for n in (games, prefix, validation)) or prefix > games or workers < 1:
        raise ValueError("Counts must be positive, even and include the nested prefix")
    prior = read(ROOT / "protocol.json")
    pool = schedule.load_pool(POOL)
    rng = np.random.default_rng(seed)
    count = (games + validation) // 2
    conflicting = {g["seed"] for rows in prior["schedules"].values() for g in rows}
    seeds = rng.choice(2**31 - 2, size=count * MAX_ATTEMPTS + len(conflicting), replace=False) + 1
    seeds = np.array([s for s in seeds if int(s) not in conflicting][:count * MAX_ATTEMPTS]).reshape(count, MAX_ATTEMPTS)
    roster = teacher_roster()
    out.mkdir(parents=True, exist_ok=True)
    freeze(out / "corpus-protocol.json", {"version": 1, "engine": ENGINE, "evaluator": EVAL_REV,
           "pool_sha256": digest(POOL), "splits": prior["splits"], "teachers": teacher_identities(roster),
           "seed": seed, "games": games, "prefix_games": prefix, "validation_games": validation,
           "workers": workers, "schedule": assign_schedule(rng, pool, prior["splits"], games // 2, validation // 2, seeds)})
    print(f"Frozen fixtures: {games} training games ({prefix} nested), {validation} validation games", flush=True)


def pair_games(pair, attempt):
    name = f"base-v2-{pair['split']}"
    match = f"{name}-{pair['ordinal']:05d}"
    teachers = tuple(pair["teachers"])
    return [schedule.GameSpec(run=name, game=f"{match}/a{attempt}/g{j}", matchup=match, seed=pair["seeds"][attempt],
                              pair=teachers, seats=teachers if j == 0 else teachers[::-1], decks=tuple(pair["decks"]))
            for j in (0, 1)]


def games_written(path):
    rows = {}
    if not path.exists():
        return rows
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            try:
                g = json.loads(line)
            except json.JSONDecodeError:
                continue  # A worker interrupted mid-line will repeat the incomplete game.
            if g["game"] in rows:
                raise ValueError(f"Duplicate game in {path}: {g['game']}")
            rows[g["game"]] = g
    return rows


def games_for_shard(plan, shard):
    assigned = [p for p in plan["schedule"] if p["ordinal"] % plan["workers"] == shard]
    return sorted(assigned, key=lambda p: (p["split"] != "train", p["ordinal"]))


def collect(out, shard, envs, cap_mib):
    import torch

    torch.set_num_threads(1)
    if os.environ.get("ROYALE_DEVICE") == "cuda":
        torch.cuda.set_device(0)
        free, total = torch.cuda.mem_get_info()
        if free < (cap_mib + 600) * 2**20:
            raise RuntimeError(f"Insufficient GPU memory for actor: {free // 2**20} MiB free")
        torch.cuda.set_per_process_memory_fraction(cap_mib * 2**20 / total)
    plan = read(out / "corpus-protocol.json")
    entries = teacher_roster()
    if plan["teachers"] != teacher_identities(entries) or digest(POOL) != plan["pool_sha256"]:
        raise ValueError("Frozen teacher roster or deck pool changed")
    pool = schedule.load_pool(POOL)
    assigned = games_for_shard(plan, shard)
    folder = out / "matches" / f"{shard:02d}"
    folder.mkdir(parents=True, exist_ok=True)
    logfile = folder / "games.jsonl"
    accepted = {}
    pending = assigned
    for attempt in range(MAX_ATTEMPTS):
        if not pending:
            break
        batch = [g for p in pending for g in pair_games(p, attempt)]
        if logfile.exists():
            with logfile.open("rb+") as stream:
                if stream.seek(0, 2):
                    stream.seek(-1, 2)
                    if stream.read(1) != b"\n":
                        stream.write(b"\n")
        runner.play(batch, {"bots": entries}, pool, INSTALL, TABLES, logfile, envs=envs,
                    jvm_args=JVM, deadline_ms=None)
        written = games_written(logfile)
        remaining = []
        for pair in pending:
            games = pair_games(pair, attempt)
            rows = [written[g.game] for g in games]
            if not all(tuple(r["decks"]) == g.decks and r["seed"] == g.seed and tuple(r["seats"]) == g.seats
                       for r, g in zip(rows, games)):
                raise ValueError(f"Recorded wrong fixture {games[0].matchup}")
            if all(valid_game(r) for r in rows):
                accepted[games[0].matchup] = {"split": pair["split"], "ordinal": pair["ordinal"],
                                             "stratum": pair["stratum"], "games": [g.game for g in games]}
            else:
                remaining.append(pair)
        pending = remaining
    if pending:
        raise ValueError(f"{len(pending)} pairs failed after {MAX_ATTEMPTS} attempts in shard {shard}")
    freeze(folder / "accepted.json", {"pairs": sorted(accepted.values(), key=lambda p: (p["split"], p["ordinal"])),
                                      "games": len(accepted) * 2})
    print(f"Shard {shard}: {len(accepted)} verified paired outcomes ready for replay", flush=True)


def gpu_devices(indices):
    query = ["nvidia-smi", "--query-gpu=index,uuid,memory.free,utilization.gpu", "--format=csv,noheader,nounits"]
    rows = [line.split(", ") for line in subprocess.check_output(query, text=True).splitlines()]
    listed = {i: {"index": i, "uuid": uuid, "free_mib": int(free), "utilization": int(load)}
              for i, uuid, free, load in rows}
    if indices == "auto":
        visible = set(os.environ.get("CUDA_VISIBLE_DEVICES", "").split(",")) - {""}
        available = (v for v in listed.values() if not visible or {v["index"], v["uuid"]} & visible)
        return sorted(available, key=lambda v: (v["utilization"] // 10, -v["free_mib"]))
    return [listed[i] for i in indices.split(",")]


def collect_all(out, devices, envs, cap_mib):
    import fcntl

    plan = read(out / "corpus-protocol.json")
    cores = sorted(os.sched_getaffinity(0))
    workers = plan["workers"]
    cards = [] if devices == "cpu" else gpu_devices(devices)
    if cards and (len({c["uuid"] for c in cards}) != len(cards) or any(
            c["free_mib"] < ((workers + len(cards) - 1) // len(cards)) * (cap_mib + 600) for c in cards)):
        raise RuntimeError("GPU allocation does not have the actor memory budget")
    with (out / ".collect.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        jobs = []
        try:
            for i in range(workers):
                folder = out / "matches" / f"{i:02d}"
                folder.mkdir(parents=True, exist_ok=True)
                if (folder / "accepted.json").exists():
                    continue
                card = cards[i % len(cards)] if cards else None
                assigned_cores = cores[4 * i:4 * i + 4] or cores[:4]
                env = dict(os.environ, CUDA_VISIBLE_DEVICES=card["uuid"] if card else "",
                           ROYALE_DEVICE="cuda" if card else "cpu", PYTHONDONTWRITEBYTECODE="1")
                call = ["taskset", "-c", ",".join(map(str, assigned_cores)), sys.executable, "-u", "-m", "arena_lab.base_v2_corpus",
                        "collect", "--out", str(out), "--shard", str(i), "--envs", str(envs), "--cap-mib", str(cap_mib)]
                with (folder / "collect.log").open("a", encoding="utf-8") as log:
                    child = subprocess.Popen(call, env=env, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
                jobs.append((i, child))
                write(folder / "worker.json", {"pid": child.pid, "gpu": card["index"] if card else None,
                                                "cpu_affinity": assigned_cores})
            print(f"Collector workers started: {len(jobs)} on GPUs {[c['index'] for c in cards]}", flush=True)
            failures = {i: code for i, job in jobs if (code := job.wait())}
            if failures:
                raise RuntimeError(f"Collection failed for shards {failures}; successful shards are reusable")
        finally:
            for _, child in jobs:
                if child.poll() is None:
                    child.terminate()
            for _, child in jobs:
                if child.poll() is None:
                    child.wait()
        totals = sum(read(out / "matches" / f"{i:02d}/accepted.json")["games"] for i in range(workers))
        if totals != plan["games"] + plan["validation_games"]:
            raise ValueError(f"Incomplete corpus: {totals}")
        freeze(out / "collection-complete.json", {"accepted_games": totals, "protocol_sha256": digest(out / "corpus-protocol.json")})


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("stage", choices=("prepare", "collect", "collect-all"))
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--games", type=int, default=20_000)
    p.add_argument("--prefix", type=int, default=5_000)
    p.add_argument("--validation", type=int, default=256)
    p.add_argument("--workers", type=int, default=16)
    p.add_argument("--seed", type=int, default=741207)
    p.add_argument("--shard", type=int, default=0)
    p.add_argument("--gpus", default="0,1,2,3")
    p.add_argument("--envs", type=int, default=12)
    p.add_argument("--cap-mib", type=int, default=2500)
    a = p.parse_args()
    if a.stage == "prepare":
        prepare(a.out, a.games, a.prefix, a.validation, a.workers, a.seed)
    elif a.stage == "collect":
        collect(a.out, a.shard, a.envs, a.cap_mib)
    else:
        collect_all(a.out, a.gpus, a.envs, a.cap_mib)


if __name__ == "__main__":
    main()
