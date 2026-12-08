"""Fixed-volume demonstration diversity experiment, registered on training fixtures only."""
import math
import os

import numpy as np
import torch

from .v1_data import sources
from .v1_policy import RoyalePolicy, load_model
from .v1_run import ROOT, TRAIN_SEEDS, digest, freeze, read, records, write
from .v1_train import ReplayDataset, calibrate, pass_data, save_model, supervised


def protocol():
    groups={}
    paths,_=sources("extra")
    for p in paths:
        for g in records(p):
            groups.setdefault(g["matchup"],[]).append(g)
    if len(groups)!=192 or any(len(gs)!=2 or len({(g["seed"],tuple(g["decks"])) for g in gs})!=1 for gs in groups.values()):
        raise ValueError("Expected 192 matched teacher fixtures with two swapped bot seats")
    result={"teacher":"Lily IL vs Lily PPO; 2 swapped games per fixture","seeds":list(TRAIN_SEEDS),
            "design":"same 64 fixture pairs, in count only; choose by novelty of appearing deck IDs; same minibatch count",
            "epochs":8,"updates_per_epoch":96,"batch_size":112,"arms":{}}
    for name in ("broad","concentrated"):
        rng=np.random.default_rng(782315)
        order=list(rng.permutation(sorted(groups)))
        seen=set()
        picked=[]
        for _ in range(64):
            ranks=[len(set(groups[k][0]["decks"])-seen) for k in order]
            i=int(np.argmax(ranks) if name=="broad" else np.argmin(ranks))
            k=order.pop(i)
            seen.update(groups[k][0]["decks"])
            picked.extend(g["game"] for g in groups[k])
        result["arms"][name]={"games":sorted(picked),"deck_ids":sorted(seen)}
    freeze(ROOT/"diagnostics"/"diversity-protocol.json",result)
    return result


def train(index):
    config=protocol()
    seed=TRAIN_SEEDS[int(index)]
    device=os.environ.get("ROYALE_DEVICE","cuda")
    data=ReplayDataset(["extra"])
    valid=ReplayDataset(["validation"])
    ordered=[]
    for p in sorted((ROOT/"data"/"extra").glob("*/*.npz")):
        gs=np.asarray(read(p.with_suffix(".json"))["games"])
        with np.load(p) as z:
            ordered.extend(gs[z["env"]])
    if len(ordered)!=data.size:
        raise ValueError("Invalid game indices for the diversity comparison")
    torch.set_float32_matmul_precision("high")
    for key,arm in config["arms"].items():
        name=f"diversity-{key}-{seed}"
        path=ROOT/"models"/(name+".pt")
        if path.with_suffix(".json").exists():
            continue
        idx=np.flatnonzero(np.isin(ordered,arm["games"]))
        torch.manual_seed(seed)
        model=RoyalePolicy(data.spec).to(device)
        opt=torch.optim.AdamW(model.parameters(),lr=.0008,weight_decay=.00015)
        best=math.inf
        curve=[]
        for ep in range(config["epochs"]):
            rng=np.random.default_rng(seed+ep)
            model.train()
            for _ in range(config["updates_per_epoch"]):
                x,y=data.batch(rng.choice(idx,config["batch_size"]),model,device)
                with torch.autocast("cuda",dtype=torch.bfloat16,enabled=device=="cuda"):
                    out=model(*x)
                loss,_=supervised(out,y,.14)
                opt.zero_grad(set_to_none=True)
                loss.backward()
                torch.nn.utils.clip_grad_norm_(model.parameters(),3,error_if_nonfinite=True)
                opt.step()
            val=pass_data(model,valid,None,None,device)
            curve.append({"epoch":ep+1,"validation":val})
            if val["joint_nll"]<best:
                best=val["joint_nll"]
                save_model(path,model)
            write(path.with_suffix(".curve.json"),curve)
            print(name,ep+1,round(val["joint_nll"],4),flush=True)
        model=load_model(path,device)
        metrics=calibrate(model,valid,device)
        save_model(path,model)
        write(path.with_suffix(".json"),{"name":name,"seed":seed,"games":len(arm["games"]),"decks":len(arm["deck_ids"]),
                 "rows":len(idx),"gradient_updates":config["epochs"]*config["updates_per_epoch"],
                 "calibrated_validation":metrics,"sha256":digest(path)})
