import json, sys
for line in open(sys.argv[1]):
    r = json.loads(line)
    if r["kind"] == "baseline":
        res = r["result"]
        if "error" in res or res.get("http") not in (None, 200, 303):
            print("BASELINE", r["op"]["action"], r["op"].get("code"), res.get("http"), res.get("note"), (res.get("error") or "")[-300:])
    elif r["kind"] == "scenario":
        print(f"\n== {r['id']} {r['title']} [{r['channel']}/{r['mode']}]")
    elif r["kind"] == "error":
        print("ОШИБКА СЦЕНАРИЯ", r["error"][-700:])
    elif r["kind"] == "step":
        bad = [c for c in r["checks"] if not c["ok"]]
        d = r["result"].get("dialog") or {}
        print(f"  {r['n']} {'✓' if r['passed'] else '✗'} {r['type']}: {str(r['input'])[:58]} | {d.get('decision')} {d.get('reason')}"
              + (f"\n      ✗ {[(c['name'], str(c['detail'])[:90]) for c in bad]}" if bad else ""))
        if "error" in r["result"]:
            print("     ", r["result"]["error"][-500:])
    elif r["kind"] == "summary":
        print("\nИТОГ", r)
