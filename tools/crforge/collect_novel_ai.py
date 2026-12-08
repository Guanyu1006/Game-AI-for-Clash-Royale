"""Collect complementary, replay-verified games with the pinned strong teachers."""

import argparse
from collections import Counter
from itertools import combinations
from pathlib import Path
import hashlib
import json
import os
import random
import sys
import time

from towerbench import runner, schedule

from arena_lab.base_v2_corpus import games_written, teacher_identities, teacher_roster
from arena_lab.base_v2_replay import capture, finalize
from arena_lab.base_v2_window import spawn
from arena_lab.towerbench_learning import valid_game
from arena_lab.v1_run import INSTALL, JVM, POOL, ROOT, TABLES, digest, freeze, read, write


from .paths import BASE_CORPUS as PRIOR, CORPUS_ROOT

OUT = CORPUS_ROOT / "ai-novel"
TEACHERS = (("lily-il", "lily-ppo"), ("v1-guided", "lily-ppo"), ("v1-guided", "lily-il"))
PARTS = 16
COUNTS = {"train": 256, "validation": 16}
RANDOM_SEED = 15001208


def prepare():
    old_path = PRIOR / "corpus-protocol.json"
    old = read(old_path)
    if old["pool_sha256"] != digest(POOL):
        raise ValueError("Pinned deck pool differs from the original study")
    used = {seed for pair in old["schedule"] for seed in pair["seeds"]}
    used.update(row["seed"] for rows in read(ROOT / "protocol.json")["schedules"].values() for row in rows)
    used.update(row["seed"] for row in read(PRIOR / "development-protocol.json")["games"])
    rng = random.Random(RANDOM_SEED)
    plan = []
    for split, size in COUNTS.items():
        existing = {tuple(sorted(row["decks"])) for row in old["schedule"] if row["split"] == split}
        candidates = [pair for pair in combinations(sorted(old["splits"][split]), 2) if pair not in existing]
        rng.shuffle(candidates)
        appearances = Counter()
        for ordinal in range(size):
            decks = min(candidates, key=lambda pair: (min(appearances[d] for d in pair), max(appearances[d] for d in pair)))
            candidates.remove(decks)
            appearances.update(decks)
            seeds = []
            while len(seeds) < 3:
                seed = rng.randrange(1, 2**31 - 1)
                if seed not in used:
                    seeds.append(seed)
                    used.add(seed)
            a, b = decks if rng.randrange(2) else decks[::-1]
            plan.append({"split": split, "ordinal": ordinal, "decks": [a, b], "seeds": seeds,
                         "stratum": "prior-unseen-deck-pair", "teachers": list(TEACHERS[ordinal % len(TEACHERS)])})
    OUT.mkdir(parents=True, exist_ok=True)
    protocol = {"engine": old["engine"], "evaluator": old["evaluator"], "version": 1, "seed": RANDOM_SEED,
                "prior_protocol_sha256": digest(old_path), "pool_sha256": old["pool_sha256"], "splits": old["splits"],
                "teachers": teacher_identities(teacher_roster()), "schedule": plan, "workers": PARTS,
                "games": COUNTS["train"] * 2, "prefix_games": COUNTS["train"] * 2,
                "validation_games": COUNTS["validation"] * 2}
    freeze(OUT / "corpus-protocol.json", protocol)
    print(json.dumps({"frozen": str(OUT), "train": protocol["games"], "validation": protocol["validation_games"],
                      "train_decks": len({deck for row in plan if row["split"] == "train" for deck in row["decks"]}),
                      "shards": PARTS}), flush=True)


def fixtures(pair, attempt):
    name = f'extended-expert-{pair["split"]}'
    pair_id = f'{name}/{pair["ordinal"]:04d}'
    teachers = tuple(pair["teachers"])
    return [schedule.GameSpec(run=name, game=f"{pair_id}/a{attempt}/g{seat}", matchup=pair_id,
                              seed=pair["seeds"][attempt], pair=teachers, seats=teachers if seat == 0 else teachers[::-1],
                              decks=tuple(pair["decks"])) for seat in (0, 1)]


def trajectory(row):
    data = [row["actions"], row["state_hashes"], row["end_tick"]]
    return hashlib.sha256(json.dumps(data, separators=(",", ":")).encode()).hexdigest()


def work(shard):
    plan = read(OUT / "corpus-protocol.json")
    roster = teacher_roster()
    if teacher_identities(roster) != plan["teachers"] or digest(POOL) != plan["pool_sha256"]:
        raise ValueError("Teacher or deck fingerprints differ")
    folder = OUT / "matches" / f"{shard:02d}"
    folder.mkdir(parents=True, exist_ok=True)
    logfile = folder / "games.jsonl"
    accepted_file = folder / "accepted.json"
    if not accepted_file.exists():
        rows = [p for p in plan["schedule"] if p["ordinal"] % PARTS == shard]
        accepted = []
        pool = schedule.load_pool(POOL)
        for attempt in range(3):
            if not rows:
                break
            batch = [g for pair in rows for g in fixtures(pair, attempt)]
            runner.play(batch, {"bots": roster}, pool, INSTALL, TABLES, logfile,
                        envs=8, jvm_args=JVM, deadline_ms=None)
            recorded = games_written(logfile)
            pending = []
            for pair in rows:
                pair_games = fixtures(pair, attempt)
                records = [recorded[g.game] for g in pair_games]
                if any(r["seed"] != spec.seed or tuple(r["seats"]) != spec.seats or tuple(r["decks"]) != spec.decks
                       for r, spec in zip(records, pair_games)):
                    raise ValueError("Recorded pair differs from the protocol")
                if all(valid_game(r) for r in records) and len({trajectory(r) for r in records}) == 2:
                    accepted.append({"split": pair["split"], "ordinal": pair["ordinal"], "stratum": pair["stratum"],
                                     "games": [g.game for g in pair_games]})
                else:
                    pending.append(pair)
            rows = pending
        if rows:
            raise RuntimeError(f"{len(rows)} pairs in shard {shard} rejected on all three attempts")
        freeze(accepted_file, {"pairs": sorted(accepted, key=lambda p: (p["split"], p["ordinal"])),
                               "games": len(accepted) * 2})
    capture(OUT, shard, 8)


def summary(started):
    finalize(OUT)
    plan = read(OUT / "corpus-protocol.json")
    cache = read(OUT / "cache/index.json")
    by_split, signatures = {}, set()
    for shard in range(PARTS):
        folder = OUT / "matches" / f"{shard:02d}"
        kept = read(folder / "accepted.json")["pairs"]
        logs = games_written(folder / "games.jsonl")
        for pair in kept:
            s = by_split.setdefault(pair["split"], Counter())
            for game_id in pair["games"]:
                row = logs[game_id]
                sig = trajectory(row)
                if sig in signatures:
                    raise ValueError("An identical trajectory appears in more than one accepted game")
                signatures.add(sig)
                actions = row["actions"]
                window = [sum(600 <= tick < 1200 for tick, _ in seat) for seat in actions]
                engaged = all(any(tick < 600 for tick, _ in seat) for seat in actions)
                s.update(games=1, issued_actions=sum(map(len, actions)), plays_30_60=sum(window),
                         both_sides_act_30_60=int(all(window)), opened_by_30_then_acted=int(engaged and any(window)),
                         overtime=int(row["end_tick"] > 3600))
    meta = {split: dict(stats, distinct_deck_pairs=COUNTS[split],
                        distinct_decks=len({deck for row in plan["schedule"] if row["split"] == split for deck in row["decks"]}),
                        timelines_replayed=stats["games"]) for split, stats in by_split.items()}
    report = {"engine": plan["engine"], "protocol_sha256": digest(OUT / "corpus-protocol.json"),
              "cache_index_sha256": digest(OUT / "cache/index.json"), "verified": meta, "quality": cache["quality"],
              "teacher_checkpoints": plan["teachers"], "elapsed_s": time.time() - started,
              "zero_test_decks": True, "time_policy": "No decision deadline during teacher collection"}
    freeze(OUT / "complete.json", report)
    print(json.dumps(report), flush=True)


def run():
    import fcntl

    OUT.mkdir(parents=True, exist_ok=True)
    with (OUT / ".collection.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        start = time.time()
        prepare()
        cores = sorted(os.sched_getaffinity(0))
        if len(cores) < 3 * PARTS:
            raise RuntimeError("CPU affinity is smaller than the selected collection concurrency")
        env = dict(os.environ, ROYALE_DEVICE="cpu", CUDA_VISIBLE_DEVICES="")
        commands = []
        for i in range(PARTS):
            subset = ",".join(map(str, cores[3 * i:3 * i + 3]))
            command = ["taskset", "-c", subset, sys.executable, "-u", "-m", "tools.crforge.collect_novel_ai", "worker", str(i)]
            commands.append(spawn(command, env, OUT / "logs" / f"shard-{i:02d}.log"))
        write(OUT / "progress.json", {"stage": "collecting", "pid": os.getpid(), "shards": PARTS, "started": start})
        codes = [job.wait() for job in commands]
        if any(codes):
            write(OUT / "progress.json", {"stage": "incomplete", "exit_codes": codes, "started": start})
            raise RuntimeError("See shard logs for incomplete data")
        summary(start)
        write(OUT / "progress.json", {"stage": "complete", "shards": PARTS, "started": start, "finished": time.time()})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=("prepare", "run", "worker"))
    parser.add_argument("shard", type=int, nargs="?")
    opts = parser.parse_args()
    if opts.stage == "prepare":
        prepare()
    elif opts.stage == "worker":
        work(opts.shard)
    else:
        run()
