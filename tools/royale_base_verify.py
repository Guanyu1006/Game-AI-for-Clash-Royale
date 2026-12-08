"""Check public input boundaries, persistent memory and permutation invariance on replay windows."""
import argparse
import json
from pathlib import Path
import numpy as np
import torch
from arena_lab.base_v2_profile_model import BasePolicy,SIZES
from royale_base_profile import Windows


def counts(model):
    names={"entity_transformer":["blocks","norm"],"spatial_board":["spatial","board_in","board"],
           "temporal_lstm":["lstm"],"context_card_policy":["ctx","slot","when","card","ability","tiles","coarse"],
           "belief_value_aux":["value","q_misc","tile_q","belief","belief_state","response","time","damage"]}
    groups={k:sum(p.numel() for n in ns for p in getattr(model,n).parameters()) for k,ns in names.items()}
    total=sum(p.numel() for p in model.parameters())
    groups["public_features_embeddings"]=total-sum(groups.values())
    return {"total":total,"blocks":groups}


@torch.inference_mode()
def verify(folder):
    torch.set_num_threads(1); torch.manual_seed(312)
    data=Windows(folder,64)
    totals={name:counts(BasePolicy(data.spec,data.mech,sz)) for name,sz in SIZES.items()}
    model=BasePolicy(data.spec,data.mech,SIZES["base"]).eval()
    h,u,m=data.raw
    # Use the densest captured windows so the relational and spatial paths are exercised.
    counts_arr=h[:,:,data.pack.h["entity_count"][0]]
    choose=np.argsort(counts_arr.max(1))[-4:]
    h,u,m=h[choose,:12],u[choose,:12],m[choose,:12]
    def pack(h,u,m):
        return {k:torch.from_numpy(v) for k,v in data.pack.pack(h,u,m).items()}
    x=pack(h,u,m)
    out,state=model(x)
    p=out["logp"].exp().reshape(*m.shape)
    if not torch.isfinite(p).all() or p[~torch.from_numpy(m)].any() or not torch.allclose(p.sum(-1),torch.ones_like(p[...,0]),atol=2e-5):
        raise ValueError("Invalid action distribution")
    def compare(name,other):
        err=float((p-other.reshape_as(p)).abs().max())
        if err>1e-5:
            raise ValueError(f"{name} differs by {err}")
        return err
    short=[]; rec=None
    for i in range(h.shape[1]):
        out_step,rec=model({k:v[:,i:i+1] for k,v in x.items()},rec)
        short.append(out_step["logp"].exp())
    errs={"step_equals_unroll":compare("unroll",torch.stack(short,1))}
    altered=h.copy()
    for k in ("result","seat","reserved","enemy_elixir"):
        altered[...,data.pack.h[k]]=59321
    errs["ignored_headers"]=compare("unobserved or administrative header",model(pack(altered,u,m))[0]["logp"].exp())
    changed=u.copy()
    ec=data.pack.e; rng=np.random.default_rng(241)
    comparisons=0
    for e,t in np.ndindex(h.shape[:2]):
        n=h[e,t,data.pack.h["entity_count"][0]]
        old=changed[e,t,:n].copy()
        ids=old[:,ec["id"]].copy(); target=old[:,ec["target"]].copy()
        ii=ids>=0; tt=target>=0
        old[ii,ec["id"]]+=3000; old[tt,ec["target"]]+=3000
        comparisons+=int(np.isin(target[tt],ids).sum())
        changed[e,t,:n]=old[rng.permutation(n)]
    errs["entity_permutation_and_id_renaming"]=compare("renumber visible entities",model(pack(h,changed,m))[0]["logp"].exp())
    if not comparisons:
        raise ValueError("No visible attack-target links exercised")
    altered_u=u.copy(); altered_u[:,6:]=0
    changed_out=model(pack(h,altered_u,m))[0]["logp"].exp().reshape_as(p)
    errs["future_perturbation_prefix"]=float((p[:,:6]-changed_out[:,:6]).abs().max())
    if errs["future_perturbation_prefix"]>1e-5:
        raise ValueError("Future observations affected an earlier choice")
    raw_ids=np.asarray(data.spec["card_ids"])+1
    fields=data.spec["mechanic_fields"]; known=data.mech[raw_ids,len(fields):]
    report={"architecture_counts":totals,"public_windows":len(choose),"verified_decisions":int(np.prod(h.shape[:2])),
            "visible_target_links_in_checks":comparisons,"max_probability_errors":errs,
            "catalog_ids":len(raw_ids),"public_mechanic_field_known_counts":dict(zip(fields,known.sum(0).astype(int).tolist())),
            "description":"CPU float32, random initialization. Checks exercise the design prototype, not game strength."}
    (folder/"model-checks.json").write_text(json.dumps(report,indent=2),encoding="utf8")
    print(totals["base"]["total"],errs,comparisons,flush=True)


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__); p.add_argument("--out",type=Path,required=True)
    verify(p.parse_args().out)
