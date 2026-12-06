import json
import sys

tasks = json.loads(open(sys.argv[1]).read())
args = sys.argv[2:]
if args == ["status:pending", "or", "status:waiting", "export"]:
    print("[\n" + ",\n".join(json.dumps(task) for task in tasks if task["status"] in ("pending", "waiting")) + "\n]")
elif len(args) == 3 and args[0] == "rc.json.array=off" and args[2] == "export":
    sys.stderr.write("Configuration override rc.json.array=off\n")
    for task in tasks:
        if task["uuid"] == args[1]:
            print(json.dumps(task))
else:
    sys.stderr.write(f"unexpected arguments {args}\n")
    sys.exit(2)
