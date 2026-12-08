"""Counterfactual supervision on information-equivalent, independently generated worlds."""
import hashlib
import os
from pathlib import Path

import numpy as np
import torch
from towerbench import runner, schedule

from .v1_data import reset_batch
from .v1_expert import Expert
from .v1_features import HISTORY, pad_units
from .v1_policy import draw, inputs, load_model
from .v1_run import INSTALL, JVM, POOL, ROOT, TABLES, digest, freeze, read, write

WORLDS, RESPONSES, CANDIDATES, HORIZON = 3,2,6,24


@torch.inference_mode()
def predict(model, obs, mask, memory, device):
    h,u = model.codec.compact(obs)
    memory = model.codec.memory(h,memory)
    out = model(*inputs(model,h,u,memory,mask.astype(bool),device))
    return out,memory


def choose_actions(logp, mask, spec, rng):
    legal = np.flatnonzero(mask)
    if len(legal)<CANDIDATES:
        return None
    rows,cols = spec["rows"],spec["cols"]
    cells = rows*cols
    chosen = [0]
    if mask[spec["first_ability"]:].any():
        chosen.append(spec["first_ability"]+int(np.argmax(np.where(mask[spec["first_ability"]:],
                                                                   logp[spec["first_ability"]:],-np.inf))))
    plays = logp[1:spec["first_ability"]].reshape(spec["slots"],cells)
    ok = mask[1:spec["first_ability"]].reshape(spec["slots"],cells)
    # Give distinct cards a place before assigning a second tile to the highest-scoring card.
    order = np.argsort(-np.where(ok,plays,-np.inf).max(1),kind="stable")
    for slot in order[:3]:
        if ok[slot].any():
            chosen.append(1+slot*cells+int(np.argmax(np.where(ok[slot],plays[slot],-np.inf))))
    for slot in order:
        if len(chosen)>=CANDIDATES-1:
            break
        if not ok[slot].any():
            continue
        best = int(np.argmax(np.where(ok[slot],plays[slot],-np.inf)))
        across = (np.arange(cells)%cols<cols//2) != (best%cols<cols//2)
        valid = ok[slot]&across
        if valid.any():
            chosen.append(1+slot*cells+int(np.argmax(np.where(valid,plays[slot],-np.inf))))
    chosen = list(dict.fromkeys(chosen))
    while len(chosen)<CANDIDATES:
        remaining = np.setdiff1d(legal,chosen)
        if rng.random()<.25:
            action = rng.choice(remaining)
        else:
            l = logp[remaining]
            p = np.exp((l-l.max())*.65)
            action = rng.choice(remaining,p=p/p.sum())
        chosen.append(int(action))
    return np.array(chosen[:CANDIDATES],np.int32)


def world_decks(pool, train, rng):
    own, first = map(int,rng.choice(train,2))
    d = pool[first-1]["crforge"]
    hand = set(d["cards"])
    allowed = [i for i in train if i!=first and pool[i-1]["crforge"]["tower"]==d["tower"]
               and set(pool[i-1]["crforge"]["cards"])!=hand]
    if len(allowed)<WORLDS-1:
        return None
    overlap = np.array([len(hand&set(pool[i-1]["crforge"]["cards"])) for i in allowed])
    p = np.exp((overlap-overlap.max())*.85)
    others = rng.choice(allowed,WORLDS-1,replace=False,p=p/p.sum())
    return own,[first,*map(int,others)]


def shared_reply(v, seat, original):
    """Condition a synthetic roll-in on an opponent play possible in all sampled worlds."""
    if original==0:
        return np.zeros(v.count,np.int32)
    s = v.schema
    if original >= s.first_ability:
        # Ability ownership can differ across worlds. Only publicly equal histories are admitted downstream.
        return np.full(v.count,original if v.masks[:,seat,original].all() else 0,np.int32)
    cells = s.rows*s.cols
    slot,tile = divmod(int(original)-1,cells)
    card = v.observations[:,seat,:][:,list(s.header["hand_card"])]
    form = v.observations[:,seat,:][:,list(s.header["hand_form"])]
    same = (card==card[0,slot])&(form==form[0,slot])
    actions = 1+cells*np.arange(s.hand_slots)+tile
    same &= v.masks[:,seat,:][:,actions].astype(bool)
    if not same.any(1).all():
        return np.zeros(v.count,np.int32)
    return (1+cells*same.argmax(1)+tile).astype(np.int32)


def public_equal(v, seat):
    obs = v.observations[:,seat]
    mask = v.masks[:,seat]
    return np.all(obs==obs[:1]) and np.all(mask==mask[:1])


def branch_values(source, target, root_seat, model, experts, memory, candidates, rng, device,guided=False):
    w,r,c = WORLDS,RESPONSES,len(candidates)
    grid = np.arange(w*r*c).reshape(w,r,c)
    fresh = rng.integers(1,2**31,size=(w,r))
    for world in range(w):
        target.fork_from(source,world,-1,grid[world].ravel(),seeds=np.repeat(fresh[world],c))
    if not public_equal(target,root_seat):
        raise RuntimeError("Counterfactual fork changed the player's observable root")
    mem = np.repeat(memory[:1],target.count,0)
    returns = np.zeros(target.count,np.float32)
    live = np.ones(target.count,bool)
    time_steps = 0
    for step in range(HORIZON):
        ids = np.flatnonzero(live)
        if not len(ids):
            break
        time_steps += len(ids)
        actions = np.zeros((target.count,2),np.int32)
        # Each time and world/response pair gets fresh uniforms shared by every alternative action.
        noise = np.repeat(rng.random((w,r,1,3)),c,axis=2).reshape(-1,3)
        if step==0:
            actions[:,root_seat] = np.tile(candidates,w*r)
        else:
            out,mem[ids] = predict(model,target.observations[ids,root_seat],target.masks[ids,root_seat],
                                   mem[ids],device)
            actions[ids,root_seat] = draw(out["logp"],noise[ids,0])
            if guided:
                # One shared draw per world/response decides the continuation policy for all its candidates.
                choose=np.repeat(rng.random((w,r,1)),c,axis=2).ravel()[ids]<.82
                rows=ids[choose]
                if len(rows):
                    ru=np.repeat(rng.random((w,r,1,2)),c,axis=2).reshape(-1,2)
                    actions[rows,root_seat],_=experts[1].act(target.observations[rows,root_seat],
                                                             target.masks[rows,root_seat],ru[rows])
        for j, expert in enumerate(experts):
            es = grid[:,j].ravel()
            es = es[live[es]]
            if len(es):
                actions[es,1-root_seat],_ = expert.act(target.observations[es,1-root_seat],
                                                       target.masks[es,1-root_seat],noise[es,1:])
        if not target.masks[ids,root_seat,actions[ids,root_seat]].all():
            raise ValueError("Invalid counterfactual action")
        target.step(actions)
        done = live & target.dones.astype(bool)
        if done.any():
            end = target.infos[done]
            if end[:,target.schema.info["fault"]].any():
                raise ValueError("A simulated branch faulted")
            winner = end[:,target.schema.info["winner"]]
            returns[done] = np.where(winner==root_seat,1,np.where(winner==1-root_seat,-1,0))
            live[done] = False
    ids = np.flatnonzero(live)
    if len(ids):
        obs,mask = target.observations[ids,root_seat],target.masks[ids,root_seat]
        out,_ = predict(model,obs,mask,mem[ids],device)
        _,teacher_value = experts[1].act(obs,mask,np.full((len(ids),2),.5))
        h = model.codec.h
        fractions = []
        for side in ("own","enemy"):
            points = sum(obs[:,h[f"{side}_{p}_hp"][0]].clip(min=0) for p in ("king","left","right"))
            maximum = sum(obs[:,h[f"{side}_{p}_max_hp"][0]].clip(min=0) for p in ("king","left","right"))
            fractions.append(points/np.maximum(1,maximum))
        returns[ids] = np.clip(.55*teacher_value+.30*out["value"].cpu().numpy()+.15*(fractions[0]-fractions[1]),-1,1)
    return returns.reshape(w,r,c),time_steps


def scenario(source,target,model,experts,pool,train,seed,device,late=False,guided=False):
    rng = np.random.default_rng(seed)
    result = world_decks(pool,train,rng)
    if result is None:
        return [],"tower-pool"
    own,hidden = result
    seat = int(rng.integers(2))
    engine_seed = int(rng.integers(1,2**31))
    fake = [{"seed":engine_seed,"decks":([own,d] if seat==0 else [d,own])} for d in hidden]
    reset_batch(source,fake,pool)
    mem = np.zeros((1,HISTORY,4),np.int16)
    if late:
        checkpoints = np.cumsum(rng.integers(24,70,size=8)) + int(rng.choice([120,260,420]))
    else:
        checkpoints = np.cumsum(rng.integers(12,32,size=8))+20
    public_history = hashlib.sha256()
    samples = []
    actors = [experts[int(rng.integers(2))],experts[int(rng.integers(2))]]
    for step in range(int(checkpoints[-1])+1):
        if not public_equal(source,seat):
            return samples,"visible-histories-diverged"
        obs,mask = source.observations[0:1,seat],source.masks[0:1,seat]
        public_history.update(obs.tobytes())
        public_history.update(mask.tobytes())
        out,mem = predict(model,obs,mask,mem,device)
        if step in checkpoints:
            proposal=out["logp"][0].detach().float().cpu().numpy()
            teacher_data={}
            if guided:
                from .v1_guided import advisor
                full,leaf=advisor(experts[1],obs,mask,model.spec)
                teacher_data={"teacher_log":full.astype(np.float16),"teacher_value":leaf.astype(np.float32)}
                proposal=np.logaddexp(full[0]+np.log(.75),proposal+np.log(.25))
            options = choose_actions(proposal,mask[0].astype(bool),model.spec,rng)
            if options is not None:
                h,u = model.codec.compact(obs)
                belief = out["hand"][0].sigmoid().cpu().numpy()
                hands = source.observations[:,1-seat,:][:,model.codec.h["hand_card"]]+1
                labels = model.codec.to_card[hands.clip(min=0)]
                # Each column here describes a synthetic hypothesis drawn before the episode started.
                likelihood = np.array([np.mean(np.log(belief[cards[cards>0]].clip(.015,.99)))
                                       if np.any(cards>0) else -2. for cards in labels])
                weight = np.exp(.5*(likelihood-likelihood.max()))
                weight /= weight.sum()
                value,branches = branch_values(source,target,seat,model,experts,mem,options,rng,device,guided)
                samples.append({"header":h,"units":u,"memory":mem.copy(),"mask":np.packbits(mask,axis=1),
                                "alternatives":options[None],"returns":value[None],"world_weight":weight[None].astype(np.float32),
                                "branches":np.array([branches]),"scenario":np.array([seed]),"seat":np.array([seat]),
                                "hidden_decks":np.array([hidden]),"seen":np.array([(h[0,model.codec.h["enemy_seen"]]>=0).sum()]),
                                "history_digest":np.array([public_history.hexdigest()]),"time":np.array([step*5]),**teacher_data})
        own_action = int(draw(out["logp"],rng.random(1))[0])
        # Let the student reach its own states; occasional expert roll-ins widen the visited support.
        if (guided and rng.random()<.82) or (not guided and step%4==0 and rng.random()<.35):
            own_action = int(actors[0].act(obs,mask,rng.random((1,2)))[0][0])
        other = int(actors[1].act(source.observations[0:1,1-seat],source.masks[0:1,1-seat],rng.random((1,2)))[0][0])
        act = np.zeros((WORLDS,2),np.int32)
        act[:,seat] = own_action
        act[:,1-seat] = shared_reply(source,1-seat,other)
        source.step(act)
        if source.dones.any():
            break
    return samples,"complete"


@torch.inference_mode()
def collect(base,shard="0",parts="1",quota="32"):
    device = os.environ.get("ROYALE_DEVICE","cpu")
    guided=base.startswith("guide-")
    model_path = ROOT/"models"/(base.removeprefix("guide-")+".pt")
    model = load_model(model_path,device)
    experts = [Expert(n,device) for n in ("lily-il","lily-ppo")]
    plan = read(ROOT/"protocol.json")
    pool = schedule.load_pool(POOL)
    folder = ROOT/"search"/base/str(shard)
    freeze(folder/"config.json",{"base_sha":digest(model_path),"shard":int(shard),"parts":int(parts),
           "quota":int(quota),"worlds":WORLDS,"responders":RESPONSES,"candidates":CANDIDATES,
           "horizon":HORIZON,"conditioning":"equal full single-seat observations and masks at every roll-in step"})
    roots,steps = 0,0
    prefix = int.from_bytes(hashlib.sha256(base.encode()).digest()[:3],"big")
    with runner.make_vector(WORLDS,INSTALL,TABLES,False,JVM) as source, \
         runner.make_vector(WORLDS*RESPONSES*CANDIDATES,INSTALL,TABLES,False,JVM) as target:
        for ep in range(int(quota)*8):
            report = folder/f"episode-{ep:04d}.json"
            if report.exists():
                stats = read(report)
            else:
                seed = 8801+(prefix*1000+ep)*int(parts)+int(shard)
                samples,reason = scenario(source,target,model,experts,pool,plan["splits"]["train"],seed,device,
                                          late=base.startswith("bc-") or (guided and ep%2==1),guided=guided)
                if samples:
                    combined = {k:pad_units([s[k] for s in samples]) if k=="units"
                                else np.concatenate([s[k] for s in samples]) for k in samples[0]}
                    tmp = report.with_suffix(".partial.npz")
                    np.savez_compressed(tmp,**combined)
                    tmp.replace(report.with_suffix(".npz"))
                stats = {"scenario":seed,"roots":len(samples),"stop":reason,
                         "branch_steps":int(sum(s["branches"][0] for s in samples))}
                write(report,stats)
            roots += stats["roots"]
            steps += stats["branch_steps"]
            if ep%4==0 or stats["roots"]:
                print(base,shard,ep,roots,steps,stats["stop"],flush=True)
            if roots>=int(quota):
                break
    if roots<int(quota):
        raise RuntimeError(f"Only {roots} compatible roots")
    write(folder/"complete.json",{"roots":roots,"branch_steps":steps,"episodes":ep+1})
