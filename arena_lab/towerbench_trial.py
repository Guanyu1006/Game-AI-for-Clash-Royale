"""Local generalist development trial on the pinned TowerBench match runner."""
from __future__ import annotations

import argparse
from collections import defaultdict
import hashlib
import json
from pathlib import Path

import numpy as np
from towerbench import replay, runner, schedule

from .towerbench_learning import digest, train_heads, valid_game


IL = "fc31a2a8b96a1e83705ecee582e2a8eafe1632ffb19aa093ec8bb57689179398"
PPO = "ed67639c0e790ab676b34e1acda6e5bd4d2b0b0021ccd7a9e0acd9e61c0ceae6"
EVAL_REV = "a38524bb84cc50879ad7b4d152b5cdc4bdaae972"
ENGINE = "1f4243c4aec474199ba83edc329b651686c350c6"
RIVALS = ("scripted", "lily-il", "lily-ppo")


def write(path, obj):
    temp = path.with_suffix(".partial")
    temp.write_text(json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf8")
    temp.replace(path)


def deck_partition(pool, seed):
    groups = defaultdict(list)
    for row in pool:
        deck = row["crforge"]
        identity = (tuple(sorted(zip(deck["cards"], deck["forms"]))), deck["tower"])
        groups[identity].append(row["id"])
    keys = sorted(groups)
    order = np.random.default_rng(seed).permutation(len(keys))
    a, b = int(len(keys)*0.7), int(len(keys)*0.85)
    return {name: sorted(i for k in idx for i in groups[keys[k]]) for name, idx in
            (("train", order[:a]), ("validation", order[a:b]), ("test", order[b:]))}


def fixtures(phase, decks, rivals, pairs, master):
    # Different draws per phase and rival. Use identical game IDs, seeds and seat RNGs for all model versions.
    games = []
    for rival in rivals:
        token = hashlib.sha256(f"{master}/{phase}/{rival}".encode()).digest()
        rng = np.random.default_rng(int.from_bytes(token[:8], "big"))
        for i in range(pairs):
            m = f"{phase}~{rival}#{i:03d}"
            seed = int(rng.integers(1, 2**31 - 1))
            drawn = tuple(int(x) for x in rng.choice(decks, 2, replace=True))
            pair = ("agent", rival)
            for j, seats in enumerate((pair, pair[::-1])):
                games.append(schedule.GameSpec(phase, f"{m}/g{j}", m, pair, seed, seats, drawn))
    return games


def net_entry(name, checkpoint, sha, device, trace=None):
    args = {"checkpoint": str(checkpoint), "sha256": sha, "device": device, "torch_threads": 1}
    factory = "towerbench.bots.clashai_net:make"
    if trace is not None:
        factory = "arena_lab.towerbench_learning:RecordingPolicy"
        args["trace_dir"] = str(trace)
    return {"id": name, "factory": factory, "args": args}


def trial(args, pool, games, directory, source, collect=False, history=None):
    directory.mkdir(parents=True, exist_ok=True)
    trace = directory / "features" if collect else None
    entries = [net_entry("agent", source, digest(source), args.device, trace),
               {"id": "scripted", "factory": "towerbench.bots.scripted:make"},
               net_entry("lily-il", args.il, IL, args.device),
               net_entry("lily-ppo", args.ppo, PPO, args.device)]
    if history:
        entries.append(net_entry("history", history, digest(history), args.device))
    plan = [g.to_json() for g in games]
    # Training writes a trajectory per seat. Evaluation uses the unmodified timed publishing runner.
    deadline_ms = None if collect else 250
    identity = {"schedule": plan, "roster": entries, "envs": args.envs, "deadline_ms": deadline_ms}
    manifest = directory / "plan.json"
    if manifest.exists() and json.loads(manifest.read_text()) != identity:
        raise ValueError("Existing trial has a different schedule or checkpoint")
    write(manifest, identity)
    output = directory / "games.jsonl"
    runner.play(games, {"bots": entries}, pool, args.install, args.tables, output,
                envs=args.envs, jvm_args=("-XX:ActiveProcessorCount=2", "-Xmx1800m"),
                deadline_ms=deadline_ms)
    rows = [json.loads(line) for line in output.read_text().splitlines() if line.strip()]
    if len(rows) != len(plan) or {r["game"] for r in rows} != {g.game for g in games}:
        raise RuntimeError("Incomplete or duplicate match results")
    return rows


def scores(rows):
    by_rival = defaultdict(list)
    for r in rows:
        seat = r["seats"].index("agent")
        by_rival[r["seats"][1-seat]].append((r, seat))
    report, paired = {}, {}
    for rival, games in by_rival.items():
        pairs = defaultdict(list)
        outcomes = []
        for r, seat in games:
            if valid_game(r):
                score = r["score_seat0"] if seat == 0 else 1 - r["score_seat0"]
                pairs[r["matchup"]].append(score)
                outcomes.append(score)
        decisions = sum(r["decisions"][s] for r, s in games)
        late = sum(r["late"][s] for r, s in games)
        paired[rival] = {k: float(np.mean(v)) for k, v in pairs.items() if len(v) == 2}
        report[rival] = {"games": len(games), "wins": outcomes.count(1), "draws": outcomes.count(.5),
                         "losses": outcomes.count(0), "invalid": len(games)-len(outcomes),
                         "score": float(np.mean(outcomes)) if outcomes else None,
                         "decisions": decisions, "late": late, "illegal": sum(r["illegal"][s] for r,s in games),
                         "errors": sum(r["bot_errors"][s] for r,s in games),
                         "worst_game_p95_ms": max(r["latency_ms"][s]["p95"] or 0 for r,s in games)}
    return report, paired


def paired_difference(parent, trained, seed):
    rng = np.random.default_rng(seed)
    draws, point = [], []
    for rival in RIVALS:
        first, second = parent[rival], trained[rival]
        names = sorted(first.keys() & second.keys())
        if not names:
            return {"paired_score_difference": None, "cluster_bootstrap_95": None}
        delta = np.array([second[n]-first[n] for n in names])
        point.append(delta.mean())
        draws.append(rng.choice(delta, (10000, len(delta)), replace=True).mean(1))
    return {"paired_score_difference": float(np.mean(point)),
            "cluster_bootstrap_95": np.quantile(np.mean(draws, axis=0), [.025,.975]).tolist()}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for name in ("install", "tables", "pool", "il", "ppo", "out"):
        p.add_argument("--"+name, type=Path, required=True)
    p.add_argument("--envs", type=int, default=12)
    p.add_argument("--train-pairs", type=int, default=4)
    p.add_argument("--validation-pairs", type=int, default=3)
    p.add_argument("--test-pairs", type=int, default=8)
    p.add_argument("--device", choices=("cuda","cpu"), default="cuda")
    p.add_argument("--seed", type=int, default=20261207)
    args = p.parse_args()
    if min(args.envs, args.train_pairs, args.validation_pairs, args.test_pairs) < 1:
        p.error("batch size and pair counts must be positive")
    if (digest(args.il), digest(args.ppo)) != (IL, PPO):
        raise ValueError("The sparring weights differ from the leaderboard manifest")
    root = args.out
    root.mkdir(exist_ok=True, parents=True)
    pool = schedule.load_pool(args.pool)
    splits = deck_partition(pool, args.seed)
    phases = {"r1":("train",RIVALS,args.train_pairs), "r2":("train",RIVALS+("history",),args.train_pairs),
              "validation":("validation",RIVALS,args.validation_pairs), "test":("test",RIVALS,args.test_pairs)}
    games = {k:fixtures(k,splits[part],riv,n,args.seed) for k,(part,riv,n) in phases.items()}
    plan = {"pool_sha256": digest(args.pool), "engine":ENGINE, "evaluator":EVAL_REV,
            "lily_source":"f7201eea9c9bf0d77805d5c60bbbbee197369a6b", "splits":splits,
            "source_sha256":{f:digest(Path(__file__).with_name(f)) for f in
                             ("towerbench_learning.py", "towerbench_trial.py")},
            "learning":{"trainable":["wait_head","slot_head","value_head"],"epochs":3,
                        "terminal_reward":[-1,0,1],"discount_per_decision":0.9995,
                        "clip":0.15,"kl_to_rollout":0.08,"value_weight":0.3,"adamw_lr":0.00012},
            "fixtures":{k:[g.to_json() for g in v] for k,v in games.items()},
            "seed":args.seed, "original":IL, "opponents":[IL,PPO,"crforge ScriptedBot","round-1 snapshot"],
            "selection":"best trained round by equally weighted validation score; ties take earlier round",
            "promotion":"lower 95% stratified paired-bootstrap bound above zero vs parent, no invalid games, late share <= 5%",
            "batch":args.envs, "device":args.device, "train_deadline_ms":None, "evaluation_deadline_ms":250,
            "protocol":"private preset seeds, two seats swap on fixed decks"}
    frozen = root / "protocol.json"
    if frozen.exists() and json.loads(frozen.read_text()) != plan:
        raise ValueError("Use a new directory for a different protocol")
    write(frozen, plan)
    checkpoints = []
    source = args.il
    for idx, phase in enumerate(("r1","r2"), 1):
        run_dir = root / phase
        rows = trial(args, pool, games[phase], run_dir, source, collect=True,
                     history=checkpoints[0] if checkpoints else None)
        target = root / (phase + ".pt")
        receipt = root / (phase + "-train.json")
        if not receipt.exists():
            write(receipt, train_heads(source, rows, run_dir / "features", target, args.seed+idx, args.device))
        elif digest(target) != json.loads(receipt.read_text())["checkpoint_sha256"]:
            raise ValueError("Checkpoint differs from its recorded training run")
        checkpoints.append(target)
        source = target
    reports = []
    for idx, checkpoint in enumerate(checkpoints, 1):
        rows = trial(args, pool, games["validation"], root/f"validation-r{idx}", checkpoint)
        metrics, _ = scores(rows)
        mean = np.mean([v["score"] for v in metrics.values()]) if all(
            v["score"] is not None and not v["invalid"] for v in metrics.values()) else None
        reports.append({"round":idx, "metrics":metrics, "score":None if mean is None else float(mean)})
    valid = [r for r in reports if r["score"] is not None]
    if not valid:
        raise RuntimeError("No valid development run")
    chosen = max(valid, key=lambda r:r["score"])["round"]
    selected = checkpoints[chosen-1]
    lock = {"round": chosen, "sha256": digest(selected), "validation": reports}
    choice_file = root / "selection-before-test.json"
    if choice_file.exists() and json.loads(choice_file.read_text()) != lock:
        raise RuntimeError("Existing selection was already frozen")
    write(choice_file, lock)
    parent_rows = trial(args, pool, games["test"], root/"test-parent", args.il)
    candidate_rows = trial(args, pool, games["test"], root/"test-candidate", selected)
    parent, baseline_pairs = scores(parent_rows)
    candidate, trained_pairs = scores(candidate_rows)
    comparison = paired_difference(baseline_pairs, trained_pairs, args.seed + 91)
    samples = [next(r for r in rs if rival in r["seats"]) for rs in (parent_rows, candidate_rows) for rival in RIVALS]
    checks = replay.check(samples, pool, args.install, args.tables, jvm_args=("-XX:ActiveProcessorCount=2","-Xmx1800m"))
    for i, row in enumerate(checks):
        row["arm"] = "parent" if i < len(RIVALS) else "candidate"
    comparable = all(not v["invalid"] and v["decisions"] and v["late"]/v["decisions"] <= .05
                     for model in (parent,candidate) for v in model.values())
    bounds = comparison["cluster_bootstrap_95"]
    report = {"parent":parent, "candidate":candidate, **comparison, "selected_round":chosen,
              "sha256":lock["sha256"], "replays":checks, "pins":candidate_rows[0]["pins"],
              "comparable":comparable, "promoted":bool(comparable and bounds and bounds[0]>0 and all(r["ok"] for r in checks))}
    write(root/"results.json", report)
    print(json.dumps(report, ensure_ascii=False), flush=True)
    if not all(r["ok"] for r in checks):
        raise RuntimeError("Recorded games did not replay")


if __name__ == "__main__":
    main()
