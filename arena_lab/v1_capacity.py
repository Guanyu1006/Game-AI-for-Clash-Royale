"""Matched development experiment varying hidden widths with identical data and training schedule."""
import torch

from .v1_policy import RoyaleBot, RoyalePolicy, checksum, mlp
from .v1_run import ROOT, TRAIN_SEEDS, entry, freeze, play, read, select_games
from .v1_train import fit


class WidePolicy(RoyalePolicy):
    def __init__(self, spec, mode="jointwide"):
        super().__init__(spec,"joint")
        if mode != "jointwide":
            raise ValueError(mode)
        # Change only the hidden widths. State outputs, event memory and the board stay identical.
        for name in ("state","context","slot"):
            block = getattr(self,name)
            setattr(self,name,mlp(block[0].in_features,4*block[0].out_features,block[-1].out_features))


def load_wide(checkpoint,device):
    ck = torch.load(checkpoint,map_location="cpu",weights_only=True)
    model = WidePolicy(ck["spec"])
    model.load_state_dict(ck["model"])
    model.calibration.update(ck.get("calibration",{}))
    return model.to(device).eval()


class WideBot(RoyaleBot):
    def __init__(self,checkpoint,sha256,device="cpu"):
        if checksum(checkpoint)!=sha256:
            raise ValueError("Capacity-control checkpoint checksum differs")
        self.net=load_wide(checkpoint,device)
        self.device,self.sha,self.belief=device,sha256,True
        self.rngs,self.traces,self.trace_dir={},{},None


def train(index):
    seed=TRAIN_SEEDS[int(index)]
    freeze(ROOT/"diagnostics"/"capacity-protocol.json",{"seeds":list(TRAIN_SEEDS),"control":"bc-joint",
           "change":"4x internal state, context and slot MLP widths; same encoders, head outputs and loss",
           "stages":["warm","bc"],"match":"all three seed pairs on unchanged dev fixtures; excluded from test selection"})
    for stage in ("warm","bc"):
        fit(stage,"jointwide",seed,make_model=WidePolicy,read_model=load_wide)


def games(index,shard,parts):
    seed=TRAIN_SEEDS[int(index)]
    torch.set_num_threads(1)
    pairs=select_games("dev",int(shard),int(parts))
    for width in ("joint","jointwide"):
        name=f"bc-{width}-{seed}"
        # Original dev results can only be reused when the actual saved checkpoint matches.
        already=ROOT/"dev"/"bc"
        selected=read(ROOT/"models"/"bc-selection.json")
        if name==selected["name"] and already.exists():
            continue
        model=entry("agent",ROOT/"models"/(name+".pt"))
        if width=="jointwide":
            model["factory"]="arena_lab.v1_capacity:WideBot"
        roster=[model,entry("lily-il"),entry("lily-ppo")]
        play(pairs,roster,ROOT/"diagnostics"/name/str(shard),True)
