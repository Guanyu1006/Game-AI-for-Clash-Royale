"""Supervised, counterfactual and on-policy loss primitives for Royale v1."""
import copy
import json
import math
import os
import time

import numpy as np
import torch
from torch.nn import functional as F

from .v1_features import pad_units
from .v1_policy import RoyalePolicy, inputs, load_model
from .v1_run import ROOT, digest, read, write


def save_model(path, model):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".partial.pt")
    torch.save({"spec":model.spec,"mode":model.mode,"model":model.state_dict(),"calibration":model.calibration},tmp)
    tmp.replace(path)


class ReplayDataset:
    def __init__(self, parts):
        files = [p for part in parts for p in sorted((ROOT/"data"/part).glob("*/*.npz"))]
        if not files:
            raise ValueError(f"No data for {parts}")
        self.spec = read(files[0].parent/"spec.json")
        batches = []
        for path in files:
            if not path.parent.joinpath("complete.json").is_file():
                raise ValueError(f"Incomplete extraction: {path.parent}")
            with np.load(path) as z:
                batches.append({k:z[k] for k in ("header","units","memory","mask","act","hand","next","value")})
        self.d = {k:pad_units([b[k] for b in batches]) if k=="units" else np.concatenate([b[k] for b in batches])
                  for k in batches[0]}
        self.size = len(self.d["act"])
        self.games = sum(read(p.with_suffix(".json"))["verified"] for p in files)

    def batch(self, idx, model, device):
        d = self.d
        masks = np.unpackbits(d["mask"][idx],axis=1,count=self.spec["actions"]).astype(bool)
        features = inputs(model,d["header"][idx],d["units"][idx],d["memory"][idx],masks,device)
        labels = {k:torch.as_tensor(d[k][idx],device=device) for k in ("act","hand","next","value")}
        return features,labels


def weighted(v,w):
    return (v*w).sum()/w.sum().clamp_min(1)


def only(v,keep):
    return (v*keep).sum()/keep.sum().clamp_min(1)


def supervised(out, labels, keep):
    act = labels["act"].long()
    play = act!=0
    w = torch.where(play,1.,1/keep)
    lp = out["logp"].float()
    neg = -lp.gather(1,act[:,None]).flatten()
    event_log = lp[:,1:].logsumexp(1)
    gate = -torch.where(play,event_log,lp[:,0])
    conditional = neg+event_log
    value = (out["value"].float()-labels["value"]).square()
    q_factual = (out["q"].gather(1,act[:,None]).flatten().float()-labels["value"]).square()
    hand = F.one_hot(labels["hand"].long(),out["hand"].size(1)).amax(1).float()
    hand[:,0] = 0
    hand_error = F.binary_cross_entropy_with_logits(out["hand"][:,1:].float(),hand[:,1:],reduction="none").mean(1)
    targets = labels["next"].long()
    aux = []
    for j,key in enumerate(("when","next","region")):
        truth = targets[:,j]
        valid = truth>=0 if j!=1 else truth>0
        loss = F.cross_entropy(out[key].float(),truth.clamp_min(0),reduction="none")
        aux.append(weighted(loss,w*valid))
    loss = (weighted(gate,w)+0.82*only(conditional,play)+0.21*weighted(value,w)
            +0.055*weighted(q_factual,w)+1.0*weighted(hand_error,w)+.12*aux[0]+.15*aux[1]+.08*aux[2])
    with torch.no_grad():
        hand_hits = hand.gather(1,out["hand"][:,1:].topk(4,dim=1).indices+1).sum(1)
        prior_hits = hand.gather(1,out["prior"][:,1:].topk(4,dim=1).indices+1).sum(1)
        metrics = torch.stack((w.sum(),(w*neg).sum(),(w*gate).sum(),play.sum(),(conditional*play).sum(),
                               (w*value).sum(),(w*hand_hits).sum(),(w*hand.sum(1)).sum(),
                               (w*prior_hits).sum(),(w*event_log.exp()).sum(),(w*play).sum(),
                               (w*(out["next"].argmax(1)==targets[:,1])*(targets[:,1]>0)).sum(),
                               (w*(targets[:,1]>0)).sum(),(w*(out["when"].argmax(1)==targets[:,0])*(targets[:,0]>=0)).sum(),
                               (w*(targets[:,0]>=0)).sum(),(w*(out["region"].argmax(1)==targets[:,2])*(targets[:,2]>=0)).sum(),
                               (w*(targets[:,2]>=0)).sum(),(w*((event_log.exp()-play.float())**2)).sum()))
    return loss,metrics


def unpack(m):
    den = lambda i: max(1.0,float(m[i]))
    return dict(joint_nll=m[1]/den(0),gate_nll=m[2]/den(0),play_conditional_nll=m[4]/den(3),
                value_brier=m[5]/den(0)/4,hand_top4=m[6]/den(7),rule_hand_top4=m[8]/den(7),
                predicted_play=m[9]/den(0),observed_play=m[10]/den(0),next_card_acc=m[11]/den(12),
                next_time_acc=m[13]/den(14),next_region_acc=m[15]/den(16),gate_brier=m[17]/den(0))


def pass_data(model, ds, rng, optimizer, device, batch_size=112):
    train = optimizer is not None
    model.train(train)
    idx = rng.permutation(ds.size) if train else np.arange(ds.size)
    metrics = torch.zeros(18,device=device,dtype=torch.float64)
    keep = read(ROOT/"protocol.json")["wait_keep"]
    with torch.set_grad_enabled(train):
        for start in range(0,len(idx),batch_size):
            x,y = ds.batch(idx[start:start+batch_size],model,device)
            with torch.autocast("cuda",dtype=torch.bfloat16,enabled=device=="cuda"):
                out = model(*x)
            loss,m = supervised(out,y,keep)
            if train:
                optimizer.zero_grad(set_to_none=True)
                loss.backward()
                torch.nn.utils.clip_grad_norm_(model.parameters(),3,error_if_nonfinite=True)
                optimizer.step()
            metrics += m.double()
    result = unpack(metrics.cpu().numpy())
    if not all(math.isfinite(v) for v in result.values()):
        raise FloatingPointError(result)
    return result


@torch.inference_mode()
def calibrate(model, ds, device):
    """Shrink noisy learned residuals on whole, disjoint validation games before match selection."""
    model.eval()
    model.calibration = {"hand_gain":1.0,"value_gain":1.0}
    keep = read(ROOT/"protocol.json")["wait_keep"]
    gains = [0.,.125,.25,.5,.75,1.]
    errors = np.zeros(len(gains))
    for idx in np.array_split(np.arange(ds.size),math.ceil(ds.size/128)):
        x,labels = ds.batch(idx,model,device)
        out = model(*x)
        prior,delta = out["prior"][:,1:],(out["hand"]-out["prior"])[:,1:]
        truth = F.one_hot(labels["hand"].long(),model.num_cards).amax(1)[:,1:].float()
        w = torch.where(labels["act"]!=0,1.,1/keep)
        for j,gain in enumerate(gains):
            errors[j] += (F.binary_cross_entropy_with_logits(prior+gain*delta,truth,reduction="none").mean(1)*w).sum().item()
    model.calibration["hand_gain"] = gains[int(np.argmin(errors))]
    xy,xx = 0.,0.
    for idx in np.array_split(np.arange(ds.size),math.ceil(ds.size/128)):
        x,labels = ds.batch(idx,model,device)
        val = model(*x)["value"].float()
        w = torch.where(labels["act"]!=0,1.,1/keep)
        xy += (val*labels["value"]*w).sum().item()
        xx += (val.square()*w).sum().item()
    model.calibration["value_gain"] = float(np.clip(xy/max(xx,1e-8),.0,1.))
    return pass_data(model,ds,None,None,device)


def fit(stage, mode, seed, *, make_model=RoyalePolicy, read_model=load_model):
    seed = int(seed)
    if stage not in ("warm","bc"):
        raise ValueError(stage)
    device = os.environ.get("ROYALE_DEVICE","cuda")
    torch.manual_seed(seed)
    torch.set_float32_matmul_precision("high")
    protocol = read(ROOT/"protocol.json")
    train = ReplayDataset(["train"] if stage=="warm" else ["train","extra"])
    validation = ReplayDataset(["validation"])
    model = make_model(train.spec,mode).to(device)
    root = ROOT/"models"
    root.mkdir(parents=True,exist_ok=True)
    name = f"{stage}-{mode}-{seed}"
    if stage=="bc":
        model = read_model(root/f"warm-{mode}-{seed}.pt",device)
    path = root/(name+".pt")
    progress = root/(name+".resume.pt")
    lr = .001 if stage=="warm" else .00055
    opt = torch.optim.AdamW(model.parameters(),lr=lr,weight_decay=0.00015)
    limit = 5 if stage=="warm" else protocol["max_epochs"]-5
    curve, best, stale, start = [], 1e6, 0, 0
    if progress.exists():
        ck = torch.load(progress,map_location=device,weights_only=True)
        model.load_state_dict(ck["model"]); opt.load_state_dict(ck["optimizer"])
        start, best, stale, curve = ck["epoch"],ck["best"],ck["stale"],ck["curve"]
    for ep in range(start,limit):
        if stale>=protocol["patience"] and stage=="bc":
            break
        t = time.time()
        for pg in opt.param_groups:
            pg["lr"] = lr*(.28+.72*(1+math.cos(math.pi*ep/limit))/2)
        tr = pass_data(model,train,np.random.default_rng(seed+ep+100*(stage=="bc")),opt,device)
        val = pass_data(model,validation,None,None,device)
        if val["joint_nll"] < best:
            best,stale = val["joint_nll"],0
            save_model(path,model)
        else:
            stale += 1
        row = {"epoch":ep+1,"train":tr,"validation":val,"elapsed_s":time.time()-t,
               "lr":opt.param_groups[0]["lr"]}
        curve.append(row)
        write(root/(name+".curve.json"),curve)
        temp = progress.with_suffix(".partial")
        torch.save({"model":model.state_dict(),"optimizer":opt.state_dict(),"epoch":ep+1,"best":float(best),
                    "stale":stale,"curve":json.loads(json.dumps(curve))},temp)
        temp.replace(progress)
        print(name,ep+1,round(tr["joint_nll"],4),round(val["joint_nll"],4),
              round(val["predicted_play"],4),round(val["hand_top4"],3),round(row["elapsed_s"],1),flush=True)
    calibration = None
    if stage=="bc":
        model = read_model(path,device)
        calibration = calibrate(model,validation,device)
        save_model(path,model)
    write(root/(name+".json"),{"name":name,"sha256":digest(path),"train_games":train.games,
                              "train_rows":train.size,"validation_games":validation.games,
                              "validation_rows":validation.size,"parameters":sum(p.numel() for p in model.parameters()),
                              "calibrated_validation":calibration,"calibration":model.calibration,
                              "selected":min(curve,key=lambda r:r["validation"]["joint_nll"]),"epochs":len(curve)})


def selected_bc():
    from .v1_run import TRAIN_SEEDS,freeze
    frozen = ROOT/"models"/"bc-selection.json"
    if frozen.exists():
        return read(frozen)["name"]
    rows = [read(ROOT/"models"/f"bc-joint-{s}.json") for s in TRAIN_SEEDS]
    best = min(rows,key=lambda r:r["calibrated_validation"]["joint_nll"])
    freeze(frozen,{"name":best["name"],"sha256":best["sha256"],
                   "dev_nll":{r["name"]:r["calibrated_validation"]["joint_nll"] for r in rows}})
    return best["name"]


def search_dataset():
    paths = sorted(p for p in (ROOT/"search").glob("*/*/episode-*.npz") if not p.parents[1].name.startswith("guide-"))
    if not paths:
        raise ValueError("No search supervision")
    if any(not p.parent.joinpath("complete.json").exists() for p in paths):
        raise ValueError("Search shards still running")
    stacked = {}
    for path in paths:
        with np.load(path) as data:
            for k in ("header","units","memory","mask","alternatives","returns","world_weight","scenario"):
                stacked.setdefault(k,[]).append(data[k])
    d = {k:pad_units(v) if k=="units" else np.concatenate(v) for k,v in stacked.items()}
    scenarios = np.unique(d["scenario"])
    rng = np.random.default_rng(77139)
    valid = np.isin(d["scenario"],rng.permutation(scenarios)[:max(1,len(scenarios)//5)])
    return d,np.flatnonzero(~valid),np.flatnonzero(valid)


def ranked_loss(model, reference, data, idx, device):
    d = data
    mask = np.unpackbits(d["mask"][idx],axis=1,count=model.spec["actions"]).astype(bool)
    x = inputs(model,d["header"][idx],d["units"][idx],d["memory"][idx],mask,device)
    actions = torch.as_tensor(d["alternatives"][idx],device=device).long()
    samples = torch.as_tensor(d["returns"][idx],device=device)
    weights = torch.as_tensor(d["world_weight"][idx],device=device)[:,:,None,None]
    scores = (samples*weights).sum(1).mean(1)
    relative = samples-samples[:,:,:,:1]
    mean = (relative*weights).sum(1).mean(1)
    spread = (((relative-mean[:,None,None,:]).square()*weights).sum(1).mean(1).mean(1)+1e-8).sqrt()
    gap = scores.amax(1)-scores.amin(1)
    confidence = (gap/(.025+spread)).clamp(.05,1)
    with torch.no_grad():
        ref = reference(*x)["logp"].gather(1,actions)
    out = model(*x)
    q = out["q"].gather(1,actions)
    shift = out["logp"].gather(1,actions)-ref
    centered = lambda v:v-v.mean(1,keepdim=True)
    target = (centered(scores)/.075).clamp(-2.,2.)
    pref = F.smooth_l1_loss(centered(shift),target,reduction="none").mean(1)
    reg = F.smooth_l1_loss(q,scores,reduction="none").mean(1)
    rank = -(torch.log_softmax(q/.09,1)*torch.softmax(scores/.09,1)).sum(1)
    loss = weighted(pref+.65*reg+.20*rank,confidence)
    metrics = {"preference_error":weighted(pref,confidence).item(),"q_mae":(q-scores).abs().mean().item(),
               "chosen_regret":(scores.max(1).values-scores.gather(1,q.argmax(1,keepdim=True)).flatten()).mean().item(),
               "teacher_spread":gap.mean().item(),"top_agreement":(q.argmax(1)==scores.argmax(1)).float().mean().item()}
    return loss,metrics


def distill(*_):
    device = os.environ.get("ROYALE_DEVICE","cuda")
    seed = 17729
    torch.manual_seed(seed)
    rng = np.random.default_rng(seed)
    base = "soft-student"
    model = load_model(ROOT/"models"/(base+".pt"),device)
    anchor = copy.deepcopy(model).eval()
    model.calibration["value_gain"]=1.
    data,train,held = search_dataset()
    demos = ReplayDataset(["train","extra"])
    valid = ReplayDataset(["validation"])
    path = ROOT/"models"/"search-student.pt"
    opt = torch.optim.AdamW(model.parameters(),lr=.00018,weight_decay=.0002)
    curve,best = [],float("inf")
    for epoch in range(12):
        ep_train = []
        model.train()
        for subset in np.array_split(rng.permutation(train),math.ceil(len(train)/32)):
            risk,m = ranked_loss(model,anchor,data,subset,device)
            x,y = demos.batch(rng.integers(0,demos.size,96),model,device)
            anchor_loss,_ = supervised(model(*x),y,.14)
            loss = risk+.12*anchor_loss
            opt.zero_grad(set_to_none=True)
            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(),2,error_if_nonfinite=True)
            opt.step()
            ep_train.append(m["preference_error"])
        model.eval()
        with torch.no_grad():
            rows = [(len(s),ranked_loss(model,anchor,data,s,device)[1])
                    for s in np.array_split(held,math.ceil(len(held)/48))]
        stats = {k:sum(n*m[k] for n,m in rows)/len(held) for k in rows[0][1]}
        dev = pass_data(model,valid,None,None,device)
        criterion = stats["preference_error"]+stats["chosen_regret"]+2*dev["joint_nll"]
        row = {"epoch":epoch+1,"train_preference_error":float(np.mean(ep_train)),"heldout":stats,
               "validation":dev,"criterion":criterion}
        curve.append(row)
        if criterion<best:
            best=criterion
            save_model(path,model)
        write(path.with_suffix(".curve.json"),curve)
        print("distill",epoch+1,round(criterion,5),stats,flush=True)
    model=load_model(path,device)
    calibrated=calibrate(model,valid,device)
    save_model(path,model)
    write(path.with_suffix(".json"),{"name":"search-student","parent":base,"sha256":digest(path),
          "train_roots":len(train),"heldout_roots":len(held),"train_scenarios":len(np.unique(data["scenario"][train])),
          "heldout_scenarios":len(np.unique(data["scenario"][held])),"calibrated_validation":calibrated,
          "selected":min(curve,key=lambda r:r["criterion"]),"epochs":len(curve)})
