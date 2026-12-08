"""Capture contiguous public-seat windows for capacity profiling on verified training replays."""
import argparse
from collections import Counter
import json
from pathlib import Path
import time

import numpy as np
from towerbench import runner,schedule
from arena_lab.v1_data import reset_batch,sources
from arena_lab.v1_run import INSTALL,JVM,POOL,ROOT,TABLES,read,records


def mechanics(vocabulary,revision):
    tables={key:read(TABLES/(name+".json"))["rows"] for key,name in
            (("troop","spells_characters"),("building","spells_buildings"),("spell","spells_other"),
             ("evolved","spells_evolved"),("hero","spells_hero_form"),("units","characters"),("buildings","buildings"),
             ("projectiles","projectiles"),("areas","area_effect_objects"))}
    fields=("troop","building","spell","evolved","hero","ManaCost","SummonNumber","Radius","CanDeployOnEnemySide",
            "Hitpoints","Damage","Range","HitSpeed","Speed","AttacksAir","AttacksGround",
            "OnlyBuildings" if revision=="profile-v0" else "TargetOnlyBuildings","DeployTime")
    desc=np.zeros((len(vocabulary)+1,len(fields)*2),np.float32)
    def get(d,k):
        x=d.get(k)
        if isinstance(x,(int,float)):
            return float(x)
        return None
    for i,name in enumerate(vocabulary,1):
        groups=[k for k in fields[:5] if name in tables[k]]
        entity = (tables["units"].get(name) or tables["buildings"].get(name)) if revision == "rules-v2" else None
        if not groups and entity is None:
            continue
        card=tables[groups[0]][name]["columns"] if groups else {}
        summoned=card.get("SummonCharacter") or card.get("SummonBuilding") or name
        body=(tables["units"].get(summoned) or tables["buildings"].get(summoned) or {}).get("columns",{})
        public_kind = groups if groups else ["troop" if name in tables["units"] else "building"]
        values=[float(k in public_kind) for k in fields[:5]]+[get(card,k) for k in fields[5:9]]+[get(body,k) for k in fields[9:]]
        if revision in ("rules-v1","rules-v2"):
            projectile=tables["projectiles"].get(card.get("Projectile"),{}).get("columns",{})
            area=tables["areas"].get(card.get("AreaEffectObject"),{}).get("columns",{})
            for field in ("Radius","Damage","AttacksAir","AttacksGround"):
                j=fields.index(field)
                if values[j] is None:
                    key={"AttacksAir":"AoeToAir","AttacksGround":"AoeToGround"}.get(field,field)
                    values[j]=next((get(d,key) for d in (projectile,area) if get(d,key) is not None),None)
        for j,x in enumerate(values):
            if x is not None:
                desc[i,j]=np.sign(x)*np.log1p(abs(x))/5
                desc[i,len(fields)+j]=1.
    return desc,fields


def capture(out,games_requested,steps,full_cache=False,revision="rules-v1"):
    out.mkdir(parents=True,exist_ok=True)
    paths,_=sources("train")
    rows=sorted((r for p in paths for r in records(p)),key=lambda g:g["game"])
    rng=np.random.default_rng(145902)
    used=set()
    games=[]
    for i in rng.permutation(len(rows)):
        row=rows[i]
        if row["seed"] not in used and row["end_tick"]>5*steps*4:
            used.add(row["seed"]); games.append(row)
        if len(games)==games_requested:
            break
    if len(games)!=games_requested:
        raise ValueError("Insufficient training fixtures")
    result={k:[] for k in ("header","entity","mask","action","opp_hand","outcome")}
    windows=[]
    counts=Counter()
    started=time.perf_counter()
    full={}
    if full_cache:
        (out/"shards").mkdir(exist_ok=True)
    with runner.make_vector(len(games),INSTALL,TABLES,False,JVM) as v:
        reset_batch(v,games,schedule.load_pool(POOL))
        fields=list(v.schema.header_fields)
        E=list(v.schema.entity_fields)
        h=len(fields)
        n=v.observations.shape[-1]-h
        max_entities=n//len(E)
        cards=[j for j,k in enumerate(fields) if k=="hand_card"]
        end_counts=[(g["end_tick"]+4)//5 for g in games]
        window_starts=[set(np.linspace(0,n-steps,4,dtype=int)) for n in end_counts]
        commands=[[dict(seat) for seat in g["actions"]] for g in games]
        hashes=[dict(g["state_hashes"]) for g in games]
        active=np.ones(len(games),bool)
        buffers={}
        desc,mfields=mechanics(v.vocabulary,revision)
        for step in range(max(end_counts)):
            acts=np.zeros((len(games),2),np.int32)
            for i in np.flatnonzero(active):
                tick=int(v.infos[i,v.schema.info["tick"]])
                if tick in hashes[i] and runner.obs_hash(v,i)!=hashes[i][tick]:
                    raise ValueError("Training replay desynchronization")
                acts[i]=[side.get(tick,0) for side in commands[i]]
                for seat in (0,1):
                    obs=v.observations[i,seat]
                    visible=int(obs[fields.index("entity_count")])
                    counts[visible]+=1
                    key=i,seat
                    if full_cache:
                        trace=full.setdefault(key,[])
                        trace.append((obs[:h].copy(),obs[h:].reshape(max_entities,len(E))[:visible].copy(),
                                      np.packbits(v.masks[i,seat]),int(acts[i,seat]),v.observations[i,1-seat,cards].copy()))
                    if step in window_starts[i]:
                        buffers[key]=[]
                    if key not in buffers:
                        continue
                    buffers[key].append((obs.copy(),np.packbits(v.masks[i,seat]),acts[i,seat],
                                         v.observations[i,1-seat,cards].copy()))
                    if len(buffers[key])==steps:
                        buf=buffers.pop(key)
                        obs_batch=np.stack([s[0] for s in buf])
                        result["header"].append(obs_batch[:,:h])
                        result["entity"].append(obs_batch[:,h:].reshape(steps,max_entities,len(E)))
                        for col,idx in (("mask",1),("action",2),("opp_hand",3)):
                            result[col].append(np.stack([s[idx] for s in buf]))
                        score=games[i]["score_seat0"] if seat==0 else 1-games[i]["score_seat0"]
                        result["outcome"].append(int(round(2*score)))
                        windows.append({"game":games[i]["game"],"seat":seat,"first_tick":tick-5*(steps-1)})
            v.step(acts)
            for i in np.flatnonzero(active & v.dones.astype(bool)):
                tick=int(v.infos[i,v.schema.info["tick"]])
                if tick!=games[i]["end_tick"] or runner.obs_hash(v,i)!=hashes[i].get(tick):
                    raise ValueError("Terminal replay mismatch")
                if full_cache:
                    for seat in (0,1):
                        hh,units,packed,ac,hidden=zip(*full.pop((i,seat)))
                        path=out/"shards"/f"game-{i:03}-{seat}.npz"
                        np.savez_compressed(path,header=np.stack(hh),units=np.concatenate(units),
                               offsets=np.asarray([0,*np.cumsum([len(u) for u in units])],np.int32),
                               mask=np.stack(packed),action=np.asarray(ac,np.int16),target_opp_hand=np.stack(hidden),
                               outcome=(games[i]["score_seat0"] if seat==0 else 1-games[i]["score_seat0"]),
                               original=games[i]["game"],seed=games[i]["seed"],seat=seat)
                active[i]=False
        if active.any() or len(windows)!=len(games)*8:
            raise ValueError("Missing windows or unfinished fixtures")
        spec={"header":fields,"entities":E,"vocab":len(v.vocabulary),"max_entities":max_entities,"actions":v.schema.actions,
              "rows":v.schema.rows,"cols":v.schema.cols,"slots":v.schema.hand_slots,"first_ability":v.schema.first_ability,
              "tile_units":v.schema.tile_units,"mechanic_fields":mfields,"vocab_hash":v.vocabulary_hash,
              "content_hash":v.content_sha,"card_ids":read(ROOT/"data/train/0/spec.json")["card_ids"]}
    arrays={k:np.stack(v) for k,v in result.items()}
    np.savez_compressed(out/"windows.npz",**arrays,mechanics=desc)
    meta={"spec":spec,"mechanics_revision":revision,"windows":windows,"sample_games":len(games),"decisions_both_seats":sum(counts.values()),
          "sampling":"four contiguous windows per actual training game per seat", "entity_counts":dict(counts),
          "confirmed_replay_terminals":len(games),"capture_s":time.perf_counter()-started,
          "steps_per_window":steps,"cache_bytes":(out/"windows.npz").stat().st_size}
    if full_cache:
        shards=sorted((out/"shards").glob("*.npz"))
        stored=0
        for shard in shards:
            with np.load(shard) as z:
                stored+=len(z["action"])
                if z["offsets"][-1]!=len(z["units"]) or len(z["offsets"])!=len(z["action"])+1:
                    raise ValueError("Malformed contiguous cache")
        if stored!=sum(counts.values()):
            raise ValueError("Missing full decision rows")
        meta["full_cache"]={"shards":len(shards),"verified_positions":stored,"bytes":sum(s.stat().st_size for s in shards)}
    (out/"capture.json").write_text(json.dumps(meta,indent=2),encoding="utf8")
    print({k:v for k,v in meta.items() if k not in ("spec","windows","entity_counts")},flush=True)


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--out",type=Path,required=True)
    p.add_argument("--games",type=int,default=16)
    p.add_argument("--steps",type=int,default=32)
    p.add_argument("--full-cache",action="store_true")
    p.add_argument("--mechanics-revision",choices=("rules-v1","profile-v0"),default="rules-v1")
    args=p.parse_args()
    capture(args.out,args.games,args.steps,args.full_cache,args.mechanics_revision)
