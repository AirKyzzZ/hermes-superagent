import json
import re
import sys

issues = json.loads(open(sys.argv[1]).read())
args = sys.argv[2:]
headers: list[str] = []
for i, arg in enumerate(args):
    if arg == "-H":
        value = args[i + 1]
        headers += open(value[1:]).read().splitlines() if value.startswith("@") else [value]
payload = json.loads(args[args.index("-d") + 1])
if "https://api.linear.app/graphql" not in args or "Authorization: test-key" not in headers:
    sys.stderr.write("curl: (22) The requested URL returned error: 401\n")
    sys.exit(22)
query = payload["query"]
asked = re.fullmatch(r'\{ issue\(id: "([^"]+)"\) \{ state \{ type \} \} \}', query)
if asked:
    found = [issue for issue in issues if issue["id"] == asked.group(1)]
    if found:
        print(json.dumps({"data": {"issue": {"state": found[0]["state"]}}}))
    elif "-f" in args or "-fsS" in args:
        sys.stderr.write("curl: (22) The requested URL returned error: 400\n")
        sys.exit(22)
    else:
        print(json.dumps({"data": None, "errors": [{"message": "Entity not found: Issue"}]}))
elif 'assignedIssues(first: 250, filter: { state: { type: { nin: ["completed", "canceled"] } } })' in query:
    nodes = [issue for issue in issues if issue["state"]["type"] not in ("completed", "canceled")]
    print(json.dumps({"data": {"viewer": {"assignedIssues": {"nodes": nodes}}}}))
else:
    sys.stderr.write(f"unexpected query {query}\n")
    sys.exit(2)
