"""Summarize same-data width, same-budget diversity and natural-time distillation controls."""
import numpy as np

from .towerbench_trial import scores
from .v1_run import ROOT, TRAIN_SEEDS, read, records, select_games, valid_game, write
from .v1_train import selected_bc


def matches(folder):
    rows=[g for path in sorted(folder.glob("*/games.jsonl")) for g in records(path)]
    expected={g.game for g in select_games("dev",0,1)}
    if len(rows)!=len(expected) or {g["game"] for g in rows}!=expected or not all(valid_game(g) for g in rows):
        raise ValueError(f"Incomplete control sample at {folder}")
    stats,by_match=scores(rows)
    paired=np.array([[by_match[r][k] for k in sorted(by_match[r])] for r in ("lily-il","lily-ppo")])
    return {"wins":sum(v["wins"] for v in stats.values()),"games":len(rows),"score":float(paired.mean()),
            "opponents":stats},paired


def effect(delta):
    # Sample training seeds and paired fixtures within each opponent; preserve shared fixtures across seeds.
    rng=np.random.default_rng(67178)
    n,r,m=delta.shape
    seeds=rng.integers(0,n,(8000,n,1,1))
    trials=rng.integers(0,m,(8000,1,r,m))
    samples=delta[seeds,np.arange(r)[None,None,:,None],trials].mean((1,2,3))
    return {"mean":float(delta.mean()),"ci95":np.quantile(samples,[.025,.975]).tolist(),
            "individual_seed_differences":delta.mean((1,2)).tolist()}


def finish():
    results={}
    raw={}
    base=selected_bc()
    names=["soft-student","natural-student"]+[f"{arm}-{s}" for arm in
           ("bc-joint","bc-jointwide","diversity-broad","diversity-concentrated") for s in TRAIN_SEEDS]
    for name in names:
        model=read(ROOT/"models"/(name+".json"))
        folder=ROOT/"dev"/("bc" if name==base else name)
        if not folder.exists():
            folder=ROOT/"diagnostics"/name
        metrics,raw[name]=matches(folder)
        results[name]={"development":metrics,"validation":model["calibrated_validation"],
                       "parameters":model.get("parameters",417507),"epoch":model.get("selected",{}).get("epoch")}
    def contrast(positive,negative):
        return effect(np.stack([raw[f"{positive}-{s}"]-raw[f"{negative}-{s}"] for s in TRAIN_SEEDS]))
    p=[]; a=[]; w=[]
    for path in sorted((ROOT/"soft-data"/"guide-validation").glob("*/*.npz")):
        with np.load(path) as z:
            t=z["types"].astype(np.float32)
            p.extend(1-t[:,0]/t.sum(1)); a.extend(z["act"]!=0); w.extend(z["weight"])
    result={"models":results,"wide_minus_base":contrast("bc-jointwide","bc-joint"),
            "broad_minus_concentrated":contrast("diversity-broad","diversity-concentrated"),
            "natural_minus_sampled":effect((raw["natural-student"]-raw["soft-student"])[None]),
            "soft_validation_sampling":{"rows":len(w),"teacher_event_mean_sampled":float(np.mean(p)),
                 "teacher_event_mean_natural":float(np.average(p,weights=w)),
                 "observed_event_natural":float(np.average(a,weights=w))}}
    write(ROOT/"diagnostics"/"controlled-studies.json",result)
