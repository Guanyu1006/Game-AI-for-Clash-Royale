"""Export replayable evidence, selected weights and a portable, single-seat inference example."""
from collections import Counter
import json
from pathlib import Path
import tarfile
from types import SimpleNamespace

import numpy as np
import torch
from towerbench import runner,schedule

from .towerbench_spar import export_viewer_replays
from .v1_data import reset_batch
from .v1_evaluate import all_rows
from .v1_features import HISTORY
from .v1_policy import inputs,load_model
from .v1_run import INSTALL,JVM,POOL,ROOT,TABLES,WEIGHTS,digest,read,write


def evidence():
    counts={}
    for part in ("train","extra","validation"):
        receipts=[read(p) for p in (ROOT/"data"/part).glob("*/wave-*.json")]
        counts[part]={k:sum(r[k] for r in receipts) for k in ("verified","rows","wait","plays")}
    soft={}
    for part in ("train","extra","validation"):
        receipts=[read(p) for p in (ROOT/"soft-data"/part).glob("*/complete.json")]
        soft[part]={"games":sum(r["games"] for r in receipts),"positions":sum(r["labels"] for r in receipts)}
    search={}
    for path in sorted((ROOT/"search").iterdir()):
        pts=[]; seen=[]; gaps=[]; steps=0; roots=0; groups=set(); checks=0
        for f in sorted(path.glob("*/episode-*.npz")):
            with np.load(f) as z:
                pts.extend(z["time"].tolist()); seen.extend(z["seen"].tolist())
                groups.update(z["scenario"].tolist()); steps+=int(z["branches"].sum())
                score=(z["returns"]*z["world_weight"][:,:,None,None]).sum(1).mean(1)
                gaps.extend(np.ptp(score,axis=1).tolist())
                roots+=len(score)
                checks+=sum(len(set(map(int,w)))>1 for w in z["hidden_decks"])
        search[path.name]={"roots":roots,"scenarios":len(groups),"branch_decision_steps":steps,
                           "root_seconds_quantiles":(np.quantile(pts,[0,.25,.5,.75,1])/20).tolist(),
                           "revealed_card_counts":dict(Counter(map(str,seen))),
                           "multi_deck_roots":checks,"mean_best_to_worst":float(np.mean(gaps))}
    league={}
    for path in sorted((ROOT/"league").glob("round-*")):
        gs=[r for p in path.glob("roll-*/games.jsonl") for r in read_lines(p)]
        league[path.name]={"games":len(gs),"steps_both_seats":int(sum(sum(g["decisions"])+2 for g in gs)),
                           "invalid":sum(g["fault"] is not None or g["truncated"] or any(g["illegal"]) or any(g["bot_errors"]) for g in gs)}
    checkpoints={p.stem:{"sha256":digest(p),"bytes":p.stat().st_size} for p in (ROOT/"models").glob("*.pt")
                 if not p.name.endswith("resume.pt")}
    return {"expert_demos":counts,"teacher_distribution_labels":soft,"search":search,"league":league,
            "checkpoints":checkpoints,"code":{p.name:digest(p) for p in sorted(Path(__file__).parent.glob("v1_*.py"))}}


def read_lines(p):
    return [json.loads(s) for s in p.read_text().splitlines() if s]


@torch.inference_mode()
def snapshot(out,lock,pool):
    key=lock["independent"]
    ck=ROOT/"models"/(lock["roster"][key]["name"]+".pt")
    model=load_model(ck,"cpu")
    game=sorted((g for g in all_rows("test",key) if "lily-ppo" in g["seats"]),key=lambda g:g["game"])[0]
    seat=game["seats"].index("agent")
    commands=[dict(side) for side in game["actions"]]
    candidates=[t for t in commands[seat] if 400<=t<game["end_tick"]]
    target=min(candidates) if candidates else min(400,5*((game["end_tick"]-1)//5))
    with runner.make_vector(1,INSTALL,TABLES,False,JVM) as v:
        reset_batch(v,[game],pool)
        mem=np.zeros((1,HISTORY,4),np.int16)
        for tick in range(0,target+1,5):
            raw=v.observations[0:1,seat].copy()
            h,u=model.codec.compact(raw)
            mem=model.codec.memory(h,mem)
            if tick==target:
                mask=v.masks[0:1,seat].astype(bool)
                pred=model(*inputs(model,h,u,mem,mask,"cpu"))
                np.savez_compressed(out/"single-seat.npz",observation=raw[0],mask=mask[0],memory=mem[0],
                      expected_probabilities=pred["logp"][0].exp().cpu().numpy(),independent_sha256=np.array(digest(ck)))
                write(out/"single-seat.json",{"source":game["game"],"policy":key,"seat":seat,"tick":tick,
                      "recorded_action":commands[seat].get(tick,0),"score_prediction":float((pred["value"][0]+1)/2),
                      "legal_actions":int(mask.sum()),"probability_of_wait":float(pred["logp"][0,0].exp()),
                      "sha256":digest(out/"single-seat.npz")})
            else:
                v.step(np.array([[cmd.get(tick,0) for cmd in commands]],np.int32))


def deliver():
    torch.set_num_threads(1)
    results=read(ROOT/"results.json")
    lock=read(ROOT/"test-lock.json")
    out=ROOT/"delivery"
    out.mkdir(exist_ok=True)
    pool=schedule.load_pool(POOL)
    snapshot(out,lock,pool)
    for key in (lock["guided"],lock["independent"]):
        folder=out/key
        folder.mkdir(exist_ok=True)
        rows=sorted((r for r in all_rows("test",key) if "lily-ppo" in r["seats"]),key=lambda g:g["game"])[:2]
        if rows[0]["matchup"]!=rows[1]["matchup"]:
            raise ValueError("Example match must be a predeterminately selected seat-swapped pair")
        export_viewer_replays(rows,pool,SimpleNamespace(viewer_arena="TrainingCamp",install=INSTALL,tables=TABLES,out=folder),JVM)
        write(folder/"matches.json",rows)
    write(out/"evidence.json",evidence())
    files=set()
    for pattern in ("*.json","models/*.json","models/*.pt","test/*/replay-check.json","test/*/*/games.jsonl",
                    "dev/*/*/games.jsonl","core/*.json","core/*/*/games.jsonl","core/*/replay-check.json","diagnostics/*.json",
                    "diagnostics/*/*/games.jsonl","league/round-*/schedule.json","league/round-*/roll-*/games.jsonl",
                    "proposal-control/*.json","proposal-control/*/replay-check.json","proposal-control/*/*/games.jsonl",
                    "delivery/**/*.json","delivery/*.npz","delivery/*.png","delivery/*.md","spar-release/*.json","spar-release/games.jsonl","jobs/*/status.json"):
        files.update(p for p in ROOT.glob(pattern) if p.is_file() and not p.name.endswith(".resume.pt") and p!=out/"bundle.json")
    # These are explicit, public model weights only. Environments and raw training caches stay on the school host.
    bundle=ROOT/"royale-v1-delivery.tar.gz"
    tmp=bundle.with_suffix(".partial")
    with tarfile.open(tmp,"w:gz",compresslevel=3) as tar:
        for p in sorted(files):
            tar.add(p,arcname=str(p.relative_to(ROOT)),recursive=False)
        for source,_ in WEIGHTS.values():
            tar.add(source,arcname="checkpoints/"+source.name,recursive=False)
        code=Path(__file__).parent
        for source in sorted({*code.glob("v1_*.py"),*code.glob("towerbench_*.py"),code/"run_towerbench.sh",code/"__init__.py"}):
            tar.add(source,arcname="source/arena_lab/"+source.name,recursive=False)
        for name in ("royale_v1_curves.py","verify_royale_v1_delivery.py"):
            script=code.parent/"tools"/name
            if script.is_file():
                tar.add(script,arcname="source/tools/"+name,recursive=False)
    tmp.replace(bundle)
    write(out/"bundle.json",{"sha256":digest(bundle),"bytes":bundle.stat().st_size,"selected":results["selected"],
                             "independent":lock["independent"],"guided":lock["guided"]})
    print(read(out/"bundle.json"))


if __name__=="__main__":
    deliver()
