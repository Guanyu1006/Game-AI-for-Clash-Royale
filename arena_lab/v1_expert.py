"""Batched fixed teachers with caller-supplied independent or paired random numbers."""
import numpy as np
import torch
from clashai.model.policy import load_net, tile_probs, type_probs

from .v1_run import WEIGHTS, digest


class Expert:
    def __init__(self, name, device):
        path, sha = WEIGHTS[name]
        if digest(path)!=sha:
            raise ValueError(f"Wrong teacher {name}")
        self.net,_ = load_net(path,device)
        self.net.eval()
        self.net.fp32_heads = True
        self.device = device

    @staticmethod
    def sample(probs, u):
        cdf = probs.float().cpu().numpy().astype(np.float64).cumsum(1)
        return ((np.asarray(u)[:,None]*cdf[:,-1:]) >= cdf).sum(1).clip(max=cdf.shape[1]-1)

    @torch.inference_mode()
    def act(self, obs, masks, u):
        spec, model = self.net.spec,self.net
        counts = np.minimum(obs[:,spec.header["entity_count"][0]],model.config.max_entities)
        width = max(1,int(counts.max()))
        header = torch.as_tensor(np.ascontiguousarray(obs[:,:spec.header_ints]),device=self.device)
        units = obs[:,spec.header_ints:spec.header_ints+width*spec.entity_ints].reshape(len(obs),width,-1)
        units = torch.as_tensor(np.ascontiguousarray(units),device=self.device)
        mask = torch.as_tensor(masks.astype(bool),device=self.device)
        valid = torch.as_tensor(np.arange(width)[None,:]<counts[:,None],device=self.device)
        with torch.autocast("cuda",dtype=torch.bfloat16,enabled=self.device=="cuda"):
            out = model(header,units,valid)
            probs = type_probs(out["type_logits"].float(),spec.type_mask(mask),1.,1.)
            kind = self.sample(probs,u[:,0])
            rows = np.flatnonzero((kind>=1)&(kind<=spec.hand_slots))
            tile = np.zeros(len(obs),np.int64)
            if len(rows):
                row = torch.as_tensor(rows,device=self.device)
                slot = torch.as_tensor(kind[rows]-1,device=self.device)
                p = tile_probs(model.tile_logits(out,row,slot).float(),spec.tile_mask(mask[row],slot),1.,1.)
                tile[rows] = self.sample(p,u[rows,1])
        action = spec.encode(torch.from_numpy(kind),torch.from_numpy(tile)).numpy().astype(np.int32)
        return action, out["value"].float().cpu().numpy().reshape(-1)


def speed():
    import os,time
    from .v1_run import ROOT
    from .v1_train import ReplayDataset
    rng = np.random.default_rng(411)
    ds = ReplayDataset(["validation"])
    d = ds.d
    device = os.environ.get("ROYALE_DEVICE","cpu")
    expert = Expert("lily-ppo",device)
    # Profile real header values. The replay extractor retains the entity fields used by the student.
    # Fill other fields with their normal zero padding only for this throughput measurement.
    from .v1_features import Codec
    c = Codec(ds.spec)
    times = []
    for j in range(31):
        idx = rng.integers(0,ds.size,12)
        n = max(1,int(d["header"][idx,c.h["entity_count"][0]].max()))
        units = np.zeros((len(idx),n,c.width),np.int32)
        units[:,:,c.uk] = d["units"][idx,:n]
        obs = np.concatenate((d["header"][idx],units.reshape(len(idx),-1)),1)
        mask = np.unpackbits(d["mask"][idx],axis=1,count=ds.spec["actions"])
        t = time.perf_counter()
        expert.act(obs,mask,rng.random((len(idx),2)))
        if j>0:
            times.append(1000*(time.perf_counter()-t))
    print("12-row inference ms p50/p95", np.percentile(times,[50,95]).tolist(),flush=True)
