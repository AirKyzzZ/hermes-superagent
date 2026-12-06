import json
import os
import sys

fixture = json.loads(open(os.environ["FAKE_ICS_FIXTURE"]).read())
args = sys.argv[1:]
config = sys.stdin.read()
if args[0] != "-q" or "--fail" not in args or args[-2:] != ["--config", "-"]:
    sys.stderr.write("expected -q first, --fail and the url on stdin\n")
    sys.exit(2)
if any(fixture["url"] in arg for arg in args) or config != f'url = "{fixture["url"]}"\n':
    sys.stderr.write("expected the url only on stdin\n")
    sys.exit(2)
if args[args.index("--proto") + 1] != fixture.get("proto", "=https"):
    sys.stderr.write("wrong protocols allowed\n")
    sys.exit(2)
if "exit" in fixture:
    sys.stderr.write(fixture.get("stderr", "") + "\n")
    sys.exit(fixture["exit"])
sys.stdout.write(fixture["body"])
