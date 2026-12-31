"""Demo for the screen recording: start a period close, crash the worker that
is running it (SIGKILL, no cleanup), and show another worker finish it.

usage: python3 scripts/close_crash_demo.py <file with KEY=api-key> <YYYY-MM-01>
Run against `make up`. With Colima the process is killed inside the VM, so
Docker treats it as a crash and restarts the container; otherwise it falls
back to `docker kill`, which Docker treats as a deliberate stop.
"""
import json, subprocess, sys, time, urllib.request

key = open(sys.argv[1]).read().split("=", 1)[1].strip()
month = sys.argv[2]
BASE = "http://localhost:8088/api"

def call(method, path):
    req = urllib.request.Request(BASE + path, method=method, headers={"Authorization": f"Bearer {key}"})
    with urllib.request.urlopen(req) as r:
        return json.load(r)

def sql(q):
    return subprocess.run(["docker", "compose", "exec", "-T", "db", "psql", "-U", "postgres", "-d", "billing",
                           "-Atqc", q], capture_output=True, text=True).stdout.strip()

run = call("POST", f"/v1/periods/{month}/close")
rid = run["id"]
print("close run", rid, run["status"])
t0 = time.time()
while True:
    r = call("GET", f"/v1/close-runs/{rid}")
    if r["status"] == "done" or r["customers_done"] >= 600:
        break
    time.sleep(0.1)
print(f"{time.time()-t0:5.1f}s progress {r['customers_done']}/{r['customers_total']} {r['status']}")
if r["status"] == "done":
    sys.exit("finished before the kill; nothing tested")

who = sql(f"SELECT locked_by FROM jobs WHERE dedupe_key = 'close:{rid}'")
pid = subprocess.run(["docker", "inspect", "-f", "{{.State.Pid}}", f"billing-ledger-{who}-1"],
                     capture_output=True, text=True).stdout.strip()
import shutil
if shutil.which("colima"):
    subprocess.run(["colima", "ssh", "--", "sudo", "kill", "-9", pid], check=True)
else:
    subprocess.run(["docker", "kill", "-s", "KILL", f"billing-ledger-{who}-1"], check=True)
tk = time.time()
print(f">>> crashed {who} (pid {pid}) with SIGKILL at {r['customers_done']}/{r['customers_total']}")
last = None
while True:
    r = call("GET", f"/v1/close-runs/{rid}")
    msg = f"{r['customers_done']}/{r['customers_total']} {r['status']}"
    if msg != last and (r["status"] == "done" or int(time.time() - tk) % 3 == 0):
        print(f"  +{time.time()-tk:5.1f}s {msg}"); last = msg
    if r["status"] == "done":
        break
    if time.time() - tk > 120:
        sys.exit("did not recover within 120s")
    time.sleep(0.5)
print("job:", sql(f"SELECT 'attempts=' || attempts || ' finished_by=' || locked_by FROM jobs WHERE dedupe_key='close:{rid}'"))
print("invoices:", sql(f"SELECT count(*) || ' issued, numbers ' || min(number) || '..' || max(number) || ', distinct ' || count(DISTINCT number) || ', total ' || sum(total) FROM invoices WHERE close_run_id = '{rid}'"))
print("recalculate:", call("POST", f"/v1/close-runs/{rid}/recalculate"))
print(subprocess.run(["docker", "compose", "ps", "--format", "{{.Service}} {{.Status}}", who], capture_output=True, text=True).stdout.strip())
