"""Run the frozen base study within an explicitly granted four-GPU time window."""
import argparse
from dataclasses import dataclass
from datetime import datetime
import fcntl
import os
from pathlib import Path
import signal
import subprocess
import time

from .base_v2_corpus import gpu_devices
from .base_v2_pipeline import child
from .v1_run import freeze, read, write


@dataclass(frozen=True)
class Process:
    pid: int
    start: int
    state: str
    parent: int
    args: tuple


def process(pid):
    path = Path(f"/proc/{pid}")
    try:
        if path.stat().st_uid != os.getuid() or (path / "cwd").resolve() != Path.cwd():
            return None
        stat = (path / "stat").read_text().rsplit(") ", 1)[1].split()
        if stat[0] == "Z":
            return None
        args = tuple((path / "cmdline").read_bytes().decode().rstrip("\0").split("\0"))
        return Process(pid, int(stat[19]), stat[0], int(stat[1]), args)
    except (FileNotFoundError, ProcessLookupError, PermissionError):
        return None


def same_process(ref):
    candidate = process(ref.pid)
    return candidate if candidate and candidate.start == ref.start else None


def send(ref, sig):
    if same_process(ref):
        try:
            os.kill(ref.pid, sig)
        except ProcessLookupError:
            pass


def option(p, key):
    return p.args[p.args.index(key) + 1] if key in p.args else None


def children(parent):
    if not same_process(parent):
        return []
    data = subprocess.run(["ps", "--ppid", str(parent.pid), "-o", "pid="], capture_output=True, text=True)
    return [p for pid in data.stdout.split() if (p := process(int(pid))) and p.parent == parent.pid]


def stop_training(launcher, ranks):
    # Only signal the previously inspected same-user processes for this exact run.
    send(launcher, signal.SIGTERM)
    end = time.monotonic() + 8
    owned = [launcher, *ranks]
    while time.monotonic() < end and any(same_process(p) for p in owned):
        time.sleep(.25)
    for p in owned:
        send(p, signal.SIGKILL)
    end = time.monotonic() + 3
    while time.monotonic() < end and any(same_process(p) for p in owned):
        time.sleep(.25)
    if any(same_process(p) for p in owned):
        raise RuntimeError("A verified training process did not release")


def spawn(command, env, log):
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a", encoding="utf-8") as stream:
        return subprocess.Popen(command, env=env, stdout=stream, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                start_new_session=True)


class Window:
    def __init__(self, args, end):
        self.args, self.out, self.end = args, args.out, end
        self.pause_at, self.hard_at = end - 70, end - 20
        prior = read(self.out / "training-protocol.json")
        main, small_full, base_short, small_short, second_main, _, second_base_short, second_small_short, *_ = prior["arms"]
        front = [main, base_short, small_short, small_full, second_base_short, second_small_short, second_main]
        self.arms = front + [arm for arm in prior["arms"] if arm not in front]
        self.devices = prior["gpus"]
        if len(set(self.devices)) != 4:
            raise ValueError("The frozen study requires four GPUs")
        self.folder = self.out / "windows" / datetime.fromisoformat(args.until).strftime("%Y%m%d-%H%M%S")
        self.folder.mkdir(parents=True, exist_ok=True)
        allowed = sorted(os.sched_getaffinity(0))
        if len(allowed) < 20:
            raise RuntimeError("Insufficient separate CPUs for simultaneous training and evaluation")
        self.train_cpus, self.eval_cpus = allowed[:16], allowed[16:64]
        self.eval_parts = min(12, len(self.eval_cpus) // 4)
        self.active_eval = None
        self.eval_failed = set()
        self.active = None
        self.old = None
        self.ranks = {}
        self.gpu_released_at = None

    def record(self, phase, **extra):
        extra.setdefault("gpus", self.devices)
        active = self.active[0] if self.active else None
        if active:
            extra.setdefault("arm", active)
            extra.setdefault("log", str(self.out / "runs" / active / "train.log"))
        if self.active_eval:
            extra.setdefault("cpu_development_arm", self.active_eval[0])
        row = {"stage": phase, "orchestrator_pid": os.getpid(), "ts": time.time(), "deadline": self.end,
               "gpu_released_at": self.gpu_released_at, **extra}
        write(self.folder / "status.json", row)
        write(self.out / "pipeline-status.json", row)
        print(phase, extra, flush=True)

    def learner_status(self, name):
        path = self.out / "runs" / name / "status.json"
        return read(path) if path.exists() else {}

    def adopt(self):
        status = read(self.out / "pipeline-status.json")
        old = process(status["orchestrator_pid"])
        if (status["stage"] != "training" or old is None or "arena_lab.base_v2_pipeline" not in old.args
                or option(old, "--out") != str(self.out)):
            raise RuntimeError("Expected the original scheduler to be waiting on its existing learner")
        name = status["arm"]
        run = str(self.out / "runs" / name)
        launch = [p for p in children(old) if "torch.distributed.run" in p.args and option(p, "--out") == run]
        if len(launch) != 1 or self.learner_status(name).get("stage") != "training":
            raise RuntimeError("Could not verify one live checkpointed learner")
        ranks = [p for p in children(launch[0]) if "arena_lab.base_v2_train" in p.args and option(p, "--out") == run]
        if len(ranks) != 4:
            raise RuntimeError("Could not verify all four learner ranks")
        # Suspend the old queue only. Its independent torchrun process and four ranks keep running.
        send(old, signal.SIGSTOP)
        for _ in range(20):
            current = same_process(old)
            if current and current.state == "T":
                break
            time.sleep(.05)
        else:
            send(old, signal.SIGCONT)
            raise RuntimeError("Could not suspend the old queue before its next launch")
        self.old = old
        self.active = name, launch[0], None
        self.ranks = {p.pid: p for p in ranks}
        freeze(self.folder / "adoption.json", {"previous_orchestrator": old.pid, "learner_launcher": launch[0].pid,
               "rank_pids": sorted(self.ranks), "arm": name, "checkpoint_before": self.learner_status(name)})

    def retire_original(self):
        if self.old:
            send(self.old, signal.SIGTERM)
            send(self.old, signal.SIGCONT)
            end = time.monotonic() + 1
            while same_process(self.old) and time.monotonic() < end:
                time.sleep(.05)
            send(self.old, signal.SIGKILL)
            self.old = None

    def watch_training(self):
        if not self.active:
            return
        name, launch, job = self.active
        run = str(self.out / "runs" / name)
        for p in children(launch):
            if "arena_lab.base_v2_train" in p.args and option(p, "--out") == run:
                self.ranks[p.pid] = p
        if same_process(launch) or any(same_process(p) for p in self.ranks.values()):
            return
        if job is not None:
            job.wait()
        self.retire_original()
        self.active = None
        self.ranks.clear()
        saved = self.learner_status(name)
        if saved.get("stage") not in ("complete", "paused") or (job is not None and job.returncode):
            raise RuntimeError(f"{name} left training early; see its last saved checkpoint and train.log")
        self.record("arm_complete" if saved["stage"] == "complete" else "arm_paused", arm=name, saved=saved)

    def next_training(self):
        if self.active is not None or time.time() >= self.pause_at - 20:
            return
        next_arm = next((a for a in self.arms if self.learner_status(a[0]).get("stage") != "complete"), None)
        if next_arm is None:
            return
        name, size, games, seed = next_arm
        if self.learner_status(name).get("stage") == "paused" and time.time() >= self.pause_at - 60:
            return
        cards = gpu_devices(",".join(self.devices))
        if any(c["free_mib"] < 5000 for c in cards):
            if not (self.folder / "waiting-for-gpu.json").exists():
                self.record("waiting_for_gpu_memory", arm=name, free_mib=[c["free_mib"] for c in cards])
                write(self.folder / "waiting-for-gpu.json", {"time": time.time()})
            return
        env = dict(os.environ, CUDA_VISIBLE_DEVICES=",".join(c["uuid"] for c in cards), ROYALE_DEVICE="cuda")
        directory = self.out / "runs" / name
        command = ["taskset", "-c", ",".join(map(str, self.train_cpus)),
                   *child("torch.distributed.run", "--standalone", "--nproc_per_node=4", "-m", "arena_lab.base_v2_train",
                          "--corpus", self.out, "--out", directory, "--size", size, "--games", games, "--seed", seed,
                          "--epochs", 6, "--cap-mib", 4400, "--pause-at", self.pause_at)]
        job = spawn(command, env, directory / "train.log")
        for _ in range(40):
            launcher = process(job.pid)
            if launcher and "torch.distributed.run" in launcher.args and option(launcher, "--out") == str(directory):
                break
            if job.poll() is not None:
                raise RuntimeError(f"Could not launch {name}, see train.log")
            time.sleep(.05)
        else:
            job.terminate()
            job.wait()
            raise RuntimeError(f"Could not identify the launcher for {name}")
        self.active = name, launcher, job
        self.record("training", launcher=job.pid)

    def next_cpu_development(self):
        if self.active_eval:
            name, job = self.active_eval
            if job.poll() is None:
                return
            self.active_eval = None
            if job.returncode:
                self.eval_failed.add(name)
            write(self.folder / "cpu-development.json", {"last_arm": name, "exit_code": job.returncode,
                  "time": time.time(), "failed_arms": sorted(self.eval_failed)})
        if time.time() >= self.end:
            return
        eligible = [a[0] for a in self.arms if self.learner_status(a[0]).get("stage") == "complete"]
        for name in ["reference-v1", *eligible]:
            path = self.out / "runs" / name
            if name in self.eval_failed or (path / "development.json").exists():
                continue
            env = dict(os.environ, ROYALE_DEVICE="cpu", CUDA_VISIBLE_DEVICES="")
            command = child("arena_lab.base_v2_pipeline", "dev-cpu", "--out", self.out, "--arm", name,
                            "--parts", self.eval_parts, "--cpu-cores", ",".join(map(str, self.eval_cpus)))
            self.active_eval = name, spawn(command, env, path / "cpu-dev.log")
            self.record("training" if self.active else "cpu_development", cpu_development_arm=name)
            break

    def release(self):
        if self.active:
            name, launcher, job = self.active
            stop_training(launcher, list(self.ranks.values()))
            if job is not None:
                job.wait()
            self.active = None
            self.record("stopped_at_checkpoint", arm=name, saved=self.learner_status(name))
        self.retire_original()
        self.gpu_released_at = time.time()

    def run(self):
        freeze(self.folder / "plan.json", {"deadline": self.args.until, "pause_at_unix": self.pause_at,
               "hard_at_unix": self.hard_at, "gpu_indices": self.devices, "arm_order": self.arms,
               "cpu_development_workers": self.eval_parts, "cpu_development_games_per_arm": 512})
        try:
            if self.args.adopt:
                self.adopt()
                self.record("training", adopted_launcher=self.active[1].pid)
            (self.out / "pipeline.pid").write_text(f"{os.getpid()}\n", encoding="utf-8")
            while time.time() < self.hard_at:
                self.watch_training()
                self.next_training()
                self.next_cpu_development()
                time.sleep(3)
            self.release()
            if self.active_eval:
                self.record("gpus_released_cpu_development_continues")
                name, job = self.active_eval
                code = job.wait()
                if code:
                    self.eval_failed.add(name)
                self.active_eval = None
            self.record("window_complete", failed_development=sorted(self.eval_failed),
                        completed_training=[a[0] for a in self.arms if self.learner_status(a[0]).get("stage") == "complete"])
        finally:
            if not self.gpu_released_at and (self.active or self.old):
                self.release()


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--until", required=True, help="ISO-8601 deadline with a time zone")
    p.add_argument("--adopt", action="store_true", help="retain the original live training ranks")
    args = p.parse_args()
    end = datetime.fromisoformat(args.until)
    if end.tzinfo is None or end.timestamp() < time.time() + 120:
        raise ValueError("A future deadline with explicit time zone is required")
    if args.out.resolve().parent != Path.cwd() / "outputs":
        raise ValueError("The experiment must be under this project's outputs directory")
    with (args.out / ".window.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        window = Window(args, end.timestamp())
        signal.signal(signal.SIGTERM, lambda *_: signal.raise_signal(signal.SIGINT))
        try:
            window.run()
        except (Exception, KeyboardInterrupt) as error:
            if window.gpu_released_at:
                window.record("window_interrupted", error=str(error))
            raise


if __name__ == "__main__":
    main()
