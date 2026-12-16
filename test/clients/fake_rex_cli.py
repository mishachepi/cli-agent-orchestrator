"""Stand-in for the `rex` CLI: logs each run, then answers as the environment says.

A plain command answers per FAKE_REX_REPLY, JSON: {"stdout": str, "stderr":
str, "rc": int, "sleep": float, "lines": [str], "raw": hex, "stderr_bytes":
int}; "raw" bytes go to stdout and "stderr_bytes" bytes to stderr before the
"lines", which are printed one by one (an event stream), with "sleep" seconds
after the last one.

`rex do -e <script>` is the API channel: it reads one JSON request per line
and answers per FAKE_REX_CHANNEL, JSON: method -> {"result": ...} or
{"error": "text"} or {"exit": "stderr text"} (the child exits without a reply)
or {"hang": true} (no reply) or {"skew": true} (a reply with another id) or
{"undecodable": true} (the reply CHANNEL_LUA gives a line it cannot decode).
A method not listed echoes its params. With FAKE_REX_CHANNEL_DOWN set, the
child prints it to stderr and exits at once.
"""

import json
import os
import sys
import time


def log(entry):
    with open(os.environ["FAKE_REX_LOG"], "a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\n")


env_keys = sorted(k for k in os.environ if k.startswith(("REX_", "CLAUDE", "CAO_")))
args = sys.argv[1:]

if "do" in args:
    script = args[args.index("-e") + 1] if "-e" in args else ""
    log({"argv": [a for a in args if a != script], "channel": True, "env": env_keys})
    down = os.environ.get("FAKE_REX_CHANNEL_DOWN")
    if down:
        sys.stderr.write(down)
        sys.exit(1)
    answers = json.loads(os.environ.get("FAKE_REX_CHANNEL", "{}"))
    for line in sys.stdin:
        req = json.loads(line)
        log({"request": req})
        answer = answers.get(req["method"], {"result": {"echo": req.get("params")}})
        if "exit" in answer:
            sys.stderr.write(answer["exit"])
            sys.exit(1)
        if answer.get("hang"):
            time.sleep(30)
            continue
        if answer.get("undecodable"):
            print(json.dumps({"error": "rex: undecodable request (code=bad_request)"}), flush=True)
            continue
        reply = {"id": req["id"] + 1000 if answer.get("skew") else req["id"]}
        if "error" in answer:
            reply["error"] = answer["error"]
        else:
            reply["result"] = answer["result"]
        print(json.dumps(reply), flush=True)
    sys.exit(0)

reply = json.loads(os.environ.get("FAKE_REX_REPLY", "{}"))
stdin = "" if sys.stdin is None or sys.stdin.isatty() else sys.stdin.read()
log({"argv": args, "stdin": stdin, "env": env_keys})
sys.stdout.flush()
sys.stdout.buffer.write(bytes.fromhex(reply.get("raw", "")))
sys.stdout.buffer.flush()
sys.stderr.write("x" * reply.get("stderr_bytes", 0))
sys.stderr.flush()
for line in reply.get("lines", []):
    print(line, flush=True)
time.sleep(reply.get("sleep", 0))
sys.stdout.write(reply.get("stdout", ""))
sys.stderr.write(reply.get("stderr", ""))
sys.exit(reply.get("rc", 0))
