"""Strong-model proposals with a separately trained, public-state action re-ranker."""
import math
import os

import numpy as np
import torch
from torch import nn
from torch.nn import functional as F

from .v1_expert import Expert
from .v1_features import pad_units
from .v1_policy import RoyaleBot,inputs,load_model
from .v1_run import ROOT,WEIGHTS,digest,read,write
from .v1_soft import predictions


def advisor(expert,obs,mask,spec):
    p,loc,v=predictions(expert,obs,mask)
    p,loc=p.astype(np.float32),loc.astype(np.float32)
    slots=spec["slots"]
    probs=np.concatenate((p[:,:1],(p[:,1:1+slots,None]*loc).reshape(len(p),-1),p[:,1+slots:]),1)
    probs=probs/probs.sum(1,keepdims=True).clip(min=1e-15)
    return np.where(mask.astype(bool),np.log(probs.clip(min=1e-14)),-10000.).astype(np.float32),v


class ReRanker(nn.Module):
    def __init__(self):
        super().__init__()
        self.gates=nn.Sequential(nn.Linear(11,32),nn.Tanh(),nn.Linear(32,5))
        nn.init.zeros_(self.gates[-1].weight)
        with torch.no_grad():
            self.gates[-1].bias.copy_(torch.tensor([-2.,.1,0.,0.,0.]))

    def forward(self,student,prior,teacher_value,header,mask,model):
        prior=prior.float().masked_fill(~mask,-1e4).log_softmax(1)
        own=student["logp"].float()
        h=model.codec.h
        base=prior.exp()
        feats=torch.stack((student["value"].float(),teacher_value.float(),base[:,0],own[:,0].exp(),
                           -(base*prior).sum(1)/4,-(own.exp()*own).sum(1)/4,
                           student["hand"][:,1:].sigmoid().mean(1),
                           header[:,h["tick"][0]].float()/6000,header[:,h["elixir"][0]].float()/100000,
                           (header[:,h["crowns"][0]]-header[:,h["crowns_enemy"][0]]).float()/3,
                           header[:,h["pending_count"][0]].float()/4),1)
        control=self.gates(feats)
        mixture=.01+.28*control[:,0:1].sigmoid()
        fused=torch.logaddexp(prior+torch.log1p(-mixture),own+mixture.log())
        q=student["q"].float()
        fused=fused+1.9*control[:,1:2].tanh()*(q-(q*base).sum(1,keepdim=True))
        fused=fused+.23*control[:,2:3].tanh()*(own-prior).clamp(-3,3)
        bonus=torch.zeros_like(fused)
        bonus[:,:1]=.65*control[:,3:4].tanh()
        bonus[:,model.spec["first_ability"]:]=.50*control[:,4:5].tanh()
        return (fused+bonus).masked_fill(~mask,-1e4).log_softmax(1)


def save_guided(path,model,guide):
    tmp=path.with_suffix(".partial.pt")
    torch.save({"spec":model.spec,"mode":model.mode,"model":model.state_dict(),"calibration":model.calibration,
                "guide":guide.state_dict(),"kind":"guided","teacher_sha256":WEIGHTS["lily-ppo"][1]},tmp)
    tmp.replace(path)


def load_guide(path,device):
    ck=torch.load(path,map_location="cpu",weights_only=True)
    if ck["teacher_sha256"]!=WEIGHTS["lily-ppo"][1]:
        raise ValueError("Guided model expects another advisor")
    guide=ReRanker().to(device)
    guide.load_state_dict(ck["guide"])
    return guide.eval()


class GuidedBot(RoyaleBot):
    def __init__(self,checkpoint,sha256,device="cpu",belief=True,trace_dir=None):
        super().__init__(checkpoint,sha256,device,belief,trace_dir)
        self.guide=load_guide(checkpoint,self.device)
        self.expert=Expert("lily-ppo",self.device)
        self.max_batch=4 if self.device=="cpu" else 12

    def decision(self,envs,seats,h,u,m,mask):
        x=inputs(self.net,h,u,m,mask,self.device)
        out=self.net(*x,belief=self.belief)
        prior,val=advisor(self.expert,self.vec.observations[envs,seats],mask,self.net.spec)
        # Use the same stored precision in the behavior and learning passes.
        prior=prior.astype(np.float16)
        out["logp"]=self.guide(out,torch.as_tensor(prior,device=self.device),torch.as_tensor(val,device=self.device),
                               x[0],x[3],self.net)
        return out,{"teacher_log":prior,"teacher_value":val} if self.trace_dir else {}

    def describe(self):
        return dict(super().describe(),kind="Royale v1 with Lily PPO proposals",advisor_sha256=WEIGHTS["lily-ppo"][1])


def trainable(model,guide):
    for p in model.parameters():
        p.requires_grad_(False)
    modules=(model.q_query,model.q_tile,model.q_bias,model.q_other,model.value)
    for module in modules:
        for p in module.parameters():
            p.requires_grad_(True)
    return [{"params":list(guide.parameters()),"lr":.002},
            {"params":[p for p in model.parameters() if p.requires_grad],"lr":.00012}]


@torch.inference_mode()
def validation(path,device):
    from .v1_soft import soft_table
    d=soft_table(["guide-validation"])
    model=load_model(path,device)
    guide=load_guide(path,device)
    total=np.zeros(5)
    for idx in np.array_split(np.arange(len(d["act"])),math.ceil(len(d["act"])/112)):
        mask=np.unpackbits(d["mask"][idx],axis=1,count=model.spec["actions"]).astype(bool)
        x=inputs(model,d["header"][idx],d["units"][idx],d["memory"][idx],mask,device)
        p=d["types"][idx].astype(np.float32)
        slots=model.slots
        probs=np.concatenate((p[:,:1],(p[:,1:slots+1,None]*d["tiles"][idx]).reshape(len(idx),-1),p[:,slots+1:]),1)
        prior=torch.as_tensor(np.log(probs.clip(min=1e-14)),device=device)
        out=model(*x)
        logp=guide(out,prior,torch.as_tensor(d["teacher_value"][idx],device=device),x[0],x[3],model)
        a=torch.as_tensor(d["act"][idx],device=device).long()
        w=torch.as_tensor(d["weight"][idx],device=device)
        y=torch.as_tensor(d["outcome"][idx],device=device)
        total+=torch.stack((w.sum(),(-logp.gather(1,a[:,None]).flatten()*w).sum(),
                            ((1-logp[:,0].exp())*w).sum(),((a!=0)*w).sum(),
                            ((((out["value"]+1)/2-y)**2)*w).sum())).cpu().numpy()
    return dict(joint_nll=total[1]/total[0],predicted_play=total[2]/total[0],
                observed_play=total[3]/total[0],value_brier=total[4]/total[0])


def fit_guide():
    device=os.environ.get("ROYALE_DEVICE","cuda")
    seed=49107
    rng=np.random.default_rng(seed)
    torch.manual_seed(seed)
    raw={}
    for f in sorted((ROOT/"search").glob("guide-*/*/episode-*.npz")):
        if not (f.parent/"complete.json").exists():
            raise ValueError("Guided search incomplete")
        with np.load(f) as z:
            for k in ("header","units","memory","mask","teacher_log","teacher_value","alternatives","returns","world_weight","scenario"):
                raw.setdefault(k,[]).append(z[k])
    d={k:pad_units(v) if k=="units" else np.concatenate(v) for k,v in raw.items()}
    scenarios=rng.permutation(np.unique(d["scenario"]))
    val=np.isin(d["scenario"],scenarios[:max(1,len(scenarios)//5)])
    model=load_model(ROOT/"models"/"search-student.pt",device)
    guide=ReRanker().to(device)
    opt=torch.optim.AdamW(trainable(model,guide),weight_decay=.001)
    path=ROOT/"models"/"guided-search.pt"
    def loss(idx):
        mask=np.unpackbits(d["mask"][idx],axis=1,count=model.spec["actions"]).astype(bool)
        x=inputs(model,d["header"][idx],d["units"][idx],d["memory"][idx],mask,device)
        out=model(*x)
        tensor=lambda k:torch.as_tensor(d[k][idx],device=device)
        prior=tensor("teacher_log").float().masked_fill(~x[3],-1e4).log_softmax(1)
        lp=guide(out,prior,tensor("teacher_value"),x[0],x[3],model)
        a=tensor("alternatives").long()
        s=(tensor("returns")*tensor("world_weight")[:,:,None,None]).sum(1).mean(1)
        centered=lambda v:v-v.mean(1,keepdim=True)
        target=(centered(s)/.085).clamp(-1.8,1.8)
        shift=centered((lp-prior).gather(1,a))
        pref=F.smooth_l1_loss(shift,target)
        q=out["q"].gather(1,a)
        regret=(s.max(1).values-s.gather(1,q.argmax(1,keepdim=True)).flatten()).mean()
        kl=(lp.exp()*(lp-prior)).sum(1).mean()
        return pref+.65*F.smooth_l1_loss(q,s)+.6*kl,pref,kl,regret
    best,curve=float("inf"),[]
    for ep in range(18):
        train=[]
        for idx in np.array_split(rng.permutation(np.flatnonzero(~val)),math.ceil((~val).sum()/24)):
            objective,p,k,r=loss(idx)
            opt.zero_grad(set_to_none=True)
            objective.backward()
            torch.nn.utils.clip_grad_norm_([p for g in opt.param_groups for p in g["params"]],2)
            opt.step()
            train.append(objective.item())
        with torch.no_grad():
            stats=np.average([[m.item() for m in loss(idx)] for idx in np.array_split(np.flatnonzero(val),math.ceil(val.sum()/48))],
                             axis=0,weights=[len(idx) for idx in np.array_split(np.flatnonzero(val),math.ceil(val.sum()/48))])
        row={"epoch":ep+1,"train":np.mean(train),"heldout_objective":stats[0],"preference_error":stats[1],
             "teacher_kl":stats[2],"chosen_regret":stats[3]}
        curve.append(row)
        if stats[0]<best:
            best=stats[0]
            save_guided(path,model,guide)
        write(path.with_suffix(".curve.json"),curve)
    write(path.with_suffix(".json"),{"name":"guided-search","parent":"search-student","sha256":digest(path),
          "teacher_sha256":WEIGHTS["lily-ppo"][1],"train_roots":int((~val).sum()),"validation_roots":int(val.sum()),
          "epochs":len(curve),"selected":min(curve,key=lambda r:r["heldout_objective"]),
          "calibrated_validation":validation(path,device)})
