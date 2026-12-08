"""A separately locked challenge on offensive card combinations absent from our train and dev pools."""
from collections import defaultdict
import os

import numpy as np
import torch
from towerbench import schedule

from .towerbench_trial import net_entry,scores
from .v1_run import POOL,ROOT,WEIGHTS,entry,freeze,play,read,records,valid_game,write

WIN_CONDITIONS = ("Hog Rider","Royal Hogs","Royal Giant","Giant","Goblin Giant","Electro Giant","Golem",
                  "Elixir Golem","Lava Hound","Balloon","Goblin Barrel","Skeleton Barrel","Goblin Drill",
                  "Graveyard","Mortar","X-Bow","Ram Rider","Battle Ram","Wall Breakers","Miner","Goblinstein","Rune Giant")
ARMS=("independent","guided","independent-no-belief","lily-il")


def prepare():
    splits=read(ROOT/"protocol.json")["splits"]
    pool=schedule.load_pool(POOL)
    def core(i):
        return tuple(sorted({c.split(" (")[0] for c in pool[i-1]["cards"]}.intersection(WIN_CONDITIONS)))
    seen={core(i) for i in splits["train"]+splits["validation"]}
    challenge=[i for i in splits["test"] if core(i) and core(i) not in seen]
    other=[i for i in splits["test"] if core(i) in seen and core(i)]
    if not challenge or not other:
        raise ValueError("No genuinely unseen offensive combination")
    rng=np.random.default_rng(218872)
    games=[]
    metadata={}
    for deck in challenge:
        for rival in ("lily-il","lily-ppo"):
            for repeat in range(3):
                m=f"v1-core~{rival}#{deck}-{repeat}"
                seed=int(rng.integers(1,2**31))
                pair=("agent",rival)
                decks=(deck,int(rng.choice(other)))
                if rng.random()<.5:
                    decks=decks[::-1]
                metadata[m]={"core":list(core(deck)),"deck":deck}
                for j,seats in enumerate((pair,pair[::-1])):
                    games.append(schedule.GameSpec("v1-core",f"{m}/g{j}",m,pair,seed,seats,decks).to_json())
    freeze(ROOT/"core"/"protocol.json",{"vocabulary":list(WIN_CONDITIONS),"offensive_cores":{str(i):list(core(i)) for i in challenge},
           "selection":"absent from all of our train AND validation pool by exact sorted offensive core",
           "samples":metadata,"arms":list(ARMS),"games":games})


def run(arm,shard,parts):
    if arm not in ARMS:
        raise ValueError(arm)
    lock=read(ROOT/"test-lock.json")
    spec=read(ROOT/"core"/"protocol.json")
    key=lock["independent"] if arm.startswith("independent") else lock["guided"]
    torch.set_num_threads(1)
    if arm=="lily-il":
        learner=net_entry("agent",*WEIGHTS["lily-il"],os.environ.get("ROYALE_DEVICE","cpu"))
    else:
        item=lock["roster"][key]
        learner=entry("agent",ROOT/"models"/(item["name"]+".pt"))
        if learner["args"]["sha256"]!=item["sha256"]:
            raise ValueError("Core evaluation weight differs from test lock")
        if arm.endswith("no-belief"):
            learner["args"]["belief"]=False
    games=[schedule.GameSpec.from_json(g) for i,g in enumerate(spec["games"]) if i//2%int(parts)==int(shard)]
    play(games,[learner,entry("lily-il"),entry("lily-ppo")],ROOT/"core"/arm/str(shard),True)


def finish():
    from towerbench import replay
    from .v1_run import INSTALL,JVM,TABLES
    plan=read(ROOT/"core"/"protocol.json")
    result={}
    paired={}
    for arm in ARMS:
        games=[r for f in sorted((ROOT/"core"/arm).glob("*/games.jsonl")) for r in records(f)]
        if {g["game"] for g in games}!={s["game"] for s in plan["games"]} or len(games)!=len(plan["games"]):
            raise ValueError("Incomplete held-out core schedule")
        group=defaultdict(list)
        for g in games:
            if not valid_game(g):
                raise ValueError("Invalid challenge game")
            meta=plan["samples"][g["matchup"]]
            s=g["seats"].index("agent")
            key=tuple(meta["core"])
            value=g["score_seat0"] if s==0 else 1-g["score_seat0"]
            group[" + ".join(key)].append(value)
            group["own" if g["decks"][s]==meta["deck"] else "opponent"].append(value)
        metrics,paired[arm]=scores(games)
        checked=replay.check(games,schedule.load_pool(POOL),INSTALL,TABLES,jvm_args=JVM)
        if not all(c["ok"] for c in checked):
            raise ValueError("Core replay mismatch")
        write(ROOT/"core"/arm/"replay-check.json",checked)
        result[arm]={"games":len(games),"wins":sum(s["wins"] for s in metrics.values()),"opponents":metrics,
                     "groups":{k:{"n":len(v),"score":float(np.mean(v))} for k,v in group.items()}}
    a,b=paired["independent"],paired["independent-no-belief"]
    differences=np.array([a[r][m]-b[r][m] for r in a for m in a[r]])
    rng=np.random.default_rng(17344)
    boot=rng.choice(differences,(10000,len(differences)),replace=True).mean(1)
    write(ROOT/"core"/"results.json",{"arms":result,"core_ids":plan["offensive_cores"],
          "inference_belief_ablation":{"mean":float(differences.mean()),"matchup_bootstrap_ci95":np.quantile(boot,[.025,.975]).tolist()}})
