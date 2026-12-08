"""Pre-test locking, paired comparisons, end-to-end timing and independent replay audit."""
import hashlib
import os
from pathlib import Path

import numpy as np
import torch
from towerbench import replay, runner, schedule

from .towerbench_trial import RIVALS, paired_difference, scores, net_entry
from .v1_policy import load_model
from .v1_run import INSTALL, JVM, POOL, ROOT, TABLES, TRAIN_SEEDS, WEIGHTS, digest, entry, freeze, play, read, records, select_games, valid_game, write
from .v1_train import ReplayDataset, selected_bc


def resolve(key):
    if key=="bc":
        return selected_bc()
    if key=="factor":
        entries=[read(ROOT/"models"/f"bc-factor-{s}.json") for s in TRAIN_SEEDS]
        return min(entries,key=lambda r:r["calibrated_validation"]["joint_nll"])["name"]
    return key


def identity(key):
    name=resolve(key)
    if name in WEIGHTS:
        return WEIGHTS[name][1]
    return digest(ROOT/"models"/(name+".pt"))


def play_phase(phase,key,shard,parts):
    torch.set_num_threads(1)
    if phase=="test":
        locked=read(ROOT/"test-lock.json")
        if key not in locked["roster"] or identity(key)!=locked["roster"][key]["sha256"]:
            raise ValueError("Unregistered test checkpoint")
    name=resolve(key)
    device=os.environ.get("ROYALE_DEVICE","cpu")
    learner=net_entry("agent",*WEIGHTS[name],device) if name in WEIGHTS else entry("agent",ROOT/"models"/(name+".pt"))
    games=select_games(phase,int(shard),int(parts))
    rivals=sorted({s for g in games for s in g.seats}-{"agent"})
    roster=[learner,*[entry(r) for r in rivals]]
    play(games,roster,ROOT/phase/key/str(shard),True)


def all_rows(phase,key):
    paths=sorted((ROOT/phase/key).glob("*/games.jsonl"))
    rows=[r for p in paths for r in records(p)]
    expected={g.game for g in select_games(phase,0,1)}
    if len(rows)!=len(expected) or {r["game"] for r in rows}!=expected:
        raise ValueError(f"Incomplete or duplicated {phase} games for {key}")
    return rows


def main_score(metrics):
    return float(np.mean([s["score"] for s in metrics.values()]))


def lock(keys):
    candidates={}
    for key in keys:
        rows=all_rows("dev",key)
        stats,_=scores(rows)
        if not all(valid_game(g) for g in rows) or any(s["late"]/max(1,s["decisions"])>.05 for s in stats.values()):
            raise ValueError(f"Ineligible validation run: {key}")
        card=read(ROOT/"models"/(resolve(key)+".json"))
        candidates[key]={"macro":main_score(stats),"scores":stats,
                         "nll":card["calibrated_validation"]["joint_nll"],"sha256":identity(key)}
    select=lambda group:min(group,key=lambda k:(-candidates[k]["macro"],candidates[k]["nll"]))
    chosen=select(keys)
    independent=select([k for k in keys if not k.startswith("guided-")])
    guided=select([k for k in keys if k.startswith("guided-")])
    # Report the full trained league model even when an earlier stage is selected.
    roster=list(dict.fromkeys([chosen,independent,guided,"bc","factor","soft-student","search-student",
                              "league-main-3","guided-league-2","lily-il","lily-ppo"]))
    arms={}
    for mode in ("factor","joint"):
        for seed in TRAIN_SEEDS:
            name=f"bc-{mode}-{seed}"
            alias=next((k for k in roster if resolve(k)==name),name)
            if alias not in roster:
                roster.append(alias)
            arms[f"{mode}-{seed}"]=alias
    freeze(ROOT/"test-lock.json",{"champion":chosen,"independent":independent,"guided":guided,"matched_arms":arms,
           "decision":"validation macro then validation joint NLL",
           "development":candidates,"roster":{k:{"name":resolve(k),"sha256":identity(k)} for k in roster},
           "policy_sources":{f:digest(Path(__file__).with_name(f)) for f in
                             ("v1_policy.py","v1_features.py","v1_run.py","v1_evaluate.py")}})
    print("locked",chosen,{k:v["macro"] for k,v in candidates.items()},flush=True)


def verify():
    """Exercise the real single-seat decision interface on disjoint hidden opponent decks."""
    from .v1_features import HISTORY
    from .v1_search import predict,public_equal,world_decks
    from .v1_data import reset_batch
    device=os.environ.get("ROYALE_DEVICE","cpu")
    model=load_model(ROOT/"models"/(selected_bc()+".pt"),device)
    pool=schedule.load_pool(POOL)
    train=read(ROOT/"protocol.json")["splits"]["train"]
    rng=np.random.default_rng(871594)
    comparisons, identities, max_error = 0,set(),0.
    with torch.inference_mode(),runner.make_vector(3,INSTALL,TABLES,False,JVM) as v:
        for attempt in range(25):
            result=world_decks(pool,train,rng)
            if result is None:
                continue
            own,decks=result
            seed=int(rng.integers(1,2**31))
            seat=attempt%2
            rows=[{"decks":([own,d] if seat==0 else [d,own]),"seed":seed} for d in decks]
            reset_batch(v,rows,pool)
            mem=np.zeros((3,HISTORY,4),np.int16)
            for j in range(28):
                if not public_equal(v,seat):
                    break
                out,mem=predict(model,v.observations[:,seat],v.masks[:,seat],mem,device)
                p=out["logp"].exp().cpu().numpy()
                maximum=float(np.abs(p-p[:1]).max())
                if maximum>2e-6 or not np.isfinite(p).all() or (p[~v.masks[:,seat].astype(bool)]!=0).any():
                    raise ValueError("Hidden-state or legality regression")
                max_error=max(max_error,maximum)
                comparisons+=1
                identities.update(decks)
                act=np.zeros((3,2),np.int32)
                if j in (20,24):
                    legal=np.flatnonzero(v.masks[0,seat])
                    act[:,seat]=int(rng.choice(legal))
                v.step(act)
    if comparisons<20:
        raise ValueError("Insufficient comparable public observations")
    write(ROOT/"information-check.json",{"public_comparisons":comparisons,"opponent_decks":len(identities),
          "max_probability_difference":max_error,"source":"separately initialized independent hidden worlds, both seats"})


def finish():
    locked=read(ROOT/"test-lock.json")
    results,paired={},{}
    audits={}
    for key in locked["roster"]:
        rows=all_rows("test",key)
        stats,pairs=scores(rows)
        results[key]={"macro":main_score(stats),"opponents":stats,
                      "wins":sum(v["wins"] for v in stats.values()),"draws":sum(v["draws"] for v in stats.values()),
                      "losses":sum(v["losses"] for v in stats.values()),"games":len(rows)}
        paired[key]=pairs
        cache=ROOT/"test"/key/"replay-check.json"
        if cache.exists():
            checks=read(cache)
        else:
            checks=replay.check(rows,schedule.load_pool(POOL),INSTALL,TABLES,jvm_args=JVM)
            write(cache,checks)
        if len(checks)!=len(rows) or not all(r["ok"] for r in checks):
            raise ValueError(f"Replay mismatch for {key}")
        audits[key]=len(checks)
    selected=locked["champion"]
    contrasts={key:paired_difference(paired[key],paired[selected],7781) for key in paired if key!=selected}
    effects=[]
    for seed in TRAIN_SEEDS:
        factor=paired[locked["matched_arms"][f"factor-{seed}"]]
        joint=paired[locked["matched_arms"][f"joint-{seed}"]]
        effects.append([[joint[r][k]-factor[r][k] for k in sorted(factor[r])] for r in RIVALS])
    delta=np.array(effects)
    rng=np.random.default_rng(321097)
    boots=[]
    for _ in range(10000):
        seeds=rng.integers(0,len(TRAIN_SEEDS),size=len(TRAIN_SEEDS))
        pairs=rng.integers(0,delta.shape[2],size=(len(RIVALS),delta.shape[2]))
        boots.append(delta[seeds[:,None,None],np.arange(len(RIVALS))[None,:,None],pairs[None,:,:]].mean())
    good=all(s["invalid"]==0 and s["illegal"]==0 and s["errors"]==0 and s["late"]/max(1,s["decisions"])<=.05
             for s in results[selected]["opponents"].values())
    report={"selected":selected,"independent":locked["independent"],"guided":locked["guided"],
            "results":results,"paired_vs":contrasts,"audited":audits,
            "matched_three_seed_joint_minus_factor":{"mean":float(delta.mean()),"ci95":np.quantile(boots,[.025,.975]).tolist(),
                                                     "by_seed":delta.mean((1,2)).tolist()},
            "promoted_over_il":bool(good and contrasts["lily-il"]["cluster_bootstrap_95"][0]>0),
            "scope":"all outcomes in the pinned structured 1v1 simulator"}
    write(ROOT/"results.json",report)
    print(selected,results[selected],flush=True)


def dispatch(stage,args):
    if stage in ("test","dev"):
        play_phase(stage,*args)
    elif stage=="lock":
        lock(args)
    elif stage=="verify":
        verify()
    elif stage=="finish":
        finish()
    else:
        raise ValueError(stage)
