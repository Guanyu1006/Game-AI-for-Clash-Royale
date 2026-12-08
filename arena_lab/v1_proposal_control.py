"""Post-selection assessment with an identical proposal distribution and sampler, on fresh seeds."""
import os
import numpy as np
import torch
from towerbench import replay,schedule

from .towerbench_trial import fixtures, scores
from .v1_guided import GuidedBot, advisor
from .v1_run import INSTALL,JVM,POOL,ROOT,TABLES,entry,freeze,play,read,records,valid_game,write
from .v1_studies import effect

ARMS=("guided","proposal-only","original-ppo")


class ProposalOnly(GuidedBot):
    def decision(self,envs,seats,h,u,m,mask):
        lp,_=advisor(self.expert,self.vec.observations[envs,seats],mask,self.net.spec)
        legal=torch.as_tensor(mask,dtype=torch.bool,device=self.device)
        log_prob=torch.as_tensor(lp.astype(np.float16),device=self.device).float().masked_fill(~legal,-1e4).log_softmax(1)
        return {"logp":log_prob},{}


def protocol():
    lock=read(ROOT/"test-lock.json")
    orig=read(ROOT/"protocol.json")
    selected=lock["guided"]
    games=fixtures("new-proposal-check",orig["splits"]["test"],("lily-il","lily-ppo"),16,81207309)
    existing={g["seed"] for g in orig["schedules"]["test"]+orig["schedules"]["dev"]}
    if any(g.seed in existing for g in games):
        raise ValueError("Control schedule reused a development or test seed")
    p={"arms":list(ARMS),"selected":selected,"weight":lock["roster"][selected],
       "games":[g.to_json() for g in games],"timing":"registered after original sealed report; same model, fresh seeds",
       "primary":"guided minus proposal-only, full legal mask, fp16 log-prior and shared joint sampler",
       "secondary":"guided minus original PPO with its native runner and two-stage sampling"}
    freeze(ROOT/"proposal-control"/"protocol.json",p)
    return p


def run(arm,shard,parts):
    if arm not in ARMS:
        raise ValueError(arm)
    p=protocol()
    torch.set_num_threads(1)
    if arm=="original-ppo":
        from .towerbench_trial import net_entry
        from .v1_run import WEIGHTS
        model=net_entry("agent",*WEIGHTS["lily-ppo"],os.environ.get("ROYALE_DEVICE","cpu"))
    else:
        model=entry("agent",ROOT/"models"/(p["weight"]["name"]+".pt"))
        if model["args"]["sha256"]!=p["weight"]["sha256"]:
            raise ValueError("Changed checkpoint in post-selection comparison")
        if arm=="proposal-only":
            model["factory"]="arena_lab.v1_proposal_control:ProposalOnly"
    games=[schedule.GameSpec.from_json(g) for i,g in enumerate(p["games"]) if i//2%int(parts)==int(shard)]
    play(games,[model,entry("lily-il"),entry("lily-ppo")],ROOT/"proposal-control"/arm/str(shard),True)


def finish():
    p=protocol()
    table={}
    by_arm={}
    for arm in ARMS:
        out=ROOT/"proposal-control"/arm
        games=[g for f in sorted(out.glob("*/games.jsonl")) for g in records(f)]
        if (len(games)!=len(p["games"]) or {g["game"] for g in games}!={g["game"] for g in p["games"]}
                or not all(valid_game(g) for g in games)):
            raise ValueError("Incomplete proposal control")
        m,paired=scores(games)
        by_arm[arm]=np.array([[paired[r][k] for k in sorted(paired[r])] for r in ("lily-il","lily-ppo")])
        checks=replay.check(games,schedule.load_pool(POOL),INSTALL,TABLES,jvm_args=JVM)
        if len(checks)!=len(games) or not all(row["ok"] for row in checks):
            raise ValueError("Proposal control replay mismatch")
        write(out/"replay-check.json",checks)
        table[arm]={"wins":sum(x["wins"] for x in m.values()),"games":len(games),"opponents":m}
    write(ROOT/"proposal-control"/"results.json",{"arms":table,"paired_guided_minus":{
        n:effect((by_arm["guided"]-by_arm[n])[None]) for n in ("proposal-only","original-ppo")}})
