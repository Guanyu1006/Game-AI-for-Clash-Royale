"""Run the independent Royale policy on the pinned TowerBench engine."""
import argparse
import json
import os
import tempfile
from pathlib import Path

from towerbench import replay, runner, schedule

from .towerbench_learning import digest, valid_game
from .towerbench_trial import ENGINE, EVAL_REV, IL, PPO, RIVALS, fixtures, net_entry, write


ROOT = Path(os.environ.get("ROYALE_V1_RUN", "outputs/royale-v1-20261207"))
INSTALL = Path("src/crforge/env/build/install/env")
TABLES = Path("cache/game/tables/16.635.8")
POOL = Path("src/towerbench-eval/pool/decks.json")
JVM = ("-XX:ActiveProcessorCount=3", "-Xmx2200m")
WEIGHTS = {"lily-il": (Path("checkpoints/lily-il.pt"), IL),
           "lily-ppo": (Path("checkpoints/lily-ppo-verified.pt"), PPO)}
TRAIN_SEEDS = (401, 647, 983)


def read(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def records(path):
    return [json.loads(line) for line in Path(path).read_text().splitlines() if line]


def freeze(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        with tempfile.NamedTemporaryFile(dir=path.parent,prefix=path.name+".",suffix=".tmp",
                                         mode="w",encoding="utf-8",delete=False) as out:
            json.dump(content,out,indent=2,ensure_ascii=False,sort_keys=True)
            out.flush()
            os.fsync(out.fileno())
            temporary = Path(out.name)
        try:
            try:
                os.link(temporary,path)
            except FileExistsError:
                pass
        finally:
            temporary.unlink()
    if read(path)!=content:
        raise ValueError(f"The frozen inputs differ: {path}")


def prepare():
    split = read(Path("outputs/league-v1/protocol.json"))["splits"]
    if any(digest(path) != sha for path, sha in WEIGHTS.values()):
        raise ValueError("Lily source weight checksum differs")
    specs = {"extra": ("train", ("lily-ppo",), 192),
             "dev": ("validation", ("lily-il", "lily-ppo"), 8),
             "test": ("test", RIVALS, 20)}
    plan = {name: [g.to_json() for g in fixtures("royale-v1-"+name, split[part], opponents, pairs, 6112708)]
            for name, (part, opponents, pairs) in specs.items()}
    freeze(ROOT / "protocol.json", {"engine": ENGINE, "eval": EVAL_REV, "pool_sha": digest(POOL),
           "splits": split, "schedules": plan, "seeds": list(TRAIN_SEEDS), "wait_keep": 0.14,
           "max_epochs": 24, "patience": 5, "root_seed": 6112708, "time_limit_ms": 250,
           "selection": "select BC by validation joint NLL, final by macro dev match score, then dev NLL",
           "control": "compare final and BC on same freeze; scripted is not a training or selection opponent",
           "promotion": "paired macro score gain over Lily IL lower 95% interval > 0, no faults/illegal, late <= 5%",
           "scope": "fixed crforge 16.635.8 generalist; exact deck identities grouped by split"})


def entry(name, model=None):
    device = os.environ.get("ROYALE_DEVICE", "cuda")
    if name == "scripted":
        return {"id": name, "factory": "towerbench.bots.scripted:make"}
    if model is None:
        path, sha = WEIGHTS[name]
        return net_entry(name, path, sha, device)
    factory = "arena_lab.v1_guided:GuidedBot" if model.stem.startswith("guided-") else "arena_lab.v1_policy:RoyaleBot"
    return {"id": name, "factory": factory,
            "args": {"checkpoint": str(model), "sha256": digest(model), "device": device}}


def play(games, roster, folder, timed):
    folder.mkdir(parents=True, exist_ok=True)
    freeze(folder / "roster.json", {"entries": roster, "games": [g.game for g in games], "timed": timed})
    path = folder / "games.jsonl"
    runner.play(games, {"bots": roster}, schedule.load_pool(POOL), INSTALL, TABLES, path,
                envs=int(os.environ.get("ROYALE_ENVS", "12")), jvm_args=JVM, deadline_ms=250 if timed else None)
    result = records(path)
    if len(result) != len(games) or {g.game for g in games} != {r["game"] for r in result}:
        raise ValueError(f"Incomplete schedule: {path}")
    return result


def select_games(phase, shard, parts):
    raw = read(ROOT / "protocol.json")["schedules"][phase]
    return [schedule.GameSpec.from_json(row) for i, row in enumerate(raw) if i // 2 % parts == shard]


def configure():
    import torch
    torch.set_num_threads(int(os.environ.get("ROYALE_THREADS", "2")))
    if os.environ.get("ROYALE_DEVICE", "cuda").startswith("cuda"):
        torch.cuda.set_per_process_memory_fraction(float(os.environ.get("ROYALE_MEMORY_FRACTION", "0.12")))


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("stage", choices=("prepare", "extra", "data", "fit", "plan", "distill", "league",
                                     "dev", "lock", "test", "finish", "verify", "speed", "remainder",
                                     "soft-data", "soft-fit", "guide-fit", "core-prepare","core","core-finish","diagnose"))
    p.add_argument("args", nargs="*")
    a = p.parse_args()
    if a.stage == "prepare":
        prepare()
        return
    if a.stage.startswith("core"):
        from .v1_challenge import prepare as core_prepare,run as core_run,finish as core_finish
        if a.stage=="core-prepare":
            core_prepare()
        else:
            configure()
            (core_run if a.stage=="core" else core_finish)(*a.args)
        return
    configure()
    if a.stage=="diagnose":
        from .v1_diagnose import dispatch as diagnose
        diagnose(a.args[0],a.args[1:])
    elif a.stage == "extra":
        shard, parts = map(int, a.args)
        opponents = [net_entry("agent", *WEIGHTS["lily-il"], os.environ.get("ROYALE_DEVICE", "cuda")),
                     entry("lily-ppo")]
        play(select_games("extra", shard, parts), opponents, ROOT / "extra" / str(shard), False)
    elif a.stage == "speed":
        from .v1_expert import speed
        speed()
    elif a.stage == "remainder":
        shard, parts = map(int, a.args)
        done = set(read(ROOT/"extra-transition.json")["completed"])
        games = [g for g in select_games("extra",shard,parts) if g.game not in done]
        roster = [net_entry("agent", *WEIGHTS["lily-il"], "cpu"), net_entry("lily-ppo", *WEIGHTS["lily-ppo"], "cpu")]
        for teacher in roster:
            teacher["args"]["torch_threads"] = 2
        play(games,roster,ROOT/"extra-cpu"/str(shard),False)
    elif a.stage == "data":
        from .v1_data import extract
        extract(*a.args)
    elif a.stage == "fit":
        from .v1_train import fit
        fit(*a.args)
    elif a.stage in ("soft-data","soft-fit"):
        from .v1_soft import label, fit_soft
        (label if a.stage=="soft-data" else fit_soft)(*a.args)
    elif a.stage == "guide-fit":
        from .v1_guided import fit_guide
        fit_guide()
    elif a.stage == "plan":
        from .v1_search import collect
        collect(*a.args)
    elif a.stage == "distill":
        from .v1_train import distill
        distill(*a.args)
    elif a.stage == "league":
        from .v1_league import train_league
        train_league(*a.args)
    else:
        from .v1_evaluate import dispatch
        dispatch(a.stage, a.args)


if __name__ == "__main__":
    main()
