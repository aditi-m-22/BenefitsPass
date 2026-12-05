"""Software Factory: idea -> triage -> spec & plan -> sandbox build -> verify
-> review & fix loop -> deploy & monitor. Every error is recorded."""
import os, re, json, time, shutil, threading, difflib, urllib.request
from concurrent.futures import ThreadPoolExecutor
from flask import Flask, request, jsonify, send_from_directory, abort, Response
from openai import OpenAI
from playwright.sync_api import sync_playwright

if not os.environ.get("OPENAI_API_KEY"):
    raise SystemExit("OPENAI_API_KEY is not set in this terminal. Run the export line first.")

client = OpenAI()
FAST = os.environ.get("FACTORY_FAST", "gpt-4o-mini")     # triage, spec, review
STRONG = os.environ.get("FACTORY_STRONG", "gpt-4o")      # tests, build, fix
# If a model name errors, check platform.openai.com/docs/models and set the env vars above.
PORT = int(os.environ.get("PORT", "5055"))
BASE = os.path.dirname(os.path.abspath(__file__))
JOBS_DIR = os.path.join(BASE, "jobs")
os.makedirs(JOBS_DIR, exist_ok=True)
ERR_LOG = os.path.join(JOBS_DIR, "errors.log")
MAX_FIX_ATTEMPTS = 3
MAX_REVIEW_ROUNDS = 2

app = Flask(__name__)
jobs, gates = {}, {}
lock = threading.RLock()

# ---------------- prompts ----------------
TRIAGE_PROMPT = (
    "You triage software requests for a factory that builds small single-page web apps (HTML, CSS, "
    "JavaScript, no backend, no internet access, sample data only). Return a JSON object with keys: "
    "feasible (boolean), reason (one plain sentence, only if not feasible), title (max 8 words), "
    "slug (kebab-case, max 4 words), complexity (small|medium|large), summary (one plain sentence), "
    "uses_files (boolean). Set feasible=false ONLY if the request cannot be done even with simulated "
    "data, or is unsafe or harmful. Needing real accounts, real payments or real government systems "
    "means: build a simulated version instead (feasible=true).")

SPEC_PROMPT = (
    "You are a product manager and planner for a small single-page web app (no backend, no external "
    "libraries, no network). Use any reference files the user provided. Return a JSON object with keys: "
    "brief (markdown with: '# title', '## Problem' (Currently A; we need B), '## Solution' (3-5 user "
    "stories: As a X, I should be able to Y so I can Z), '## Design' (3-5 lines), '## Element IDs' (a "
    "table of the EXACT HTML element IDs the app must contain, lowercase-hyphen, max 15)) and plan "
    "(an array of 3-6 short build steps in plain words). If the app shows sample data it must be "
    "clearly fake and labelled 'Simulated data'.")

TESTS_PROMPT = (
    "You write browser tests from a brief. Return a JSON object {\"steps\": [...]} with 4-8 steps. "
    "Allowed steps: {\"action\":\"fill\",\"selector\":\"#id\",\"value\":\"text\"}, "
    "{\"action\":\"click\",\"selector\":\"#id\"}, {\"action\":\"check\",\"selector\":\"#checkbox-id\"}, "
    "{\"action\":\"expect_text\",\"text\":\"short text certain to appear\"}. Only use element IDs from "
    "the brief's Element IDs table. Test the main flow of the app.")

BUILD_PROMPT = (
    "You are a senior frontend engineer. Build the product as ONE self-contained index.html (inline CSS "
    "and JS, no external libraries, fonts or scripts, NO network calls of any kind, state in JS variables "
    "and localStorage wrapped in try/catch, clean modern design). Use EXACTLY the element IDs from the "
    "brief. If the app uses sample data make it clearly fake and show a small 'Simulated data' badge. "
    "Every button must work. Output only one ```html code block.")

FIX_PROMPT = (
    "You fix problems in a single-file web app. Keep every element ID from the brief. No network calls, "
    "no external resources. Return the full corrected file in one ```html block.")

def lens_prompt(name, focus):
    return (f"You are the {name} reviewer of a single-page web app. Focus: {focus} Write in plain, simple "
            "words. Return a JSON object {\"findings\":[{\"severity\":\"high|medium|low\",\"issue\":\"one "
            "plain sentence\",\"fix\":\"short instruction\"}]}. Use severity high ONLY for problems that "
            "must be fixed before shipping (broken features, security holes). Max 5 findings; an empty "
            "list if all is fine.")

LENSES = {
    "sec": lens_prompt("security", "XSS (unsafe innerHTML with user input), eval, external scripts, handling of personal data."),
    "ux": lens_prompt("usability", "clear labels, feedback after actions, empty states, sensible flow, error messages."),
    "ui": lens_prompt("visual design", "layout, spacing, readable text, colour contrast, consistent styling."),
    "code": lens_prompt("code quality", "bugs, dead buttons, wrong logic, state handling, missing element IDs."),
}

# ---------------- helpers ----------------
def jdir(job, *parts):
    return os.path.join(JOBS_DIR, job["id"], *parts)

def save(job):
    for _ in range(3):
        try:
            with lock:
                with open(jdir(job, "state.json"), "w", encoding="utf-8") as f:
                    json.dump(job, f)
            return
        except RuntimeError:
            time.sleep(0.02)
        except Exception:
            return

def say(job, text):
    job["updates"].append({"t": round(time.time() - job["created"], 1), "at": time.time(), "text": text})
    save(job)

def log(job, agent, status, text=""):
    job["log"].append({"t": round(time.time() - job["created"], 1), "agent": agent,
                       "status": status, "text": str(text)[:1200]})
    if len(job["log"]) > 300:
        job["log"] = job["log"][-300:]
    save(job)

def set_stage(job, stage):
    job["stage"] = stage
    save(job)

def slugify(s):
    s = re.sub(r"[^a-z0-9]+", "-", str(s).lower()).strip("-")[:30].strip("-")
    return s or "app"

def parse_json(text):
    try:
        return json.loads(text)
    except Exception:
        m = re.search(r"\{.*\}", text, re.S)
        return json.loads(m.group(0))

def extract_html(text):
    m = re.search(r"```html\n(.*?)```", text, re.S)
    if m: return m.group(1)
    i = text.find("<!DOCTYPE")
    if i == -1: i = text.find("<html")
    return text[i:] if i != -1 else text

def read_app(job):
    with open(jdir(job, "sandbox", "index.html"), encoding="utf-8") as f:
        return f.read()

def write_app(job, html):
    with open(jdir(job, "sandbox", "index.html"), "w", encoding="utf-8") as f:
        f.write(html)
    job["has_app"] = True
    job["app_version"] += 1
    with open(jdir(job, "sandbox", f"index.v{job['app_version']}.html"), "w", encoding="utf-8") as f:
        f.write(html)
    save(job)

def build_ctx(job):
    ctx = job["prompt"]
    d = jdir(job, "inputs")
    if os.path.isdir(d):
        parts = []
        for n in sorted(os.listdir(d)):
            try:
                parts.append(f"--- {n} ---\n{open(os.path.join(d, n), encoding='utf-8').read()[:15000]}\n")
            except Exception:
                pass
        if parts:
            ctx += "\n\nReference files provided by the user:\n" + "".join(parts)
    return ctx

# ---------------- error recording ----------------
def plain_known_error(e):
    s = str(e).lower()
    if "insufficient_quota" in s or "quota" in s: return "Your OpenAI account has no credits left for this key."
    if "401" in s or "incorrect api key" in s or "authentication" in s: return "The OpenAI key was not accepted. It may be wrong or revoked."
    if "model" in s and ("not found" in s or "does not exist" in s or "access" in s): return "The AI model name is not available on your account."
    if "429" in s or "rate limit" in s: return "The AI service is busy and asked the factory to slow down."
    if "decompress" in s or "brotli" in s: return "A software package on this computer is out of date and blocked the AI call."
    if "executable doesn't exist" in s or "playwright install" in s: return "The built-in test browser is not installed on this computer."
    return None

def plain_check_error(d):
    s = str(d).lower()
    if s.startswith("js error") or "console error" in s: return "The app hit a script error while running."
    if "page failed to load" in s: return "The app page would not open."
    if "tried to reach" in s: return "The app tried to reach the internet, which is not allowed inside the sandbox."
    if "blank" in s: return "The page opened but showed nothing."
    if "'action': 'expect_text'" in s: return "A message the test expected to see never appeared on the page."
    if "locator" in s or "timeout" in s: return "A button or field the test needed was missing or did not respond."
    return "One of the automatic checks did not work as expected."

def explain_error(stage, technical):
    try:
        r = client.chat.completions.create(
            model=FAST, temperature=0.2,
            messages=[{"role": "system", "content":
                       "Explain a software error in ONE short sentence of simple everyday words for a "
                       "non-technical person. Say what went wrong, not how to fix it. No jargon or code."},
                      {"role": "user", "content": f"Stage: {stage}\nError: {str(technical)[:500]}"}])
        return r.choices[0].message.content.strip()
    except Exception:
        return "Something went wrong at this step. See the technical note below."

def record_error(job, stage, technical, plain=None, status="fixing"):
    plain = plain or plain_known_error(technical) or explain_error(stage, technical)
    with lock:
        entry = {"id": len(job["errors"]) + 1, "at": time.time(), "t": round(time.time() - job["created"], 1),
                 "stage": stage, "plain": plain, "technical": str(technical)[:300], "status": status}
        job["errors"].append(entry)
        job["stats"]["errors_found"] += 1
        try:
            with open(ERR_LOG, "a", encoding="utf-8") as f:
                f.write(json.dumps({**entry, "job": job["id"]}) + "\n")
        except Exception:
            pass
    log(job, "errors", "failed", f"[{stage}] {plain}")
    return entry

def resolve(job, entries, status):
    with lock:
        for e in entries:
            if e["status"] == "fixing":
                e["status"] = status
                if status == "fixed":
                    job["stats"]["errors_fixed"] += 1
    save(job)

# ---------------- AI call ----------------
def ask(job, agent, system, user, model=None, json_mode=False):
    log(job, agent, "running")
    api_errs, r = [], None
    for _ in range(4):
        try:
            kw = {"response_format": {"type": "json_object"}} if json_mode else {}
            r = client.chat.completions.create(
                model=model or FAST, temperature=0.3,
                messages=[{"role": "system", "content": system}, {"role": "user", "content": user}], **kw)
            break
        except Exception as e:
            api_errs.append(record_error(job, f"{agent} (AI service)", str(e)))
            time.sleep(8)
    if r is None:
        resolve(job, api_errs, "not fixed")
        raise RuntimeError("The AI service kept failing.")
    resolve(job, api_errs, "fixed")
    with lock:
        job["stats"]["ai_calls"] += 1
        try: job["stats"]["tokens"] += r.usage.total_tokens
        except Exception: pass
    out = r.choices[0].message.content
    log(job, agent, "done", out)
    return out

# ---------------- human gate ----------------
def wait_human(job, kind, reason):
    ev = gates[job["id"]]
    ev.clear()
    job["human"] = {"kind": kind, "reason": reason}
    job["status"] = "needs_human"
    save(job)
    say(job, "I need you: " + reason)
    ev.wait()
    d = job.pop("decision", {"action": "approve", "note": ""})
    job["human"] = None
    job["status"] = "running"
    say(job, "Approved. Continuing." if d["action"] == "approve" else "Got your changes: " + d["note"])
    return d

# ---------------- stage 1: triage ----------------
def triage(job, ctx):
    set_stage(job, "triage")
    say(job, "Reading your request to decide whether the factory can build it.")
    for _ in range(3):
        t = parse_json(ask(job, "triage-agent", TRIAGE_PROMPT, ctx, json_mode=True))
        job["triage"] = t
        job["title"] = str(t.get("title") or job["title"])[:80]
        job["slug"] = slugify(t.get("slug") or job["title"])
        job["branch"] = f"factory/{job['id']}-{job['slug']}"
        save(job)
        if t.get("feasible", True):
            say(job, f"Request understood. {t.get('summary', '')} Size: {t.get('complexity', 'small')}.")
            return ctx
        reason = str(t.get("reason") or "This may not be buildable as a simple web app.")
        say(job, "I have a concern about this request: " + reason)
        d = wait_human(job, "blocked", reason + " Approve to build anyway, or tell me what to change.")
        if d["action"] == "approve":
            return ctx
        ctx += "\n\nUser clarification: " + d["note"]
    return ctx

# ---------------- stage 2: spec & plan ----------------
def make_spec(job, ctx, feedback):
    set_stage(job, "spec")
    say(job, "Updating the brief with your changes." if feedback else "Writing the brief and planning the build.")
    user = ctx
    if feedback:
        user += f"\n\nPrevious brief:\n{job['spec']}\n\nThe user asked for these changes:\n{feedback}\nRevise the brief and plan."
    s = parse_json(ask(job, "spec-writer", SPEC_PROMPT, user, model=FAST, json_mode=True))
    job["spec"] = str(s.get("brief", ""))
    job["plan"] = [str(x) for x in (s.get("plan") or [])][:8]
    save(job)
    say(job, f"Brief ready with {len(job['plan'])} build steps. Now writing the automatic tests.")
    errs, steps = [], None
    for _ in range(3):
        raw = ask(job, "test-writer", TESTS_PROMPT, job["spec"], model=STRONG, json_mode=True)
        try:
            data = parse_json(raw)
            cand = data.get("steps") if isinstance(data, dict) else data
            cand = [s for s in cand if isinstance(s, dict) and s.get("action") in ("fill", "click", "check", "expect_text")]
            if not cand: raise ValueError("no usable steps")
            steps = cand
            break
        except Exception as e:
            errs.append(record_error(job, "Spec & Plan", f"Test plan unreadable: {e}",
                plain="The test writer gave back a test plan I could not read, so I asked again."))
    if steps is None:
        resolve(job, errs, "not fixed")
        raise RuntimeError("Could not write the tests.")
    resolve(job, errs, "fixed")
    job["tests"] = steps
    save(job)
    say(job, f"{len(steps)} automatic test steps written.")

# ---------------- stage 3: sandbox build ----------------
def build(job, ctx):
    set_stage(job, "build")
    say(job, "Building the app in its own sandbox folder, with no internet access.")
    reply = ask(job, "builder", BUILD_PROMPT,
                ctx + "\n\nBrief:\n" + job["spec"] + "\n\nBuild plan:\n" + "\n".join(job["plan"]) +
                "\n\nTests the app must pass:\n" + json.dumps(job["tests"]), model=STRONG)
    html = extract_html(reply)
    if job["options"].get("demo_break"):
        clicks = [s for s in job["tests"] if s.get("action") == "click" and str(s.get("selector", "")).startswith("#")]
        if clicks:
            bad = clicks[0]["selector"][1:]
            html = html.replace(f'id="{bad}"', f'id="{bad}-broken"', 1)
            log(job, "saboteur", "done", f"Deliberately broke element #{bad}")
            say(job, "Demo mode: I deliberately broke one button to show the self-repair.")
    write_app(job, html)
    say(job, "First version written. Moving to automatic testing.")

# ---------------- stage 4: automated verification ----------------
def run_checks(job):
    steps = job["tests"]
    path = jdir(job, "sandbox", "index.html")
    page_errs, blocked, step_errs = [], [], []
    blank = False
    with sync_playwright() as pw:
        b = pw.chromium.launch()
        ctx = b.new_context(viewport={"width": 1280, "height": 800})
        def handle(route):
            u = route.request.url
            if u.startswith(("file:", "data:", "blob:", "about:")):
                route.continue_()
            else:
                blocked.append(u[:120])
                route.abort()
        ctx.route("**/*", handle)
        pg = ctx.new_page()
        pg.set_default_timeout(3000)
        pg.on("pageerror", lambda e: page_errs.append(f"JS error: {e}"))
        pg.on("console", lambda m: page_errs.append(f"Console error: {m.text}")
              if m.type == "error" and "Failed to load resource" not in m.text else None)
        try:
            pg.goto("file://" + os.path.abspath(path))
            pg.wait_for_timeout(500)
        except Exception as e:
            page_errs.append(f"Page failed to load: {str(e)[:200]}")
        for i, s in enumerate(steps, 1):
            try:
                a = s["action"]
                if a == "fill": pg.fill(s["selector"], s["value"])
                elif a == "click": pg.click(s["selector"])
                elif a == "check": pg.check(s["selector"])
                elif a == "expect_text":
                    pg.wait_for_function("t => document.body.innerText.includes(t)", arg=s["text"])
            except Exception as e:
                step_errs.append(f"Step {i} {s} failed: {str(e)[:160]}")
        try:
            blank = len(pg.inner_text("body").strip()) < 20
        except Exception:
            blank = True
        try:
            pg.screenshot(path=jdir(job, "sandbox", "screenshot.png"))
        except Exception:
            pass
        b.close()
    ok_steps = len(steps) - len(step_errs)
    return [
        {"name": "Page opens and runs without script errors", "ok": not page_errs, "detail": "; ".join(page_errs[:3])},
        {"name": "No outside network calls (sandbox)", "ok": not blocked, "detail": "Tried to reach: " + ", ".join(blocked[:3]) if blocked else ""},
        {"name": "Page shows content", "ok": not blank, "detail": "Page was blank" if blank else ""},
        {"name": f"Spec tests ({max(ok_steps,0)}/{len(steps)} steps)", "ok": not step_errs, "detail": "; ".join(step_errs[:4])},
    ]

def fix(job, problems):
    html = read_app(job)
    reply = ask(job, "fixer", FIX_PROMPT,
                f"Brief:\n{job['spec']}\n\nCode:\n{html}\n\nProblems to fix:\n{problems}", model=STRONG)
    new = extract_html(reply)
    if "<" in new and "html" in new.lower():
        write_app(job, new)
    else:
        say(job, "The fixer's answer was not usable, so I kept the previous version.")

def verify_with_fixes(job):
    set_stage(job, "verify")
    say(job, "Testing the app in a real browser with no internet access.")
    open_errs = []
    for attempt in range(1, MAX_FIX_ATTEMPTS + 2):
        checks = run_checks(job)
        passed = all(c["ok"] for c in checks)
        job["verify"]["rounds"].append({"attempt": len(job["verify"]["rounds"]) + 1, "checks": checks, "passed": passed})
        save(job)
        bad = [c for c in checks if not c["ok"]]
        if not bad:
            resolve(job, open_errs, "fixed")
            say(job, "All automatic checks passed.")
            return True
        say(job, f"{len(bad)} check(s) failed: " + "; ".join(plain_check_error(c["detail"] or c["name"]) for c in bad))
        for c in bad:
            open_errs.append(record_error(job, "Verification", f"{c['name']}: {c['detail']}",
                                          plain=plain_check_error(c["detail"] or c["name"])))
        if attempt > MAX_FIX_ATTEMPTS:
            break
        job["stats"]["fix_attempts"] += 1
        say(job, f"Asking the fixer to repair it (attempt {attempt} of {MAX_FIX_ATTEMPTS}).")
        fix(job, "\n".join(f"- {c['name']}: {c['detail']}" for c in bad))
    resolve(job, open_errs, "not fixed")
    return False

# ---------------- stage 5: review & fix loop ----------------
def review_all(job, rnd):
    set_stage(job, "review")
    say(job, f"Review round {rnd}: security, usability, design and code reviewers are reading the app.")
    html = read_app(job)
    def one(k):
        try:
            r = parse_json(ask(job, f"review-{k}", LENSES[k], html, json_mode=True))
        except Exception:
            r = {"findings": []}
        fs = [f for f in (r.get("findings") or []) if isinstance(f, dict)][:5]
        high = [f for f in fs if str(f.get("severity", "")).lower() == "high"]
        return k, {"verdict": "fail" if high else "pass", "findings": fs}
    with ThreadPoolExecutor(4) as ex:
        results = dict(ex.map(one, list(LENSES)))
    job["review"]["rounds"].append({"round": rnd, "results": results})
    save(job)
    return results

def review_fix_loop(job):
    open_errs = []
    for rnd in range(1, MAX_REVIEW_ROUNDS + 1):
        res = review_all(job, rnd)
        failing = {k: v for k, v in res.items() if v["verdict"] == "fail"}
        if not failing:
            resolve(job, open_errs, "fixed")
            say(job, "All four reviewers approved the app.")
            return None
        is_high = lambda f: str(f.get("severity", "")).lower() == "high"
        n = sum(len([f for f in v["findings"] if is_high(f)]) for v in failing.values())
        say(job, f"Reviewers found {n} serious problem(s) ({', '.join(failing)}).")
        for k, v in failing.items():
            for f in v["findings"]:
                if is_high(f):
                    open_errs.append(record_error(job, f"Review ({k})", f"{k}: {f.get('issue','')}",
                                                  plain=str(f.get("issue") or "A reviewer found a serious problem.")))
        if rnd == MAX_REVIEW_ROUNDS:
            break
        say(job, "Fixing what the reviewers found, then re-testing.")
        problems = "\n".join(f"- [{k}] ({f.get('severity')}) {f.get('issue')} Fix: {f.get('fix','')}"
                             for k, v in failing.items() for f in v["findings"]
                             if str(f.get("severity", "")).lower() in ("high", "medium"))
        fix(job, problems)
        if not verify_with_fixes(job):
            resolve(job, open_errs, "not fixed")
            return "The tests broke while fixing review problems. Your call: ship it as is, or ask for changes."
    resolve(job, open_errs, "not fixed")
    return "Reviewers still flag serious problems after 2 rounds. Your call: ship it anyway, or ask for changes."

# ---------------- stage 6: deploy & monitor ----------------
def http_check(url):
    try:
        with urllib.request.urlopen(url, timeout=5) as r:
            body = r.read(200000).decode("utf-8", "ignore").lower()
            if r.status == 200 and ("<html" in body or "<!doctype" in body):
                return True, "OK"
            return False, f"Unexpected response ({r.status})"
    except Exception as e:
        return False, str(e)[:150]

def monitor(job):
    job["monitor"] = {"status": "watching", "checks": []}
    open_errs = []
    for i in range(30):
        ok, detail = http_check(f"http://127.0.0.1:{PORT}/live/{job['id']}")
        m = job["monitor"]
        m["checks"] = (m["checks"] + [{"at": time.time(), "ok": ok, "detail": detail}])[-20:]
        if not ok:
            m["status"] = "unhealthy"
            open_errs.append(record_error(job, "Monitoring", detail,
                             plain="The live app did not answer a routine health check."))
            say(job, "The live app missed a health check. See Errors Encountered.")
        else:
            if open_errs:
                resolve(job, open_errs, "fixed")
                open_errs = []
                say(job, "The live app is healthy again.")
            elif i == 0:
                say(job, "First health check passed. I'll keep watching the live app.")
            m["status"] = "healthy"
        save(job)
        time.sleep(15 if i < 6 else 60)

def deploy(job):
    set_stage(job, "deploy")
    say(job, "Publishing the app to its live address.")
    os.makedirs(jdir(job, "live"), exist_ok=True)
    shutil.copy(jdir(job, "sandbox", "index.html"), jdir(job, "live", "index.html"))
    job["deploy"] = {"url": f"/live/{job['id']}", "at": time.time()}
    save(job)
    url = f"http://127.0.0.1:{PORT}/live/{job['id']}"
    ok, detail = http_check(url)
    if not ok:
        e = record_error(job, "Deploy", detail, plain="The published app did not answer when the factory checked it.")
        time.sleep(1)
        ok, detail = http_check(url)
        resolve(job, [e], "fixed" if ok else "not fixed")
    say(job, f"The app is live at {job['deploy']['url']}. Now watching it for problems.")
    set_stage(job, "live")
    threading.Thread(target=monitor, args=(job,), daemon=True).start()

# ---------------- the whole job ----------------
def reset_outputs(job):
    job["verify"] = {"rounds": []}
    job["review"] = {"rounds": []}

def run_job(job, ctx):
    try:
        job["status"] = "running"
        ctx = triage(job, ctx)
        feedback = ""
        while True:
            reset_outputs(job)
            make_spec(job, ctx, feedback)
            if job["options"].get("approve_plan"):
                d = wait_human(job, "plan", "The plan is ready. Check the brief and tests, then approve or ask for changes.")
                if d["action"] == "rework":
                    feedback = (feedback + "\n" + d["note"]).strip()
                    continue
            build(job, ctx)
            if not verify_with_fixes(job):
                reason = "The automatic tests still fail after 3 repair attempts. Your call: ship it as is, or ask for changes."
            else:
                reason = review_fix_loop(job)
            if reason:
                d = wait_human(job, "ship", reason)
                if d["action"] == "rework":
                    feedback = (feedback + "\n" + d["note"]).strip()
                    continue
            deploy(job)
            break
        job["status"] = "done"
        say(job, "Finished. The app is live and being monitored.")
    except Exception as e:
        plain = plain_known_error(e) or explain_error("Factory", e)
        record_error(job, "Factory", str(e), plain=plain)
        job["status"] = "failed"
        job["human"] = {"kind": "failed", "reason": "The factory stopped: " + plain}
        say(job, "The factory stopped: " + plain)
    job["finished"] = time.time()
    save(job)

# ---------------- web server ----------------
def new_job(jid, prompt, files, options):
    return {"id": jid, "slug": "new-job", "branch": f"factory/{jid}-new-job", "title": prompt[:60],
            "prompt": prompt, "files": [f["name"] for f in files], "options": options,
            "stage": "triage", "status": "running", "created": time.time(), "finished": None,
            "triage": {}, "spec": "", "plan": [], "tests": [], "updates": [], "log": [], "errors": [],
            "verify": {"rounds": []}, "review": {"rounds": []}, "human": None, "deploy": None,
            "monitor": {"status": "idle", "checks": []}, "has_app": False, "app_version": 0, "beacons": 0,
            "stats": {"ai_calls": 0, "tokens": 0, "fix_attempts": 0, "errors_found": 0, "errors_fixed": 0}}

def card(j):
    mon = j.get("monitor") or {}
    errs = list(j["errors"])
    return {"id": j["id"], "slug": j["slug"], "branch": j["branch"], "title": j["title"],
            "prompt": j["prompt"][:140], "stage": j["stage"], "status": j["status"],
            "now": j["updates"][-1]["text"] if j["updates"] else "",
            "reviews": [{"round": r["round"], **{k: v["verdict"] for k, v in r["results"].items()}}
                        for r in list(j["review"]["rounds"])],
            "errors": len(errs), "open_errors": len([e for e in errs if e["status"] in ("fixing", "not fixed", "open")]),
            "human": j["human"], "monitor": mon.get("status"), "checks": len(mon.get("checks", [])),
            "created": j["created"], "deployed": bool(j["deploy"])}

@app.get("/")
def home():
    return send_from_directory(BASE, "dashboard.html")

@app.get("/api/config")
def config():
    return jsonify({"fast": FAST, "strong": STRONG})

@app.get("/api/jobs")
def list_jobs():
    for _ in range(3):
        try:
            return jsonify([card(j) for j in sorted(jobs.values(), key=lambda x: x["created"])])
        except RuntimeError:
            time.sleep(0.05)
    abort(503)

@app.get("/api/jobs/<jid>")
def get_job(jid):
    j = jobs.get(jid)
    if not j: abort(404)
    for _ in range(3):
        try:
            return jsonify(json.loads(json.dumps(j)))
        except RuntimeError:
            time.sleep(0.05)
    abort(503)

@app.get("/api/errors")
def all_errors():
    out = []
    for j in list(jobs.values()):
        for e in list(j["errors"]):
            out.append({**e, "job": j["id"], "slug": j["slug"]})
    out.sort(key=lambda e: -e["at"])
    return jsonify(out)

@app.get("/api/updates")
def all_updates():
    out = []
    for j in list(jobs.values()):
        for u in list(j["updates"]):
            out.append({**u, "job": j["id"], "slug": j["slug"]})
    out.sort(key=lambda u: -u["at"])
    return jsonify(out[:120])

@app.post("/api/jobs")
def create_job():
    data = request.get_json(force=True) or {}
    prompt = (data.get("prompt") or "").strip()
    if not prompt:
        return jsonify({"error": "Please describe the software you want."}), 400
    files = [{"name": re.sub(r"[^\w.\-]", "_", str(f.get("name", "file")))[:80],
              "content": str(f.get("content", ""))[:15000]} for f in (data.get("files") or [])[:5]]
    opts = {"approve_plan": bool(data.get("approve_plan", True)), "demo_break": bool(data.get("demo_break", False))}
    with lock:
        nums = [int(k) for k in jobs if k.isdigit()]
        jid = "%03d" % ((max(nums) + 1) if nums else 1)
        job = new_job(jid, prompt, files, opts)
        jobs[jid] = job
        gates[jid] = threading.Event()
    os.makedirs(jdir(job, "sandbox"), exist_ok=True)
    os.makedirs(jdir(job, "inputs"), exist_ok=True)
    for f in files:
        with open(jdir(job, "inputs", f["name"]), "w", encoding="utf-8") as fh:
            fh.write(f["content"])
    say(job, "Job received. The factory is starting.")
    threading.Thread(target=run_job, args=(job, build_ctx(job)), daemon=True).start()
    return jsonify({"id": jid})

@app.post("/api/jobs/<jid>/decision")
def decision(jid):
    j = jobs.get(jid)
    if not j or j["status"] != "needs_human" or (j.get("human") or {}).get("kind") == "failed":
        return jsonify({"error": "Nothing to decide on this job right now."}), 400
    data = request.get_json(force=True) or {}
    action, note = data.get("action"), (data.get("note") or "").strip()
    if action not in ("approve", "rework"):
        return jsonify({"error": "Unknown action."}), 400
    if action == "rework" and not note:
        return jsonify({"error": "Please say what to change."}), 400
    j["decision"] = {"action": action, "note": note}
    gates[jid].set()
    return jsonify({"ok": True})

@app.post("/api/jobs/<jid>/rerun")
def rerun(jid):
    j = jobs.get(jid)
    if not j or j["status"] not in ("failed", "interrupted"):
        return jsonify({"error": "This job cannot be re-run."}), 400
    j["status"], j["human"], j["stage"] = "running", None, "triage"
    reset_outputs(j)
    gates[jid] = threading.Event()
    say(j, "Re-running this job from the start.")
    threading.Thread(target=run_job, args=(j, build_ctx(j)), daemon=True).start()
    return jsonify({"ok": True})

@app.get("/api/jobs/<jid>/diff")
def diff(jid):
    j = jobs.get(jid)
    if not j or j["app_version"] < 2:
        return jsonify({"diff": "", "versions": j["app_version"] if j else 0})
    def rd(n):
        return open(jdir(j, "sandbox", f"index.v{n}.html"), encoding="utf-8").read().splitlines()
    lines = difflib.unified_diff(rd(1), rd(j["app_version"]), "first build", "after fixes", lineterm="", n=2)
    return jsonify({"diff": "\n".join(lines)[:20000], "versions": j["app_version"]})

@app.get("/sandbox/<jid>")
def sandbox(jid):
    if jid not in jobs: abort(404)
    return send_from_directory(jdir(jobs[jid], "sandbox"), "index.html", max_age=0)

@app.get("/files/<jid>/<name>")
def files(jid, name):
    if jid not in jobs: abort(404)
    return send_from_directory(jdir(jobs[jid], "sandbox"), name, max_age=0)

@app.get("/live/<jid>")
def live(jid):
    j = jobs.get(jid)
    if not j or not j.get("deploy"): abort(404)
    html = open(jdir(j, "live", "index.html"), encoding="utf-8").read()
    beacon = ("<script>window.addEventListener('error',function(e){try{fetch('/api/beacon/__JID__',"
              "{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify("
              "{msg:String(e.message||e.error)})})}catch(_){}});</script>").replace("__JID__", jid)
    html = html.replace("</body>", beacon + "</body>", 1) if "</body>" in html else html + beacon
    return Response(html, mimetype="text/html")

@app.post("/api/beacon/<jid>")
def beacon(jid):
    j = jobs.get(jid)
    if not j or not j.get("deploy") or j.get("beacons", 0) >= 20:
        return ("", 204)
    msg = str((request.get_json(silent=True) or {}).get("msg", "unknown error"))[:200]
    j["beacons"] += 1
    record_error(j, "Live app", msg, plain="A visitor's browser hit an error while using the live app.", status="open")
    say(j, "A visitor hit an error in the live app. See Errors Encountered.")
    return ("", 204)

for _id in sorted(os.listdir(JOBS_DIR)):
    _f = os.path.join(JOBS_DIR, _id, "state.json")
    if os.path.exists(_f):
        try:
            _j = json.load(open(_f, encoding="utf-8"))
            if _j["status"] in ("running", "needs_human"):
                _j["status"] = "interrupted"
                _j["human"] = {"kind": "failed", "reason": "The factory was restarted while this job was running."}
            jobs[_id] = _j
            gates[_id] = threading.Event()
        except Exception:
            pass

if __name__ == "__main__":
    print(f"\nSoftware Factory running. Open http://localhost:{PORT} in your browser.\n")
    app.run(host="127.0.0.1", port=PORT, debug=False, threaded=True)