"""Distil a teacher's action distributions on exact replays, including unplayed cards' tiles."""
import math
import os

import numpy as np
import torch
from torch.nn import functional as F
from towerbench import runner,schedule
from clashai.model.policy import type_probs

from .v1_data import reset_batch,sources
from .v1_expert import Expert
from .v1_features import Codec,HISTORY,pad_units,specification
from .v1_policy import inputs,load_model
from .v1_run import INSTALL,JVM,POOL,ROOT,TABLES,digest,read,records,write
from .v1_train import ReplayDataset,calibrate,pass_data,save_model,selected_bc,supervised


@torch.inference_mode()
def predictions(teacher,obs,mask):
    net,spec,device=teacher.net,teacher.net.spec,teacher.device
    counts=np.minimum(obs[:,spec.header["entity_count"][0]],net.config.max_entities)
    n=max(1,int(counts.max()))
    headers=torch.as_tensor(np.ascontiguousarray(obs[:,:spec.header_ints]),device=device)
    u=obs[:,spec.header_ints:spec.header_ints+n*spec.entity_ints].reshape(len(obs),n,-1)
    units=torch.as_tensor(np.ascontiguousarray(u),device=device)
    allowed=torch.as_tensor(mask.astype(bool),device=device)
    valid=torch.as_tensor(np.arange(n)[None,:]<counts[:,None],device=device)
    with torch.autocast("cuda",dtype=torch.bfloat16,enabled=device=="cuda"):
        out=net(headers,units,valid)
        types=type_probs(out["type_logits"].float(),spec.type_mask(allowed),1.,1.)
        logits=net.tile_logits_all(out).float()
        legal=allowed[:,1:1+spec.hand_slots*logits.size(2)].reshape_as(logits)
        tiles=logits.masked_fill(~legal,-1e4).softmax(2)*legal
    return types.cpu().numpy().astype(np.float16),tiles.cpu().numpy().astype(np.float16),out["value"].float().cpu().numpy().reshape(-1)


def label(part,shard,parts):
    teacher=Expert("lily-ppo",os.environ.get("ROYALE_DEVICE","cuda"))
    paths,_=sources("validation" if part=="guide-validation" else part)
    games=sorted([r for p in paths for r in records(p)],key=lambda r:r["game"])[int(shard)::int(parts)]
    folder=ROOT/"soft-data"/part/shard
    folder.mkdir(parents=True,exist_ok=True)
    pool=schedule.load_pool(POOL)
    natural=read(ROOT/"protocol.json")["splits"]["train"]
    n=min(12,len(games))
    count=0
    with runner.make_vector(n,INSTALL,TABLES,False,JVM) as v:
        codec=Codec(specification(v,pool,natural))
        for wave in range(0,len(games),n):
            batch=games[wave:wave+n]
            file=folder/f"wave-{wave:04d}.npz"
            if file.exists():
                with np.load(file) as z:
                    count+=len(z["header"])
                continue
            padded=batch+[batch[-1]]*(n-len(batch))
            reset_batch(v,padded,pool)
            live=np.arange(n)<len(batch)
            cmds=[[dict(side) for side in r["actions"]] for r in padded]
            hashes=[dict(r["state_hashes"]) for r in padded]
            select=[]
            for r in padded:
                rng=np.random.default_rng([r["seed"],1712])
                steps=np.arange(0,r["end_tick"],5)
                select.append(set(rng.choice(steps,min(len(steps),36),replace=False).tolist()))
            mem=np.zeros((n,2,HISTORY,4),np.int16)
            pending=[]
            chunks={}
            def flush():
                if not pending:
                    return
                obs=np.stack([t[0] for t in pending])
                mask=np.stack([t[1] for t in pending])
                h,u=codec.compact(obs)
                types,tiles,val=predictions(teacher,obs,mask)
                for k,arr in {"header":h,"units":u,"memory":np.stack([t[2] for t in pending]),
                              "mask":np.packbits(mask,axis=1),"types":types,"tiles":tiles,"teacher_value":val,
                              "act":np.array([t[3] for t in pending],np.int16),
                              "weight":np.array([t[4] for t in pending],np.float32),
                              "outcome":np.array([t[5] for t in pending],np.float32)}.items():
                    chunks.setdefault(k,[]).append(arr)
                pending.clear()
            while live.any():
                es=np.flatnonzero(live)
                ticks=v.infos[:,v.schema.info["tick"]].copy()
                acts=np.zeros((n,2),np.int32)
                for s in (0,1):
                    mem[es,s]=codec.memory(v.observations[es,s,:codec.height],mem[es,s])
                for e in es:
                    t=int(ticks[e])
                    if t in hashes[e] and runner.obs_hash(v,e)!=hashes[e][t]:
                        raise ValueError("Soft teacher state differs from source replay")
                    acts[e]=[side.get(t,0) for side in cmds[e]]
                    for s in (0,1):
                        if t in select[e] or acts[e,s]!=0:
                            possible=math.ceil(padded[e]["end_tick"]/5)
                            weight=1. if acts[e,s] else possible/max(1,len(select[e]))
                            outcome=padded[e]["score_seat0"] if s==0 else 1-padded[e]["score_seat0"]
                            pending.append((v.observations[e,s].copy(),v.masks[e,s].copy(),mem[e,s].copy(),
                                            acts[e,s],weight,outcome))
                            if len(pending)>=40:
                                flush()
                v.step(acts)
                for e in es[v.dones[es].astype(bool)]:
                    if runner.obs_hash(v,e)!=hashes[e].get(int(v.infos[e,v.schema.info["tick"]])):
                        raise ValueError("Soft label replay terminal mismatch")
                    live[e]=False
            flush()
            data={k:pad_units(bs) if k=="units" else np.concatenate(bs) for k,bs in chunks.items()}
            tmp=file.with_suffix(".partial.npz")
            np.savez_compressed(tmp,**data)
            tmp.replace(file)
            count+=len(data["header"])
            print("soft labels",part,shard,wave,count,flush=True)
    write(folder/"complete.json",{"games":len(games),"labels":count,"source":"lily-ppo","part":part})


def replay_weights(batch,headers,codec):
    """Restore exact inclusion probabilities from the original sampling seed and action log."""
    chosen=[]
    commands=[]
    lengths=[]
    for g in batch:
        ticks=np.arange(0,g["end_tick"],5)
        rng=np.random.default_rng([g["seed"],1712])
        chosen.append(set(rng.choice(ticks,min(len(ticks),36),replace=False).tolist()))
        commands.append([dict(v) for v in g["actions"]])
        lengths.append(len(ticks))
    rows=[]
    for tick in range(0,max(g["end_tick"] for g in batch),5):
        for i,g in enumerate(batch):
            if tick>=g["end_tick"]:
                continue
            for seat in (0,1):
                action=commands[i][seat].get(tick,0)
                if action or tick in chosen[i]:
                    rows.append((tick,seat,1. if action else lengths[i]/len(chosen[i])))
    rows=np.asarray(rows)
    if len(rows)!=len(headers) or not np.array_equal(rows[:,:2],headers[:,[codec.h["tick"][0],codec.h["seat"][0]]]):
        raise ValueError("Could not align sampling probabilities to stored teacher examples")
    return rows[:,2].astype(np.float32)


def soft_table(parts,natural=False):
    zs=[]
    codec=Codec(read(ROOT/"data"/"train"/"0"/"spec.json")) if natural else None
    for part in parts:
        if natural:
            paths,_=sources(part)
            games=sorted([g for p in paths for g in records(p)],key=lambda r:r["game"])
            shards=len(list((ROOT/"soft-data"/part).glob("*/complete.json")))
        for f in sorted((ROOT/"soft-data"/part).glob("*/*.npz")):
            if not (f.parent/"complete.json").exists():
                raise ValueError(f"Missing soft label receipt: {f.parent}")
            with np.load(f) as z:
                block={k:z[k] for k in z.files}
            if natural and "weight" not in block:
                start=int(f.stem.split("-")[1])
                block["weight"]=replay_weights(games[int(f.parent.name)::shards][start:start+12],block["header"],codec)
            zs.append(block)
    return {k:pad_units([z[k] for z in zs]) if k=="units" else np.concatenate([z[k] for z in zs]) for k in zs[0]}


def soft_loss(model,ds,idx,device,natural=False):
    mask=np.unpackbits(ds["mask"][idx],axis=1,count=model.spec["actions"]).astype(bool)
    x=inputs(model,ds["header"][idx],ds["units"][idx],ds["memory"][idx],mask,device)
    with torch.autocast("cuda",dtype=torch.bfloat16,enabled=device=="cuda"):
        out=model(*x)
    p=torch.as_tensor(ds["types"][idx],device=device).float()
    p=p/p.sum(1,keepdim=True).clamp_min(1e-8)
    loc=torch.as_tensor(ds["tiles"][idx],device=device).float()
    loc=loc/loc.sum(2,keepdim=True).clamp_min(1e-8)
    t=out["types"].float()
    joint=out["logp"][:,1:model.spec["first_ability"]].float().reshape_as(loc)
    loclog=joint-t[:,1:1+model.slots,None]
    gate=(p*(p.clamp_min(1e-9).log()-t)).sum(1)
    tile=(loc*(loc.clamp_min(1e-9).log()-loclog)).sum(2)
    slot=p[:,1:1+model.slots]
    conditional=(slot*tile).sum(1)/slot.sum(1).clamp_min(.03)
    value=(out["value"]-torch.as_tensor(ds["teacher_value"][idx],device=device)).square()
    joint_kl=gate+(slot*tile).sum(1)
    if natural:
        w=torch.as_tensor(ds["weight"][idx],device=device)
        w=w/w.sum()
        return ((gate+.55*conditional+.20*value)*w).sum(),(joint_kl*w).sum()
    return gate.mean()+.55*conditional.mean()+.20*value.mean(),joint_kl.mean()


def fit_soft(variant="sampled"):
    if variant not in ("sampled","natural"):
        raise ValueError(variant)
    natural=variant=="natural"
    name="natural-student" if natural else "soft-student"
    device=os.environ.get("ROYALE_DEVICE","cuda")
    base=selected_bc()
    model=load_model(ROOT/"models"/(base+".pt"),device)
    model.calibration["value_gain"]=1.
    torch.manual_seed(17282)
    rng=np.random.default_rng(17282)
    train=soft_table(["train","extra"],natural)
    val=soft_table(["validation"],natural)
    demos=ReplayDataset(["train","extra"])
    valid=ReplayDataset(["validation"])
    opt=torch.optim.AdamW(model.parameters(),lr=.00045,weight_decay=.0003)
    path=ROOT/"models"/(name+".pt")
    best,stale,curve=float("inf"),0,[]
    for ep in range(14):
        model.train()
        tr=[]
        for i,idx in enumerate(np.array_split(rng.permutation(len(train["header"])),math.ceil(len(train["header"])/112))):
            loss,kl=soft_loss(model,train,idx,device,natural)
            if i%3==0:
                x,y=demos.batch(rng.integers(0,demos.size,96),model,device)
                demo,_=supervised(model(*x),y,.14)
                loss=loss+.24*demo
            opt.zero_grad(set_to_none=True)
            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(),2.5,error_if_nonfinite=True)
            opt.step()
            tr.append(kl.item())
        model.eval()
        with torch.no_grad():
            estimates=[(float(val["weight"][idx].sum()) if natural else len(idx),soft_loss(model,val,idx,device,natural)[1].item()) for idx in
                       np.array_split(np.arange(len(val["header"])),math.ceil(len(val["header"])/112))]
        held=sum(n*v for n,v in estimates)/sum(n for n,_ in estimates)
        m=pass_data(model,valid,None,None,device)
        criterion=held+.5*m["joint_nll"]
        row={"epoch":ep+1,"train_teacher_kl":float(np.mean(tr)),"heldout_teacher_kl":held,
             "validation":m,"criterion":criterion}
        curve.append(row)
        if criterion<best:
            best,stale=criterion,0
            save_model(path,model)
        else:
            stale+=1
        write(path.with_suffix(".curve.json"),curve)
        print("soft-fit",ep+1,held,m["joint_nll"],flush=True)
        if stale>=4:
            break
    model=load_model(path,device)
    metrics=calibrate(model,valid,device)
    save_model(path,model)
    write(path.with_suffix(".json"),{"name":name,"sampling":variant,"parent":base,"sha256":digest(path),
          "train_labels":len(train["header"]),"validation_labels":len(val["header"]),"epochs":len(curve),
          "selected":min(curve,key=lambda r:r["criterion"]),"calibrated_validation":metrics,
          "calibration":model.calibration})
