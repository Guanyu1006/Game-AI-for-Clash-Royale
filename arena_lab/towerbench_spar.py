"""Play and replay two seat-swapped games with a saved generalist checkpoint."""

import argparse
from dataclasses import replace
import json
from pathlib import Path
from random import Random

from towerbench import replay, runner, schedule

from .towerbench_learning import digest
from .towerbench_trial import IL, PPO, net_entry, scores, write


def export_viewer_replays(rows, pool, args, jvm):
    import numpy as np
    from crforge_env import VectorBattle
    from towerbench import rules

    config = replace(runner.ladder_config(), arena=args.viewer_arena)
    files = []
    with VectorBattle(1, 1, install=args.install, tables=args.tables, config=config,
                      jvm_args=list(jvm)) as vector:
        schema = vector.schema
        for row in sorted(rows, key=lambda game: game["game"]):
            left, right = [runner.deck_setup(vector, pool[i - 1]) for i in row["decks"]]
            vector.reset([row["seed"]], [left[0]], [right[0]], [left[1]], [right[1]], [left[2]], [right[2]])
            actions = [dict(seat) for seat in row["actions"]]
            hashes = []
            for _ in range(rules.MAX_DECISIONS):
                tick = int(vector.infos[0, schema.info["tick"]])
                if tick % rules.HASH_EVERY_TICKS == 0:
                    hashes.append([tick, runner.obs_hash(vector, 0)])
                vector.step(np.array([[seat.get(tick, schema.wait) for seat in actions]], dtype=np.int32))
                if vector.dones[0]:
                    break
            end = int(vector.infos[0, schema.info["tick"]])
            hashes.append([end, runner.obs_hash(vector, 0)])
            crowns = [int(vector.infos[0, schema.info[f"crowns_{seat}"]]) for seat in (0, 1)]
            if hashes != row["state_hashes"] or end != row["end_tick"] or crowns != row["crowns"]:
                raise RuntimeError("Viewer export changed the recorded match")
            doc = json.loads(vector.replay_json(0))
            if doc["endTick"] != end:
                raise RuntimeError("Viewer replay end tick differs")
            name = row["game"].rsplit("/", 1)[-1] + ".replay.json"
            write(args.out / name, doc)
            files.append(name)
    return files


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checkpoint", type=Path, required=True)
    parser.add_argument("--policy", choices=("auto","lily","v1","v1-guided"), default="auto")
    parser.add_argument("--opponent", choices=("lily-ppo", "lily-il", "scripted"), default="lily-ppo")
    parser.add_argument("--checkpoint-dir", type=Path, default=Path("checkpoints"))
    parser.add_argument("--decks", type=int, nargs=2, metavar=("SEAT0", "SEAT1"))
    parser.add_argument("--seed", type=int, default=912071)
    parser.add_argument("--device", choices=("cpu", "cuda", "auto"), default="auto")
    parser.add_argument("--install", type=Path, default=Path("src/crforge/env/build/install/env"))
    parser.add_argument("--tables", type=Path, default=Path("cache/game/tables/16.635.8"))
    parser.add_argument("--pool", type=Path, default=Path("src/towerbench-eval/pool/decks.json"))
    parser.add_argument("--viewer-arena", help="also export desktop-viewer replays under this arenas-table name")
    parser.add_argument("--out", type=Path, required=True, help="a new directory for this pair")
    args = parser.parse_args()

    pool = schedule.load_pool(args.pool)
    if not 0 <= args.seed < 2**31:
        parser.error("seed must be in [0, 2**31)")
    rng = Random(args.seed)
    decks = tuple(args.decks or rng.choices([deck["id"] for deck in pool], k=2))
    if any(deck < 1 or deck > len(pool) for deck in decks):
        parser.error(f"deck IDs must be between 1 and {len(pool)}")
    kind=args.policy
    if kind=="auto":
        import torch
        saved=torch.load(args.checkpoint,map_location="cpu",weights_only=True)
        kind="v1-guided" if saved.get("kind")=="guided" else "v1" if "spec" in saved and "mode" in saved else "lily"
        del saved
    if kind=="lily":
        agent=net_entry("agent",args.checkpoint,digest(args.checkpoint),args.device)
    else:
        factory="arena_lab.v1_guided:GuidedBot" if kind=="v1-guided" else "arena_lab.v1_policy:RoyaleBot"
        agent={"id":"agent","factory":factory,"args":{"checkpoint":str(args.checkpoint),
               "sha256":digest(args.checkpoint),"device":args.device}}
    if args.opponent == "scripted":
        rival = {"id": "scripted", "factory": "towerbench.bots.scripted:make"}
    else:
        filename, expected_hash = {"lily-il": ("lily-il.pt", IL),
                                   "lily-ppo": ("lily-ppo-verified.pt", PPO)}[args.opponent]
        weight = args.checkpoint_dir / filename
        if digest(weight) != expected_hash:
            parser.error(f"{weight} differs from the registered sparring checkpoint")
        rival = net_entry(args.opponent, weight, expected_hash, args.device)
    pair = ("agent", args.opponent)
    matchup = f"spar~{args.opponent}#{args.seed}"
    games = [schedule.GameSpec("spar", f"{matchup}/g{i}", matchup, pair, args.seed, seats, decks)
             for i, seats in enumerate((pair, pair[::-1]))]
    args.out.mkdir(parents=True, exist_ok=False)
    roster = {"bots": [agent, rival]}
    write(args.out / "plan.json", {"roster": roster, "pool_sha256": digest(args.pool),
                                  "games": [g.to_json() for g in games], "deadline_ms": 250})
    records = args.out / "games.jsonl"
    jvm = ("-XX:ActiveProcessorCount=2", "-Xmx1800m")
    runner.play(games, roster, pool, args.install, args.tables, records, envs=2,
                jvm_args=jvm, deadline_ms=250)
    rows = [json.loads(line) for line in records.read_text(encoding="utf-8").splitlines() if line.strip()]
    if sorted(row["game"] for row in rows) != sorted(game.game for game in games):
        raise RuntimeError("The planned pair did not finish")
    metrics, _ = scores(rows)
    checks = replay.check(rows, pool, args.install, args.tables, jvm_args=jvm)
    result = {"opponent": args.opponent, "seed": args.seed, "decks": decks,
              "agent": metrics[args.opponent], "replays": checks}
    if args.viewer_arena:
        result["viewer_arena"] = args.viewer_arena
        result["viewer_files"] = export_viewer_replays(rows, pool, args, jvm)
    write(args.out / "result.json", result)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if metrics[args.opponent]["invalid"] or not all(row["ok"] for row in checks):
        raise RuntimeError("Game integrity or replay verification failed")


if __name__ == "__main__":
    main()
