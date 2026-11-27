"""Cloud-only project control plane."""
from __future__ import annotations
import hashlib, json, time
from pathlib import Path

def stable_hash(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

def load_json(path, default):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default

def plan(manifest, ledger=None):
    ledger=ledger or {"tasks":{},"runs":[]}; budget=manifest.get("budget", {"max_model_calls":0,"external_api_usd":0})
    planned=[]; skipped=[]; blocked=[]; calls=sum(int(r.get("model_calls",0)) for r in ledger.get("runs",[]))
    for task in manifest.get("tasks",[]):
        tid=task["task_id"]; fp=stable_hash({"task":task,"version":manifest.get("version",1)}); old=ledger.get("tasks",{}).get(tid,{})
        if old.get("fingerprint")==fp and old.get("status")=="completed": skipped.append({"task_id":tid,"reason":"idempotent_cache_hit"}); continue
        if task.get("approval_state") not in {"approved","test"}: blocked.append({"task_id":tid,"reason":"approval_required"}); continue
        if float(task.get("budget_policy",{}).get("external_api_usd",0))!=0: blocked.append({"task_id":tid,"reason":"paid_api_not_allowed"}); continue
        level=task.get("level","L0")
        if level in {"L1","L2","L3"} and not manifest.get("cloud_executor",{}).get("enabled",False): blocked.append({"task_id":tid,"reason":"cloud_executor_not_configured","level":level}); continue
        planned.append({"task_id":tid,"fingerprint":fp,"level":level,"state":"queued"}); calls += level!="L0"
    if calls>int(budget.get("max_model_calls",0)):
        blocked += [{"task_id":x["task_id"],"reason":"model_budget_exhausted"} for x in planned if x["level"]!="L0"]
        planned=[x for x in planned if x["level"]=="L0"]
    return {"generated_at":time.time(),"planned":planned,"skipped":skipped,"blocked":blocked,"model_calls_reserved":sum(x["level"]!="L0" for x in planned),"cache_hits":len(skipped),"status":"blocked" if blocked and not planned else "ready"}

def main():
    root=Path(__file__).resolve().parent; manifest=load_json(root/"manifest.json",{"version":1,"tasks":[]}); ledger=load_json(root/"ledger.json",{})
    p=plan(manifest,ledger); out={"project":"НЕПОЗНАННОЕ — CODEX","mode":"CLOUD ONLY","source":"github-actions","current_stage":ledger.get("current_stage","infrastructure"),"executor":ledger.get("executor","GitHub-hosted runner"),"progress":{"planned":len(p["planned"]),"cache_hits":p["cache_hits"],"blocked":len(p["blocked"])},"resource_usage":ledger.get("resource_usage",{}),"next_actions":ledger.get("next_actions",[]),"errors":ledger.get("errors",[]),"plan":p}
    (root/"dashboard.json").write_text(json.dumps(out,ensure_ascii=False,indent=2),encoding="utf-8"); print(json.dumps(out,ensure_ascii=False))
if __name__=="__main__": main()
