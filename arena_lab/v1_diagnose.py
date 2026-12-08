"""Development-only bottleneck diagnostics using matched timing, card and tile substitutions."""
import math
import os
from dataclasses import replace

import numpy as np
import torch
from towerbench import schedule

from .v1_expert import Expert
from .v1_guided import advisor
from .v1_policy import RoyaleBot,inputs,load_model
from .v1_run import POOL,ROOT,entry,freeze,play,read,records,select_games,valid_game,write
from .v1_train import ReplayDataset,selected_bc
from .towerbench_trial import scores

COMBINATIONS=tuple(f"{i:03b}" for i in range(8))


class SubstitutionBot(RoyaleBot):
    def __init__(self,checkpoint,sha256,device,bits):
        super().__init__(checkpoint,sha256,device)
        self.bits=tuple(map(int,bits))
        self.expert=Expert("lily-ppo",self.device)
        self.max_batch=4

    def decision(self,envs,seats,h,u,m,mask):
        x=inputs(self.net,h,u,m,mask,self.device)
        out=self.net(*x)
        prior,_=advisor(self.expert,self.vec.observations[envs,seats],mask,self.net.spec)
        logs=[out["logp"].float(),torch.as_tensor(prior,device=self.device)]
        types=[]
        locations=[]
        s=self.net.spec
        for lp in logs:
            tiles=lp[:,1:s["first_ability"]].reshape(len(lp),s["slots"],-1)
            card=tiles.logsumexp(2)
            types.append(torch.cat((lp[:,:1],card,lp[:,s["first_ability"]:]),1))
            locations.append(tiles.log_softmax(2))
        gate,card,tile=self.bits
        event=types[gate][:,1:].logsumexp(1,keepdim=True)
        kinds=torch.cat((types[gate][:,:1],event+types[card][:,1:].log_softmax(1)),1)
        full=torch.cat((kinds[:,:1],(kinds[:,1:1+s["slots"],None]+locations[tile]).flatten(1),
                        kinds[:,1+s["slots"]:]),1)
        out["logp"]=full.masked_fill(~x[3],-1e4).log_softmax(1)
        return out,{}


def protocol():
    freeze(ROOT/"diagnostics"/"protocol.json",{"parent":"search-student","teacher":"lily-ppo",
           "bits":["time_gate","card_or_ability_given_play","tile_given_card"],"conditions":list(COMBINATIONS),
           "schedule":"pre-existing dev, same game/seat RNG for every substitution, no selection feedback",
           "reward_control":{"parent":"search-student","trajectories":"same 64 main games of round 1",
                             "terminal":"league-main-1","variant":"diagnostic-shaped","scale":.5,"gamma":.999,"lambda":.97,
                             "potential":"normalized own minus opponent tower HP; terminal potential zero",
                             "optimizer":"same seed, batches, learning rate, PPO clip and shared initial critic"}})


def match(key,shard,parts):
    torch.set_num_threads(1)
    if key in COMBINATIONS:
        learner=entry("agent",ROOT/"models/search-student.pt")
        learner["factory"]="arena_lab.v1_diagnose:SubstitutionBot"
        learner["args"]["bits"]=key
    elif key=="training-decks":
        learner=entry("agent",ROOT/"models"/(selected_bc()+".pt"))
    elif key=="shaped":
        learner=entry("agent",ROOT/"models/diagnostic-shaped.pt")
    else:
        raise ValueError(key)
    games=select_games("dev",int(shard),int(parts))
    if key=="training-decks":
        from .v1_challenge import WIN_CONDITIONS
        pool=schedule.load_pool(POOL)
        splits=read(ROOT/"protocol.json")["splits"]
        def core(i):
            return {c.split(" (")[0] for c in pool[i-1]["cards"]}.intersection(WIN_CONDITIONS)
        mapping={}
        for i in splits["validation"]:
            differences=[len(core(i).symmetric_difference(core(j))) for j in splits["train"]]
            best=np.flatnonzero(np.asarray(differences)==min(differences))
            j=int(np.random.default_rng(41009+i).choice(best))
            mapping[i]=splits["train"][j]
        games=[replace(g,decks=tuple(mapping[i] for i in g.decks)) for g in games]
        freeze(ROOT/"diagnostics"/"training-deck-map.json",{str(k):v for k,v in mapping.items()})
    play(games,[learner,entry("lily-il"),entry("lily-ppo")],ROOT/"diagnostics"/key/str(shard),True)


@torch.inference_mode()
def offline():
    device=os.environ.get("ROYALE_DEVICE","cpu")
    summaries={}
    for split in ("train","validation"):
        ds=ReplayDataset(["train","extra"] if split=="train" else ["validation"])
        for name in (selected_bc(),"soft-student","search-student"):
            model=load_model(ROOT/"models"/(name+".pt"),device)
            total=np.zeros(15)
            for idx in np.array_split(np.arange(ds.size),math.ceil(ds.size/160)):
                x,y=ds.batch(idx,model,device)
                out=model(*x)
                action=y["act"].long()
                play=action!=0
                is_tile=(action>0)&(action<model.spec["first_ability"])
                w=torch.where(play,1.,1/.14)
                types=out["types"].float()
                event=types[:,1:].logsumexp(1)
                kind=torch.where(is_tile,1+(action-1)//model.cells,
                                 torch.where(play,1+model.slots+action-model.spec["first_ability"],0))
                type_lp=types.gather(1,kind[:,None]).flatten()
                gate=-torch.where(play,event,types[:,0])
                ce_card=event-type_lp
                flat=out["logp"].gather(1,action[:,None]).flatten()
                ce_tile=type_lp-flat
                slot=(kind-1).clamp(0,model.slots-1)
                tile_lp=out["logp"][:,1:model.spec["first_ability"]].reshape(len(idx),model.slots,-1)[torch.arange(len(idx),device=device),slot]
                true_tile=(action-1).clamp_min(0)%model.cells
                top=tile_lp.argmax(1)
                dist=(top%model.cols-true_tile%model.cols).abs()+(top//model.cols-true_tile//model.cols).abs()
                rank=tile_lp.topk(5,dim=1).indices
                val=(out["value"].float()-y["value"]).square()/4
                stats=torch.stack((w.sum(),(gate*w).sum(),play.sum(),(ce_card*play).sum(),
                   ((types[:,1:].argmax(1)+1==kind)*play).sum(),is_tile.sum(),(ce_tile*is_tile).sum(),
                   ((top==true_tile)*is_tile).sum(),((rank==true_tile[:,None]).any(1)*is_tile).sum(),
                   (dist*is_tile).sum(),(event.exp()*w).sum(),(val*w).sum(),(-flat*w).sum(),
                   ((event.exp()-play.float()).square()*w).sum(),(play*w).sum()))
                total+=stats.cpu().numpy()
            a=total
            summaries[name+"/"+split]={"decisions_retained":ds.size,"games":ds.games,"gate_nll":a[1]/a[0],
              "card_given_play_nll":a[3]/a[2],"card_given_play_top1":a[4]/a[2],"tile_given_card_nll":a[6]/a[5],
              "tile_top1":a[7]/a[5],"tile_top5":a[8]/a[5],"tile_manhattan":a[9]/a[5],"predicted_play":a[10]/a[0],
              "value_brier":a[11]/a[0],"joint_nll":a[12]/a[0],"gate_brier":a[13]/a[0],"observed_play":a[14]/a[0]}
    write(ROOT/"diagnostics"/"offline.json",summaries)


def finish():
    sources={k:ROOT/"diagnostics"/k for k in (*COMBINATIONS,"shaped","training-decks")}
    sources["terminal"]=ROOT/"dev"/"league-main-1"
    sources["validation-decks"]=ROOT/"dev"/"bc"
    grouped,summary={},{}
    for key,path in sources.items():
        rows=[r for p in sorted(path.glob("*/games.jsonl")) for r in records(p)]
        if {r["game"] for r in rows}!={g.game for g in select_games("dev",0,1)} or not all(valid_game(r) for r in rows):
            raise ValueError(f"Incomplete diagnostic {key}")
        metrics,groups=scores(rows)
        grouped[key]=np.array([[groups[r][m] for m in sorted(groups[r])] for r in ("lily-il","lily-ppo")])
        summary[key]={"wins":sum(v["wins"] for v in metrics.values()),"games":len(rows),"opponents":metrics,
                      "macro":float(grouped[key].mean())}
    rng=np.random.default_rng(53381)
    def effect(delta):
        pick=rng.integers(0,delta.shape[1],(10000,*delta.shape))
        bootstrap=delta[np.arange(delta.shape[0])[None,:,None],pick].mean((1,2))
        return {"mean":float(delta.mean()),"stratified_paired_ci95":np.quantile(bootstrap,[.025,.975]).tolist()}
    signals={}
    for j,component in enumerate(("timing","card","tile")):
        ds=[grouped[k[:j]+"1"+k[j+1:]]-grouped[k] for k in COMBINATIONS if k[j]=="0"]
        signals[component]=effect(np.mean(ds,axis=0))
    write(ROOT/"diagnostics"/"results.json",{"conditions":summary,"factorial_teacher_substitution":signals,
          "shaped_minus_terminal":effect(grouped["shaped"]-grouped["terminal"]),
          "familiar_decks_minus_heldout":effect(grouped["training-decks"]-grouped["validation-decks"]),
          "training_lambda_credit_half_life_seconds":float(.25*np.log(.5)/np.log(.999*.97))})


def dispatch(command,args):
    if command in ("proposals","proposals-finish"):
        from .v1_proposal_control import run,finish as proposals_finish
        (run if command=="proposals" else proposals_finish)(*args)
    elif command=="studies-finish":
        from .v1_studies import finish as study_finish
        study_finish()
    elif command=="diversity":
        from .v1_diversity import train
        train(*args)
    elif command in ("capacity","capacity-games"):
        from .v1_capacity import train,games
        (train if command=="capacity" else games)(*args)
    elif command=="coverage":
        from .v1_coverage import audit
        audit()
    elif command=="prepare":
        protocol()
    elif command=="offline":
        offline()
    elif command=="shape":
        from .v1_league import update
        update(1,"main",.5)
    elif command=="match":
        match(*args)
    elif command=="sweep":
        for key in (*COMBINATIONS,"training-decks","shaped"):
            match(key,*args)
    elif command=="finish":
        finish()
    else:
        raise ValueError(command)
