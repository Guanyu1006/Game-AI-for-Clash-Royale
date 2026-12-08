"""Measure batched actors plus the pinned engine on full, verified teacher trajectories."""
import argparse
from collections import Counter
from datetime import datetime,timezone
import json
from pathlib import Path
import time

import numpy as np
import torch
from towerbench import runner,schedule
from arena_lab.base_v2_profile_model import BasePolicy,Packer,SIZES
from arena_lab.v1_data import reset_batch,sources
from arena_lab.v1_run import INSTALL,JVM,POOL,TABLES,records
from royale_base_profile import inventory,quant


@torch.inference_mode()
def run(args):
    torch.manual_seed(1603); torch.set_num_threads(2)
    device=torch.device("cuda" if not args.cpu else "cpu")
    if device.type=="cuda":
        free,total=torch.cuda.mem_get_info()
        if free<(args.cap_mib+600)*2**20:
            raise RuntimeError("Insufficient current GPU headroom")
        torch.cuda.set_per_process_memory_fraction(args.cap_mib*2**20/total)
    summary=json.loads((args.out/"capture.json").read_text())
    s=summary["spec"]; pack=Packer(s)
    with np.load(args.out/"windows.npz") as z:
        model=BasePolicy(s,z["mechanics"],SIZES["base"]).to(device).eval()
    paths,_=sources("train")
    data=sorted([r for p in paths for r in records(p)],key=lambda g:g["game"])
    rng=np.random.default_rng(args.seed); seeds=set(); games=[]
    for i in rng.permutation(len(data)):
        if data[i]["seed"] not in seeds:
            games.append(data[i]); seeds.add(data[i]["seed"])
        if len(games)==args.games:
            break
    before=inventory()
    begin=time.perf_counter()
    infer=0.; verify_time=0.; engine_time=0.; decisions=0; timings=[]
    predictions=0; bad=0; hist=Counter()
    with runner.make_vector(len(games),INSTALL,TABLES,False,JVM) as v:
        reset_batch(v,games,schedule.load_pool(POOL))
        state=tuple(torch.zeros(1,len(games)*2,model.d,device=device) for _ in range(2))
        live=np.ones(len(games),bool)
        recordings=[[dict(seat) for seat in g["actions"]] for g in games]
        hashes=[dict(g["state_hashes"]) for g in games]
        while live.any():
            indices=np.flatnonzero(live); ticks=v.infos[:,v.schema.info["tick"]].copy()
            start=time.perf_counter()
            for i in indices:
                tick=int(ticks[i])
                if tick in hashes[i] and runner.obs_hash(v,i)!=hashes[i][tick]:
                    raise ValueError("Public trajectory mismatch")
            verify_time+=time.perf_counter()-start
            begin_actor=time.perf_counter()
            ee=np.repeat(indices,2); ss=np.tile([0,1],len(indices)); n=len(ee)
            ids=torch.as_tensor(ee*2+ss,device=device)
            obs=v.observations[ee,ss]
            h=obs[:,:len(s["header"])]
            count=int(h[:,pack.h["entity_count"][0]].max())
            bucket=min(s["max_entities"],max(16,16*((count+15)//16)))
            u=obs[:,len(s["header"]):].reshape(n,-1,len(s["entities"]))[:,:bucket]
            mask=v.masks[ee,ss].astype(bool)
            x={k:torch.from_numpy(a).to(device) for k,a in pack.pack(h[:,None],u[:,None],mask[:,None]).items()}
            hidden=tuple(st.index_select(1,ids) for st in state)
            with torch.autocast("cuda",dtype=torch.bfloat16,enabled=device.type=="cuda"):
                out,new=model(x,hidden)
            for st,replacement in zip(state,new):
                st.index_copy_(1,ids,replacement.to(st.dtype))
            prob=out["logp"].exp().cpu().numpy()
            cdf=prob.cumsum(1,dtype=np.float64)
            sampled=(rng.random(n)[:,None]*cdf[:,-1:]>=cdf).sum(1).clip(max=prob.shape[1]-1)
            bad+=int((~mask[np.arange(n),sampled]).sum()); predictions+=n
            timings.append(time.perf_counter()-begin_actor); infer+=timings[-1]
            hist[bucket]+=n
            # The recorded command keeps the profiled length and combat load representative.
            acts=np.zeros((len(games),2),np.int32)
            for i in indices:
                acts[i]=[side.get(int(ticks[i]),0) for side in recordings[i]]
            b=time.perf_counter(); v.step(acts); engine_time+=time.perf_counter()-b
            for i in np.flatnonzero(live & v.dones.astype(bool)):
                end=int(v.infos[i,v.schema.info["tick"]])
                if end!=games[i]["end_tick"] or runner.obs_hash(v,i)!=hashes[i].get(end):
                    raise ValueError("Terminal trajectory mismatch")
                live[i]=False
            decisions+=n
    elapsed=time.perf_counter()-begin
    if bad or predictions!=decisions:
        raise ValueError("Illegal policy proposal during timing")
    receipt={"tag":args.tag,"time":datetime.now(timezone.utc).isoformat(),"mode":"two public recurrent actors timed; recorded trajectory applied",
             "size":"base","device":str(device),"games":len(games),"seed":args.seed,"distinct_seeds":len(seeds),
             "both_seat_decisions":decisions,"elapsed_seconds":elapsed,"completed_games_h":len(games)*3600/elapsed,
             "decision_positions_s":decisions/elapsed,"actor_seconds":infer,"engine_step_seconds":engine_time,
             "audit_seconds":verify_time,"actor_batch_ms":quant(np.asarray(timings)*1000),
             "bad_sampled_actions":bad,"entity_bucket_positions":dict(hist),"verified_terminals":len(games),
             "inventory_before":before,"inventory_after":inventory()}
    (args.out/(args.tag+".json")).write_text(json.dumps(receipt,indent=2),encoding="utf8")
    print(args.tag,len(games),decisions,elapsed,receipt["completed_games_h"],flush=True)


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--out",type=Path,required=True); p.add_argument("--tag",required=True)
    p.add_argument("--games",type=int,default=16); p.add_argument("--seed",type=int,default=1877303)
    p.add_argument("--cap-mib",type=int,default=1900); p.add_argument("--cpu",action="store_true")
    run(p.parse_args())
