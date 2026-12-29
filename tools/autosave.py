#!/usr/bin/env python3
"""Run a bot and keep its data saved on GitHub while it runs (Dec 29 2026, user request).

What it does, so nobody has to cancel and restart runs by hand:
- every SAVE_EVERY seconds (default 30 min) it saves the bot's data folders to main. The save goes
  through a separate git worktree, so the files the bot is writing are never touched while it runs;
- every CHECK_EVERY seconds (default 5 min) it looks at main. If a watched file changed (code, or a
  switch file such as PAUSE_LIVE), it asks the bot to stop (by creating the file .stop_requested),
  waits for it, saves, updates to the new code and starts the bot again with the time that is left;
- if the bot crashes it saves and starts it again;
- at the end of the run time it stops the bot and saves one last time.
The workflow's own save step still runs afterwards as a backup.

usage:
  python3 tools/autosave.py --name tennis-bot --seconds 20400 --save data \
      --watch ':(glob)*.py' --watch PAUSE_LIVE -- python bot.py
The bot gets RUN_SECONDS / REC_SECONDS set to the time left. Set AUTOSAVE=0 to just run the bot.
"""
import argparse
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone

STOP_FILE = ".stop_requested"


def say(*a):
    print(datetime.now(timezone.utc).strftime("%H:%M:%S"), "[autosave]", *a, flush=True)


def run(cmd, cwd=None):
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)


class Saver:
    def __init__(self, name, paths, watch, hook=""):
        self.name, self.paths, self.watch, self.hook = name, paths, watch, hook
        self.ident = ["-c", f"user.name={name}", "-c", "user.email=actions@users.noreply.github.com"]
        self.wt = os.path.join(tempfile.mkdtemp(prefix="autosave-"), "wt")
        self.base = self.git("rev-parse", "HEAD").stdout.strip()   # commit the running code came from
        self.fetch()
        r = self.git("worktree", "add", "--detach", self.wt, "refs/remotes/origin/main")
        if r.returncode:
            raise RuntimeError("worktree: " + r.stderr.strip()[:300])

    def git(self, *a, wt=False):
        return run(["git", *self.ident, *a], cwd=self.wt if wt else None)

    def fetch(self):
        r = self.git("fetch", "-q", "origin", "+refs/heads/main:refs/remotes/origin/main")
        if r.returncode:
            say("fetch failed:", r.stderr.strip()[:200])
        return r.returncode == 0

    def commit_local(self, why):
        """Commit this job's data in the bot's folder (only the index and HEAD change, not the files)."""
        present = [p for p in self.paths if os.path.exists(p)]
        if not present:
            return False
        self.git("add", "-A", "--", *present)
        if self.git("diff", "--cached", "--quiet").returncode == 0:
            return False
        r = self.git("commit", "-q", "-m", f"{self.name} data ({why}, {datetime.now(timezone.utc):%Y-%m-%d %H:%M}Z)")
        if r.returncode:
            say("commit failed:", r.stderr.strip()[:200])
            return False
        return True

    def save(self, why):
        """Save to GitHub. Returns True when main holds everything this job has written."""
        if self.hook:
            try:
                h = subprocess.run(self.hook, shell=True, capture_output=True, text=True, timeout=300)
                if h.returncode:
                    say("hook failed:", (h.stderr or h.stdout).strip()[-200:])
            except Exception as e:  # noqa
                say("hook failed:", repr(e)[:200])
        self.commit_local(why)
        head = self.git("rev-parse", "HEAD").stdout.strip()
        for attempt in range(5):
            if not self.fetch():
                time.sleep(5)
                continue
            if self.git("merge-base", "--is-ancestor", head, "refs/remotes/origin/main").returncode == 0:
                return True                                     # already on main
            self.git("reset", "-q", "--hard", "refs/remotes/origin/main", wt=True)
            m = self.git("merge", "-q", "--no-edit", "-X", "ours", "-m", f"{self.name}: save data ({why})", head, wt=True)
            if m.returncode:
                say("merge failed:", (m.stdout + m.stderr).strip()[:300])
                self.git("merge", "--abort", wt=True)
                return False
            p = self.git("push", "-q", "origin", "HEAD:refs/heads/main", wt=True)
            if p.returncode == 0:
                say("saved", f"({why})")
                return True
            time.sleep(3 + 4 * attempt)                         # someone else pushed first: try again
        say("save failed after retries (the workflow's save step will try again)")
        return False

    def code_changed(self):
        """True when a watched file on main differs from the code this bot started with."""
        if not self.watch or not self.fetch():
            return False
        r = self.git("diff", "--quiet", self.base, "refs/remotes/origin/main", "--", *self.watch)
        return r.returncode == 1

    def update(self):
        """Bring the bot's folder up to main (only while the bot is stopped)."""
        self.commit_local("before update")
        if not self.fetch():
            return False
        m = self.git("merge", "-q", "--no-edit", "-X", "ours", "-m", f"{self.name}: update code", "refs/remotes/origin/main")
        if m.returncode:
            say("update failed, keeping the old code until the next run:", (m.stdout + m.stderr).strip()[:300])
            self.git("merge", "--abort")
            self.base = self.git("rev-parse", "refs/remotes/origin/main").stdout.strip()   # don't loop
            return False
        self.base = self.git("rev-parse", "refs/remotes/origin/main").stdout.strip()
        say("updated to", self.base[:7])
        return True

    def close(self):
        self.git("worktree", "remove", "--force", self.wt)
        shutil.rmtree(os.path.dirname(self.wt), ignore_errors=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--name", default="bot")
    ap.add_argument("--seconds", type=float, required=True, help="total run time")
    ap.add_argument("--save", action="append", default=[], help="data folder or file to save (repeatable)")
    ap.add_argument("--watch", action="append", default=[], help="git pathspec; a change on main restarts the bot")
    ap.add_argument("--save-every", type=float, default=float(os.environ.get("SAVE_EVERY", 1800)))
    ap.add_argument("--check-every", type=float, default=float(os.environ.get("CHECK_EVERY", 300)))
    ap.add_argument("--grace", type=float, default=600, help="seconds the bot gets to stop by itself")
    ap.add_argument("--hook", default="", help="shell command run before each save (e.g. build the app's data)")
    ap.add_argument("cmd", nargs=argparse.REMAINDER)
    a = ap.parse_args()
    cmd = a.cmd[1:] if a.cmd[:1] == ["--"] else a.cmd
    if not cmd:
        sys.exit("no bot command given")
    end = time.time() + a.seconds
    if os.environ.get("AUTOSAVE", "1") == "0":
        os.environ["RUN_SECONDS"] = os.environ["REC_SECONDS"] = str(int(a.seconds))
        sys.exit(subprocess.call(cmd))

    if os.path.exists(STOP_FILE):
        os.remove(STOP_FILE)
    try:
        saver = Saver(a.name, a.save, a.watch, a.hook)
    except Exception as e:  # no git setup: run the bot plainly
        say("autosave off:", e)
        os.environ["RUN_SECONDS"] = os.environ["REC_SECONDS"] = str(int(a.seconds))
        sys.exit(subprocess.call(cmd))

    child = None
    quitting = []

    def on_signal(sig, _frame):          # run cancelled or timed out: pass it on, let the save step finish
        quitting.append(sig)
        if child and child.poll() is None:
            child.send_signal(sig)
    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)

    def start():
        left = int(end - time.time())
        env = dict(os.environ, RUN_SECONDS=str(left), REC_SECONDS=str(left))
        say(f"starting bot ({left // 60} min left) at {saver.base[:7]}")
        return subprocess.Popen(cmd, env=env)

    def stop(p, why):
        if p.poll() is not None:
            return
        say("asking the bot to stop:", why)
        open(STOP_FILE, "w").write(why)
        t = time.time()
        while p.poll() is None and time.time() - t < a.grace and not quitting:
            time.sleep(2)
        if p.poll() is None:
            say("bot did not stop by itself, sending SIGTERM")
            p.terminate()
            try:
                p.wait(30)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()
        if os.path.exists(STOP_FILE):
            os.remove(STOP_FILE)

    child = start()
    last_save = last_check = time.time()
    crashes = 0
    while not quitting:
        time.sleep(2)
        now = time.time()
        if child.poll() is not None:                    # bot ended by itself
            if quitting:
                break
            if end - now < 120:
                break
            crashes += 1
            say(f"bot exited (code {child.returncode}), restart #{crashes}")
            saver.save("after exit")
            if crashes > 30:
                say("too many restarts, giving up")
                break
            time.sleep(min(30 * crashes, 300))
            if saver.code_changed():
                saver.update()
            child = start()
            continue
        if now >= end:
            stop(child, "run time is up")
            break
        if now - last_check >= a.check_every:
            last_check = now
            if end - now > 2 * a.grace and saver.code_changed():   # not in the last minutes
                stop(child, "new code or switch on main")
                if quitting:
                    break
                saver.save("before update")
                saver.update()
                child = start()
                last_save = time.time()
                continue
        if now - last_save >= a.save_every:
            last_save = now
            saver.save("periodic")

    if quitting:
        if child.poll() is None:
            try:
                child.wait(5)
            except subprocess.TimeoutExpired:
                pass
        say("cancelled; the workflow's save step will save the data")
    else:
        saver.save("end of run")
    saver.close()
    sys.exit(0)


if __name__ == "__main__":
    main()
