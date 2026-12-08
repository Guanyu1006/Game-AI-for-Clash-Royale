"""Versioned two-player league: generalist, targeted sparring policy and fixed opponents."""
import hashlib
import math
import os
from pathlib import Path

import numpy as np
import torch
from torch.nn import functional as F
from towerbench import schedule

from .v1_features import pad_units
from .v1_policy import inputs, load_model
from .v1_run import POOL, ROOT, digest, entry, freeze, play, read, records, valid_game, write
from .v1_train import ReplayDataset, calibrate, save_model, selected_bc, weighted

LEAGUE_RIVALS = ("lily-il","lily-ppo","current","history","specialist")
PARTS = 8


def checkpoint(name):
    return ROOT/"models"/(name+".pt")


def folder(round_):
    return ROOT/"league"/f"round-{round_}"


def previous(round_):
    if round_==101:
        return "guided-search","league-specialist-1"
    if round_==102:
        return "guided-league-1","league-specialist-101"
    if round_ == 1:
        return "search-student",selected_bc()
    return f"league-main-{round_-1}",f"league-specialist-{round_-1}"


def protocol(round_):
    directory = folder(round_)
    path = directory/"schedule.json"
    if path.exists():
        return read(path)
    train = read(ROOT/"protocol.json")["splits"]["train"]
    main,special = previous(round_)
    history = ("search-student" if round_>=101 else selected_bc() if round_<=2 else f"league-main-{round_-2}")
    rivals = dict(current=main,history=history,specialist=special)
    rng = np.random.default_rng(645314+round_)
    weakness = {r:.5 for r in LEAGUE_RIVALS}
    hard = []
    if round_>1 and round_!=101:
        for p in sorted(folder(round_-1).glob("roll-*/games.jsonl")):
            for g in records(p):
                if "/main/" not in g["game"]:
                    continue
                seat = g["seats"].index("agent")
                score = g["score_seat0"] if seat==0 else 1-g["score_seat0"]
                rival = g["seats"][1-seat]
                weakness[rival] = .80*weakness[rival]+.20*(1-score)
                if score<.5:
                    hard.append(g["decks"][seat])
    weights = np.array([.35+weakness[r] for r in LEAGUE_RIVALS])
    weights /= weights.sum()
    pool = schedule.load_pool(POOL)
    pressure = [i for i in train if set(pool[i-1]["crforge"]["cards"]) &
                {"HogRider","Balloon","RoyalHogs","RamRider","BattleRam","GoblinBarrel","LavaHound"}]
    pairs = []
    for role,count in (("main",32),("special",8)):
        names = list(LEAGUE_RIVALS)*2 if role=="main" else []
        if role=="main":
            names += list(rng.choice(LEAGUE_RIVALS,count-len(names),p=weights))
            rng.shuffle(names)
        for i in range(count):
            rival = names[i] if role=="main" else "current"
            seed = int(rng.integers(1,2**31-1))
            matchup=f"v1-league-{round_}/{role}/{i:03d}"
            # A specialist always trains against the current main using a pressure deck.
            challenger = int(rng.choice(pressure or train)) if role=="special" else int(rng.choice(train))
            opponent_deck = int(rng.choice(hard or train)) if role=="special" else int(rng.choice(train))
            for switch in (0,1):
                seats = ("agent",rival) if switch==0 else (rival,"agent")
                decks = ((challenger,opponent_deck) if switch==0 else (opponent_deck,challenger)) if role=="special" else (challenger,opponent_deck)
                pairs.append(schedule.GameSpec(f"league-{round_}",f"{matchup}/g{switch}",matchup,
                                               ("agent",rival),seed,seats,decks).to_json())
    manifest = {"main":main,"special":special,"rivals":rivals,"games":pairs,
                "checkpoint_hashes":{n:digest(checkpoint(n)) for n in set([main,special,*rivals.values()])},
                "weakness_weights":dict(zip(LEAGUE_RIVALS,weights.tolist()))}
    freeze(path,manifest)
    return manifest


def collect(round_, shard, parts):
    pr = protocol(round_)
    games = [schedule.GameSpec.from_json(s) for s in pr["games"]]
    root = folder(round_)/f"roll-{shard}"
    root.mkdir(parents=True,exist_ok=True)
    joined = []
    for role in ("main","special"):
        subset = [g for i,g in enumerate(games) if i//2%parts==shard and f"/{role}/" in g.game]
        if not subset:
            continue
        learner = entry("agent",checkpoint(pr[role]))
        learner["args"]["trace_dir"] = str(root/role/"traces")
        roster = [learner]
        for name in sorted({seat for g in subset for seat in g.seats}-{"agent"}):
            roster.append(entry(name,checkpoint(pr["rivals"][name])) if name in pr["rivals"] else entry(name))
        joined += play(subset,roster,root/role,False)
    if not all(valid_game(g) for g in joined):
        raise ValueError("Invalid on-policy episode")
    import json
    temp=root/"all.partial"
    temp.write_text("".join(json.dumps(g,separators=(",",":"))+"\n" for g in joined))
    temp.replace(root/"games.jsonl")


def training_arrays(round_, role, shaping=0.):
    source = folder(round_)
    shards = sorted(source.glob("roll-*/games.jsonl"))
    if len(shards)!=PARTS:
        raise ValueError("Incomplete league shards")
    blocks = []
    outcomes = {}
    for p in shards:
        for g in records(p):
            if f"/{role}/" not in g["game"]:
                continue
            s = g["seats"].index("agent")
            score = g["score_seat0"] if s==0 else 1-g["score_seat0"]
            outcomes.setdefault(g["seats"][1-s],[]).append(score)
            name = hashlib.sha256(f"{g['game']}/{s}".encode()).hexdigest()+".npz"
            with np.load(p.parent/role/"traces"/name) as z:
                chunk={k:z[k] for k in z.files}
            if len(chunk["act"])!=g["decisions"][s]+1 or np.count_nonzero(chunk["act"])!=len(g["actions"][s]):
                raise ValueError("Trace length differs from applied match actions")
            expected = dict(g["actions"][s])
            ticks = np.arange(len(chunk["act"]))*5
            pos = np.flatnonzero(chunk["act"])
            if any(expected.get(int(ticks[i]))!=int(chunk["act"][i]) for i in pos):
                raise ValueError("Trace action differs from runner receipt")
            values = chunk["old_value"].astype(np.float32)
            potential=np.zeros(len(values)+1,np.float32)
            if shaping:
                from .v1_features import Codec
                from .v1_run import read
                header=chunk["header"]
                codec=Codec(read(next((ROOT/"data"/"train").glob("*/spec.json"))))
                indices=np.array(codec.towers)
                hp=header[:,indices].astype(np.float32).copy()
                initial=header[0,indices+1].astype(np.float32)
                if (initial<=0).any():
                    raise ValueError("Missing starting tower HP for reward control")
                for t in range(1,len(hp)):
                    hp[t]=np.where(hp[t]<0,hp[t-1],hp[t])
                potential[:-1]=shaping*(hp[:,:3].sum(1)/initial[:3].sum()-hp[:,3:].sum(1)/initial[3:].sum())
            advantage = np.empty_like(values)
            carry = 0.
            for k in range(len(values)-1,-1,-1):
                following = 2*score-1 if k==len(values)-1 else .999*values[k+1]
                carry = following-values[k]+.999*potential[k+1]-potential[k]+.999*.97*carry
                advantage[k]=carry
            chunk["adv"] = advantage
            chunk["target"] = advantage+values
            blocks.append(chunk)
    d={k:pad_units([b[k] for b in blocks]) if k=="units" else np.concatenate([b[k] for b in blocks])
       for k in blocks[0]}
    d["adv"] = (d["adv"]-d["adv"].mean())/max(.05,d["adv"].std())
    return d,{k:{"games":len(v),"score":float(np.mean(v))} for k,v in outcomes.items()}


def update(round_,role,shaping=0.):
    device=os.environ.get("ROYALE_DEVICE","cuda")
    pr=protocol(round_)
    model=load_model(checkpoint(pr[role]),device)
    model.train()
    root=load_model(checkpoint(selected_bc()),device)
    d,match = training_arrays(round_,role,shaping)
    if pr[role].startswith("guided-"):
        return update_guided(round_,pr[role],d,match,device)
    valid=ReplayDataset(["validation"])
    rng=np.random.default_rng(50172+round_+(role=="special")*100)
    torch.manual_seed(7987+round_)
    # Uncalibrated values may now learn from true returns. PPO ratios use the certified old actions.
    model.calibration["value_gain"]=1.
    opt=torch.optim.AdamW(model.parameters(),lr=.000065 if role=="main" else .00012,weight_decay=.0002)
    curve=[]
    for epoch in range(3):
        sums=np.zeros(6)
        order=rng.permutation(len(d["act"]))
        for idx in np.array_split(order,math.ceil(len(order)/128)):
            mask=np.unpackbits(d["mask"][idx],axis=1,count=model.spec["actions"]).astype(bool)
            x=inputs(model,d["header"][idx],d["units"][idx],d["memory"][idx],mask,device)
            tensor=lambda key:torch.as_tensor(d[key][idx],device=device)
            with torch.autocast("cuda",dtype=torch.bfloat16,enabled=device=="cuda"):
                out=model(*x)
                with torch.no_grad():
                    ref=root(*x)["logp"].float()
            full=out["logp"].float()
            lp=full.gather(1,tensor("act").long()[:,None]).flatten()
            change=(lp-tensor("old_logp")).clamp(-12,12)
            ratio=change.exp()
            adv=tensor("adv")
            policy=-torch.minimum(ratio*adv,ratio.clamp(.85,1.15)*adv).mean()
            value=F.smooth_l1_loss(out["value"].float(),tensor("target").clamp(-1,1))
            entropy=-(full.exp()*full).sum(1).mean()
            kl=(full.exp()*(full-ref)).sum(1).mean()
            loss=policy+.34*value+(.035 if role=="main" else .015)*kl-.003*entropy
            opt.zero_grad(set_to_none=True)
            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(),1.5,error_if_nonfinite=True)
            opt.step()
            stats=torch.stack((policy,value,entropy,kl,(ratio-1-change).mean(),((ratio-1).abs()>.15).float().mean()))
            sums+=stats.detach().float().cpu().numpy()*len(idx)
        row=dict(zip(("policy","value","entropy","anchor_kl","behavior_kl","clip_fraction"),(sums/len(order)).tolist()))
        curve.append(row)
        print("PPO",role,round_,epoch+1,row,flush=True)
        if row["behavior_kl"]>.04:
            break
    metrics=calibrate(model,valid,device)
    name="diagnostic-shaped" if shaping else f"league-{'main' if role=='main' else 'specialist'}-{round_}"
    path=checkpoint(name)
    save_model(path,model)
    write(path.with_suffix(".json"),{"name":name,"sha256":digest(path),"parent":pr[role],"seed":round_,
                                 "steps":len(d["act"]),"actual_games":sum(s["games"] for s in match.values()),
                                 "match":match,"ppo":curve,"calibrated_validation":metrics,"calibration":model.calibration,
                                 "tower_potential_scale":shaping})


def update_guided(round_,base,d,match,device):
    from .v1_guided import load_guide,save_guided,trainable,validation
    model=load_model(checkpoint(base),device)
    guide=load_guide(checkpoint(base),device)
    model.train()
    guide.train()
    groups=trainable(model,guide)
    groups[0]["lr"],groups[1]["lr"]=.0008,.00006
    opt=torch.optim.AdamW(groups,weight_decay=.0002)
    rng=np.random.default_rng(92271+round_)
    curve=[]
    for ep in range(3):
        sums=np.zeros(6)
        for idx in np.array_split(rng.permutation(len(d["act"])),math.ceil(len(d["act"])/112)):
            mask=np.unpackbits(d["mask"][idx],axis=1,count=model.spec["actions"]).astype(bool)
            x=inputs(model,d["header"][idx],d["units"][idx],d["memory"][idx],mask,device)
            tensor=lambda key:torch.as_tensor(d[key][idx],device=device)
            prior=tensor("teacher_log").float().masked_fill(~x[3],-1e4).log_softmax(1)
            out=model(*x)
            lp=guide(out,prior,tensor("teacher_value"),x[0],x[3],model)
            chosen=lp.gather(1,tensor("act").long()[:,None]).flatten()
            delta=(chosen-tensor("old_logp")).clamp(-12,12)
            ratio=delta.exp()
            adv=tensor("adv")
            clipped=-torch.minimum(ratio*adv,ratio.clamp(.85,1.15)*adv).mean()
            value=F.smooth_l1_loss(out["value"],tensor("target").clamp(-1,1))
            entropy=-(lp.exp()*lp).sum(1).mean()
            kl=(lp.exp()*(lp-prior)).sum(1).mean()
            loss=clipped+.25*value+.08*kl-.001*entropy
            opt.zero_grad(set_to_none=True)
            loss.backward()
            torch.nn.utils.clip_grad_norm_([p for g in opt.param_groups for p in g["params"]],1.5,error_if_nonfinite=True)
            opt.step()
            m=torch.stack((clipped,value,entropy,kl,(ratio-1-delta).mean(),((ratio-1).abs()>.15).float().mean()))
            sums+=len(idx)*m.detach().cpu().numpy()
        row=dict(zip(("policy","value","entropy","teacher_kl","behavior_kl","clip_fraction"),(sums/len(d["act"])).tolist()))
        curve.append(row)
        print("guided PPO",round_,ep+1,row,flush=True)
        if row["behavior_kl"]>.035:
            break
    name=f"guided-league-{round_-100}"
    path=checkpoint(name)
    save_guided(path,model,guide)
    write(path.with_suffix(".json"),{"name":name,"sha256":digest(path),"parent":base,
          "actual_games":sum(s["games"] for s in match.values()),"steps":len(d["act"]),"match":match,
          "ppo":curve,"calibrated_validation":validation(path,device)})


def train_league(stage,round_,*args):
    round_=int(round_)
    if stage=="prepare":
        protocol(round_)
    elif stage=="collect":
        collect(round_,*map(int,args))
    elif stage=="learn":
        update(round_,*args)
    else:
        raise ValueError(stage)
