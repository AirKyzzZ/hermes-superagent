import fnmatch
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path


def fail(reason: str) -> None:
    sys.stderr.write(f"fake claude: {reason}\n")
    sys.exit(2)


args = sys.argv[1:]
if len(args) < 2 or args[0] != "-p":
    fail(f"expected -p and a prompt first, got {args}")
prompt, options = args[1], args[2:]
if options[:4] != ["--permission-mode", "dontAsk", "--setting-sources", "project"]:
    fail(f"expected --permission-mode dontAsk --setting-sources project, got {options}")
if "--allowedTools" not in options:
    fail("no --allowedTools")
allowed = options[options.index("--allowedTools") + 1 :]
bash_rules = [match.group(1) for rule in allowed if (match := re.fullmatch(r"Bash\((.*)\)", rule))]

brief = re.search(r"Read (/.+?/brief\.md) and ", prompt)
if not brief or not Path(brief.group(1)).is_file():
    fail(f"the prompt names no brief that exists: {prompt}")
workdir = re.search(r" from (/.+?), never ", prompt)
if not workdir or not Path(workdir.group(1)).samefile(os.getcwd()):
    fail(f"the prompt names no workdir matching {os.getcwd()}: {prompt}")
if not (Path.cwd() / ".superagent-identity.json").is_file():
    fail("no identity file in the working directory")
goal = re.search(r"## Goal\n(.+)\n", Path(brief.group(1)).read_text(encoding="utf-8"))
if not goal:
    fail("the brief has no goal")


def run(command: list[str]) -> None:
    text = shlex.join(command)
    if not any(fnmatch.fnmatchcase(text, rule) for rule in bash_rules):
        fail(f"dontAsk denied {text}")
    done = subprocess.run(command, cwd=workdir.group(1), capture_output=True, text=True, check=False)
    print(done.stdout, done.stderr, flush=True)
    if done.returncode != 0:
        fail(f"{text} exited {done.returncode}")


run(["superagent", "report", "--state", "progress", "--summary", "read the brief"])
run(["superagent", "report", "--state", "ready", "--summary", f"done: {goal.group(1)}"])
