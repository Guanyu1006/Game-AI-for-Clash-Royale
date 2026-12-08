"""Resume the dependent training, development and sealed evaluation stages on the school host."""
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import v1_jobs


ROOT=v1_jobs.ROOT
JOBS=ROOT/"jobs"
DRIVER=Path(__file__).with_name("v1_jobs.py")
DEV=["bc","soft-student","search-student","league-main-1","league-main-2","league-main-3",
     "guided-search","guided-league-1","guided-league-2"]


def load(path):
    return json.loads(path.read_text())


def model(name):
    return (ROOT/"models"/(name+".json")).exists()


def group(tag,parts):
    return [JOBS/(f"{tag}-{i}" if parts>1 else tag) for i in range(parts)]


def done(tag,parts):
    return all((d/"status.json").exists() and load(d/"status.json").get("exit_code")==0 for d in group(tag,parts))


def start(tag,args,parts=1,cpu=False,cap=2600):
    started=group(tag,parts)
    failures=[d.name for d in started if (d/"status.json").exists()
              and load(d/"status.json").get("exit_code",0)!=0]
    if failures:
        raise RuntimeError(f"Inspect failed workers, repair and retry: {failures}")
    if all((d/"dispatch.json").is_file() for d in started):
        return
    cmd=[sys.executable,"-B",str(DRIVER),"launch","--tag",tag,"--parts",str(parts),"--cap-mib",str(cap)]
    if cpu:
        cmd.append("--cpu")
    subprocess.run([*cmd,"--arguments",*args],check=True)


def round_stage(r):
    if r==1:
        ready=model("search-student")
    elif r==101:
        ready=model("guided-search") and model("league-specialist-1")
    elif r==102:
        ready=model("guided-league-1") and model("league-specialist-101")
    else:
        ready=model(f"league-main-{r-1}") and model(f"league-specialist-{r-1}")
    if not ready:
        return
    tag=f"r{r}-roll"
    start(tag,["league","collect",str(r),"@i","@n"],8,True)
    if done(tag,8):
        for role in ("main","special"):
            start(f"r{r}-{role}",["league","learn",str(r),role],cap=3300)


def advance():
    if done("soft-fit",1) and done("search-late",4) and done("search-warm",8):
        start("distill",["distill"],cap=3000)
    if model("search-student") and done("search-guided",4) and done("guide-validation",2):
        start("guide-fit",["guide-fit"],cap=2500)
    for key in DEV:
        if (key=="bc" and (ROOT/"models/bc-selection.json").exists()) or model(key):
            start("dev-"+key,["dev",key,"@i","@n"],8,True)
    for r in (1,2,3,101,102):
        round_stage(r)
    if all(done("dev-"+k,8) for k in DEV) and all(model(f"bc-factor-{s}") for s in (401,647,983)):
        start("test-lock",["lock",*DEV],cpu=True)
    frozen=ROOT/"test-lock.json"
    if frozen.exists():
        roster=list(load(frozen)["roster"])
        # Limit concurrent sealed evaluations. Every seat uses single-threaded CPU inference.
        progress=[k for k in roster if not done("test-"+k,12)]
        for key in progress[:2]:
            start("test-"+key,["test",key,"@i","@n"],12,True)
        if not progress:
            start("finish",["finish"],cpu=True)
    return (ROOT/"results.json").is_file() and done("finish",1)


def run():
    with (ROOT/".pipeline.lock").open("a") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        file=ROOT/"pipeline-status.json"
        try:
            while not advance():
                v1_jobs.write(file,{"pid":os.getpid(),"state":"running","updated":time.time()})
                time.sleep(8)
        except Exception as e:
            v1_jobs.write(file,{"pid":os.getpid(),"state":"error","error":str(e),"updated":time.time()})
            raise
        v1_jobs.write(file,{"pid":os.getpid(),"state":"complete","updated":time.time()})


if __name__=="__main__":
    if sys.argv[1:] == ["start"]:
        with (ROOT/"pipeline.log").open("a") as log:
            proc=subprocess.Popen([sys.executable,"-B",__file__,"run"],stdout=log,stderr=subprocess.STDOUT,
                                  start_new_session=True,stdin=subprocess.DEVNULL)
        print(proc.pid)
    else:
        run()
