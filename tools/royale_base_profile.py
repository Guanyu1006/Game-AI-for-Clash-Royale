"""Time an optimizer step, BPTT, DDP and single-seat inference on recorded public inputs."""
import argparse
from datetime import datetime,timezone,timedelta
import json
import os
from pathlib import Path
import socket
import subprocess
import time

import numpy as np
import torch
import torch.distributed as dist
from torch.nn import functional as F
from arena_lab.base_v2_profile_model import BasePolicy,Packer,SIZES


def inventory():
    fields="index,memory.total,memory.free,utilization.gpu,power.draw"
    rows=subprocess.check_output(["nvidia-smi","--query-gpu="+fields,"--format=csv,noheader,nounits"],text=True)
    return [dict(zip(fields.split(","),map(float,s.split(",")))) for s in rows.strip().splitlines()]


def quant(values):
    return dict(zip(("min","p50","p95","p99","max"),map(float,np.quantile(values,[0,.5,.95,.99,1]))))


class Windows:
    def __init__(self,folder,bucket):
        start=time.perf_counter()
        meta=json.loads((folder/"capture.json").read_text())
        self.spec=meta["spec"]; self.pack=Packer(self.spec)
        with np.load(folder/"windows.npz") as source:
            h=source["header"]; u=source["entity"]; a=source["action"]
            masks=np.unpackbits(source["mask"],axis=-1,count=self.spec["actions"]).astype(bool)
            hand=source["opp_hand"]; outcome=source["outcome"]
            self.mech=source["mechanics"]
        lookup=np.full(self.spec["vocab"]+1,-1,np.int32)
        for j,v in enumerate(self.spec["card_ids"]):
            lookup[v+1]=j
        card=lookup[(hand+1).clip(min=0)]
        hh=self.pack.h
        hp=np.sum(np.maximum(h[:,:,[hh[f"{s}_{k}_hp"][0] for s in ("own","enemy") for k in ("king","left","right")]],0
                             ).reshape(len(h),h.shape[1],2,3),axis=3)/24000.
        damage=np.zeros((*h.shape[:2],6),np.float32); damage_ok=np.zeros_like(damage)
        for j,n in enumerate((4,12,24)):
            damage[:,:-n,2*j:2*j+2]=hp[:,n:]-hp[:,:-n]
            damage_ok[:,:-n,2*j:2*j+2]=1
        joined={(r["game"],r["seat"],r["first_tick"]):i for i,r in enumerate(meta["windows"])}
        opp=np.full(a.shape,-1,np.int64); wait=np.full(a.shape,-1,np.int64)
        for i,r in enumerate(meta["windows"]):
            k=joined[r["game"],1-r["seat"],r["first_tick"]]
            other=np.flatnonzero((a[k]>0)&(a[k]<self.spec["first_ability"]))
            own=np.flatnonzero(a[i])
            for t in range(a.shape[1]):
                future=other[other>=t]
                if len(future):
                    f=future[0]; slot=(a[k,f]-1)//(self.spec["rows"]*self.spec["cols"])
                    opp[i,t]=lookup[1+h[k,f,hh["hand_card"][slot]]]
                plays=own[own>=t]
                if len(plays):
                    wait[i,t]=np.searchsorted([0,1,3,7],plays[0]-t)
                elif t+8<a.shape[1]:
                    wait[i,t]=4
        valid=(h[:,:,hh["entity_count"][0]].max(1)<=bucket)
        self.total=len(valid); self.available=int(valid.sum())
        if not self.available:
            raise ValueError("No complete windows fit this unit bucket")
        h=h[valid]; u=u[valid,:,:bucket]; masks=masks[valid]
        if u.shape[2]<bucket:
            u=np.pad(u,((0,0),(0,0),(0,bucket-u.shape[2]),(0,0)))
        self.raw=(h,u,masks)
        self.x={k:torch.from_numpy(v) for k,v in self.pack.pack(h,u,masks).items()}
        self.y={k:torch.from_numpy(np.ascontiguousarray(v)) for k,v in
             {"action":a[valid],"value":np.broadcast_to(outcome[:,None],a.shape)[valid],"hand":card[valid],
              "response":opp[valid],"time":wait[valid],"damage":damage[valid],"damage_ok":damage_ok[valid]}.items()}
        self.length=h.shape[1]; self.load_s=time.perf_counter()-start

    def batch(self,indices,device):
        ids=torch.from_numpy(indices)
        def get(columns):
            return {k:v.index_select(0,ids).to(device) for k,v in columns.items()}
        return get(self.x),get(self.y)


def objective(out,labels):
    y={k:v.flatten(0,1) for k,v in labels.items()}
    a=y["action"].long(); play=a!=0
    nll=-out["logp"].gather(1,a[:,None]).flatten()
    event=out["logp"][:,1:].logsumexp(1)
    conditional=((nll+event)*play).sum()/play.sum().clamp_min(1)
    loss=nll.mean()+.5*conditional+.25*F.cross_entropy(out["value"].float(),y["value"].long())
    target=y["hand"].long()
    hand=F.one_hot(target.clamp_min(0),out["hand"].size(1))*((target>=0)[:,:,None])
    loss=loss+.12*F.binary_cross_entropy_with_logits(out["hand"].float(),hand.amax(1).float())
    for k in ("response","time"):
        truth=y[k].long()
        raw=F.cross_entropy(out[k].float(),truth.clamp_min(0),reduction="none")
        loss=loss+.08*(raw*(truth>=0)).sum()/(truth>=0).sum().clamp_min(1)
    dmg=(out["damage"].float()-y["damage"]).square()
    loss=loss+.1*(dmg*y["damage_ok"]).sum()/y["damage_ok"].sum().clamp_min(1)
    q=out["q"].gather(1,a[:,None]).flatten().float()
    return loss+.05*F.smooth_l1_loss(q,y["value"].float()-1.)


@torch.inference_mode()
def one_seat(model,data,device,steps):
    model.eval()
    times=[]
    rng=np.random.default_rng(3104)
    h,u,masks=data.raw
    state=None
    begun=time.perf_counter()
    for j in range(steps+8):
        if j%data.length==0:
            i=int(rng.integers(len(h))); state=None
        t=j%data.length
        begin=time.perf_counter()
        p=data.pack.pack(h[i:i+1,t:t+1],u[i:i+1,t:t+1],masks[i:i+1,t:t+1])
        x={k:torch.from_numpy(v).to(device) for k,v in p.items()}
        with torch.autocast("cuda",dtype=torch.bfloat16,enabled=device.type=="cuda"):
            out,state=model(x,state)
        prob=out["logp"].float().exp().cpu().numpy()[0]
        act=int(np.searchsorted(np.cumsum(prob,dtype=np.float64),rng.random()*prob.sum(dtype=np.float64)))
        if not np.isclose(prob.sum(),1,atol=2e-5) or not masks[i,t,act] or prob[~masks[i,t]].any():
            raise ValueError("Inconsistent probability or illegal choice")
        if j>=8:
            times.append((time.perf_counter()-begin)*1000)
    return {"timed_decisions":steps,"latency_ms":quant(times),"over_250ms":sum(t>250 for t in times),
            "elapsed_s":time.perf_counter()-begun}


def run(args):
    rank=int(os.getenv("RANK","0")); local=int(os.getenv("LOCAL_RANK","0")); world=int(os.getenv("WORLD_SIZE","1"))
    before=inventory() if rank==0 else []
    torch.manual_seed(19113); torch.set_num_threads(args.cpu_threads)
    torch.set_float32_matmul_precision("high")
    device=torch.device("cpu") if args.cpu else torch.device("cuda",local)
    if device.type=="cuda":
        torch.cuda.set_device(device)
        free,total=torch.cuda.mem_get_info(device)
        if free < (args.cap_mib+600)*2**20:
            raise RuntimeError(f"Insufficient free memory for this bounded profile: {free//2**20} MiB")
        torch.cuda.set_per_process_memory_fraction(args.cap_mib*2**20/total,device)
    if world>1:
        dist.init_process_group("nccl",timeout=timedelta(seconds=100),device_id=device)
    data=Windows(args.out,args.bucket)
    model=BasePolicy(data.spec,data.mech,SIZES[args.size]).to(device)
    model.train()
    result={"tag":args.tag,"size":args.size,"parameters":sum(p.numel() for p in model.parameters()),"world_size":world,
            "batch_per_rank":args.batch,"window":data.length,"burn":args.burn,"entity_bucket":args.bucket,
            "available_windows":data.available,"total_windows":data.total,"cpu_threads":args.cpu_threads,
            "device":str(device),"torch":str(torch.__version__),"gpu_ids":os.getenv("CUDA_VISIBLE_DEVICES"),
            "load_and_pack_s_per_process":data.load_s,"time":datetime.now(timezone.utc).isoformat(),"inventory_before":before}
    if args.inference:
        result["inference"]=one_seat(model,data,device,args.inference)
    if args.steps:
        model.train()
        net=torch.nn.parallel.DistributedDataParallel(model,device_ids=[local],broadcast_buffers=False) if world>1 else model
        opt=torch.optim.AdamW(model.parameters(),lr=1e-4,fused=device.type=="cuda")
        if device.type=="cuda":
            torch.cuda.reset_peak_memory_stats(device)
        rng=np.random.default_rng(4117+rank); durations=[]; losses=[]
        if world>1:
            dist.barrier()
        for i in range(args.steps+args.warm):
            if device.type=="cuda":
                torch.cuda.synchronize(device)
            start=time.perf_counter()
            x,y=data.batch(rng.integers(data.available,size=args.batch),device)
            cut=args.burn
            with torch.autocast("cuda",dtype=torch.bfloat16,enabled=device.type=="cuda"):
                with torch.no_grad():
                    _,state=model({k:v[:,:cut] for k,v in x.items()})
                out,_=net({k:v[:,cut:] for k,v in x.items()},state)
                loss=objective(out,{k:v[:,cut:] for k,v in y.items()})
            opt.zero_grad(set_to_none=True)
            loss.backward()
            grad=torch.nn.utils.clip_grad_norm_(model.parameters(),1.,error_if_nonfinite=True)
            opt.step()
            if device.type=="cuda":
                torch.cuda.synchronize(device)
            if i>=args.warm:
                durations.append(time.perf_counter()-start); losses.append(loss.detach().item())
        stats=torch.tensor(durations,dtype=torch.float64,device=device)
        if world>1:
            dist.all_reduce(stats,dist.ReduceOp.MAX)
        steps=stats.cpu().numpy()
        updates=args.batch*world*(data.length-args.burn)
        result["training"]={"timed_updates":len(steps),"warmup_updates":args.warm,"seconds_per_step":quant(steps),
              "supervised_positions_s":updates/float(steps.mean()),"positions_s_by_thirds":[updates/float(c.mean()) for c in np.array_split(steps,3)],
              "min_loss":min(losses),"max_loss":max(losses),"last_gradient_norm":float(grad)}
    if device.type=="cuda":
        mem=torch.tensor([torch.cuda.max_memory_allocated(device),torch.cuda.max_memory_reserved(device)],device=device)
        if world>1:
            dist.all_reduce(mem,dist.ReduceOp.MAX)
        result["peak_mib"]=(mem.cpu().numpy()/2**20).tolist()
    if rank==0:
        result["inventory_after"]=inventory()
        path=args.out/(args.tag+".json")
        tmp=path.with_suffix(".tmp")
        tmp.write_text(json.dumps(result,indent=2),encoding="utf8"); tmp.replace(path)
        print(args.tag,result["parameters"],result.get("training",{}).get("supervised_positions_s"),
              result.get("peak_mib"),result.get("inference",{}).get("latency_ms"),flush=True)
    if world>1:
        dist.destroy_process_group()


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--out",required=True,type=Path); p.add_argument("--tag",required=True)
    p.add_argument("--size",choices=tuple(SIZES),default="base"); p.add_argument("--batch",type=int,default=4)
    p.add_argument("--bucket",type=int,default=32); p.add_argument("--burn",type=int,default=8)
    p.add_argument("--warm",type=int,default=4); p.add_argument("--steps",type=int,default=18)
    p.add_argument("--inference",type=int,default=0); p.add_argument("--cpu",action="store_true")
    p.add_argument("--cap-mib",type=int,default=4400); p.add_argument("--cpu-threads",type=int,default=2)
    run(p.parse_args())
