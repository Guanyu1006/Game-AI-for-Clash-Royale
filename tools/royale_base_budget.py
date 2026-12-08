"""Translate measured school throughput into a reproducible, stage-specific run budget."""
import argparse
import json
import os
from pathlib import Path
import shutil


def load(path):
    return json.loads(path.read_text(encoding="utf8"))


def rates(jobs,pattern,count):
    rows=[load(p) for p in jobs.glob(pattern+"/status.json")]
    if not rows or any(r.get("exit_code")!=0 for r in rows):
        raise ValueError("Incomplete calibration cohort: "+pattern)
    span=max(r["time_started"]+r["seconds"] for r in rows)-min(r["time_started"] for r in rows)
    return {"workers":len(rows),"distinct_logical_cpus":len({n for r in rows for n in r["cores"]}),
            "elapsed_seconds":span,"count":count,"per_hour":count*3600/span}


def hours(n,rate,efficiency):
    return [n/(rate*efficiency[1]),n/(rate*efficiency[0])]


def budget(folder,old,epochs):
    v1=load(old/"delivery/evidence.json")
    parts=[v1["expert_demos"][k] for k in ("train","extra")]
    games=sum(p["verified"] for p in parts)
    positions=sum(p["wait"]+p["plays"] for p in parts)/games
    extra=v1["expert_demos"]["extra"]["verified"]
    retained=len(load(old/"extra-transition.json")["completed"])
    gen=rates(old/"jobs","extra-cpu-*",extra-retained)
    soft=rates(old/"jobs","soft-extra-*",extra)
    val=rates(old/"jobs","test-guided-league-1-*",120)
    branch=rates(old/"jobs","search-late-*",v1["search"]["bc-joint-983"]["branch_decision_steps"])
    io=load(folder/"io/capture.json")
    packing=io["sample_games"]*3600/io["capture_s"]
    bytes_pos=io["full_cache"]["bytes"]/io["full_cache"]["verified_positions"]
    actor={k:load(folder/(k+".json")) for k in ("actor-cpu","actor-gpu")}
    earn=(.45,.75); collect=(.4,.75); pack=(.5,.75)
    eval_eff=(.4,.75)
    units={"positions_per_game_both_seats":positions,"teacher_collection":gen,"extra_teacher_labels":soft,
           "full_new_cache_games_h":packing,"full_new_cache_bytes_per_position":bytes_pos,"timed_arena_proxy":val,
           "old_counterfactual_branch_decisions_h":branch,"measured_actor_playback_games_h":{k:v["completed_games_h"] for k,v in actor.items()}}
    # If run on the school host, use measured disk space for the existing dense soft-label representation.
    native=old/"soft-data"/"extra"
    if native.is_dir():
        units["compressed_dense_soft_bytes_per_demo_game"]=sum(p.stat().st_size for p in native.glob("*/*.npz"))/extra
    elif (folder/"budget.json").exists():
        units["compressed_dense_soft_bytes_per_demo_game"]=load(folder/"budget.json")["observed"]["compressed_dense_soft_bytes_per_demo_game"]
    else:
        raise ValueError("Need original teacher-label files or the school budget receipt")
    training={}
    keys=("base-one-64","base-busy-64","base-second-window","base-two-64","base-four-64","base-four-shared")
    for name in keys:
        p=load(folder/(name+".json"))
        r=p["training"]["supervised_positions_s"]
        training[name]={"ranks":p["world_size"],"supervised_positions_s":r,"peak_reserved_mib":p["peak_mib"][1]}
    scenarios={}
    for n in (5000,20000,50000):
        pos=n*positions*epochs
        gpu={}
        for k,p in training.items():
            rate=p["supervised_positions_s"]*3600
            wall=hours(pos,rate,earn)
            gpu[k]={"hot_cache_hours":pos/rate,"planning_wall_hours":wall,
                    "planning_allocated_card_hours":[v*p["ranks"] for v in wall]}
        scenarios[str(n)]={"training_games":n,"whole_swapped_pairs_if_complete":n//2,"effective_passes":epochs,
            "supervised_positions":pos,"collection_h":hours(n,gen["per_hour"],collect),
            "full_replay_cache_h":hours(n,packing,pack),"optional_soft_annotation_h":hours(n,soft["per_hour"],collect),
            "measured_format_cache_gib":n*positions*bytes_pos/2**30,
            "optional_soft_cache_gib":n*units["compressed_dense_soft_bytes_per_demo_game"]/2**30,"training":gpu}
    research={}
    for n in (10000,50000):
        actor_wall=hours(n,actor["actor-gpu"]["completed_games_h"],collect)
        research[str(n)]={"single_gpu_actor_wall_h":actor_wall,"cpu_single_worker_wall_h":hours(n,actor["actor-cpu"]["completed_games_h"],collect),
                          "bottleneck":"Fixed expert trajectories measured with two prototype actors; opponent mix and real learned game lengths can differ."}
    space=shutil.disk_usage(folder)
    comparisons={}
    matrix_positions=(5000+20000)*positions*epochs*3
    for size in ("small","base","large"):
        profile=load(folder/"rules-v1"/("matched-"+size+".json"))
        throughput=profile["training"]["supervised_positions_s"]
        comparisons[size]={"parameters":profile["parameters"],"single_card_positions_s":throughput,
                "measured_reserved_mib":profile["peak_mib"][1],
                "three_seeds_at_5k_and_20k_card_hours":hours(matrix_positions,throughput*3600,earn)}
    matrix=[sum(comparisons[s]["three_seeds_at_5k_and_20k_card_hours"][i] for s in ("small","base")) for i in (0,1)]
    old_receipt=load(folder/"budget.json") if (folder/"budget.json").is_file() else {}
    host=old_receipt.get("school_snapshot",{"filesystem_free_gib":space.free/2**30,"filesystem_total_gib":space.total/2**30,
              "logical_cpu_affinity":len(os.sched_getaffinity(0)) if hasattr(os,"sched_getaffinity") else None})
    return {"observed":units,"learners":training,"assumptions":{"learner_realization":earn,"generation_realization":collect,
          "cache_realization":pack,"timed_arena_realization":eval_eff,"full_pass_definition":"one loss-bearing position at every natural decision of both seats; burn-in excluded from count but included in timing"},
          "scenarios":scenarios,"extra_actor_collection":research,"512_game_timed_dev_proxy_h":hours(512,val["per_hour"],eval_eff),
          "matched_same_device_size_profiles":comparisons,"matrix_small_base_5k_20k_three_seeds_card_hours":matrix,
          "school_snapshot":host}


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--out",required=True,type=Path); p.add_argument("--v1-root",required=True,type=Path)
    p.add_argument("--epochs",type=int,default=6)
    args=p.parse_args()
    report=budget(args.out,args.v1_root,args.epochs)
    (args.out/"budget.json").write_text(json.dumps(report,indent=2),encoding="utf8")
    print(json.dumps(report["scenarios"]["20000"],indent=2))
