import os, re, json, time
from openai import OpenAI
from playwright.sync_api import sync_playwright

client = OpenAI()                      # reads OPENAI_API_KEY from your terminal
MODEL_FAST = "gpt-4o-mini"             # planning, review, error explanations
MODEL_STRONG = "gpt-4o"                # tests, code writing, fixing
# If a model name errors, check platform.openai.com/docs/models and swap it.

SABOTAGE = os.environ.get("SABOTAGE") == "1"   # demo mode: breaks the first build on purpose

IDEA = ("BenefitsPass: a consent-based identity and eligibility verification web app inspired by "
        "YC's 'Plaid for Government Benefits'. A user clicks 'Connect' on 4 simulated sources "
        "(bank, tax record, ID, utility bill), each loading fake sample data, producing a reusable "
        "verified pass with claims like income band, address, and household size. The user then "
        "applies to a housing program and a medical-aid program; each application form is "
        "auto-filled with only the claims that program needs, with a consent checkbox. "
        "A consent log lists every share and has a revoke button. "
        "All data is fake and clearly labeled simulated.")

os.makedirs("out", exist_ok=True)
open("out/log.jsonl", "w").close()
START = time.time()
stats = {"llm_calls": 0, "fix_attempts": 0, "tests_total": 0, "tests_failed_first_run": 0,
         "errors_encountered": 0, "errors_fixed": 0}
errors_log = []

def save_errors():
    with open("out/errors.json", "w", encoding="utf-8") as f:
        json.dump(errors_log, f, indent=2)
save_errors()

def log(agent, status, text=""):
    print(f"\n===== {agent.upper()} [{status}] =====\n{text[:500]}")
    with open("out/log.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps({"t": round(time.time() - START, 1), "agent": agent,
                            "status": status, "text": text[:3000]}) + "\n")

def explain_error(stage, technical):
    try:
        r = client.chat.completions.create(
            model=MODEL_FAST, temperature=0.2,
            messages=[{"role": "system", "content":
                       "Explain a software error in ONE short sentence of simple everyday words "
                       "for a non-technical person. Say what went wrong, not how to fix it. "
                       "No jargon, no code, no element IDs."},
                      {"role": "user", "content": f"Stage: {stage}\nError: {technical[:500]}"}])
        return r.choices[0].message.content.strip()
    except Exception:
        return "Something went wrong at this step. See the technical note below."

def record_error(stage, technical, plain=None):
    entry = {"id": len(errors_log) + 1, "t": round(time.time() - START, 1), "stage": stage,
             "plain": plain or explain_error(stage, technical),
             "technical": technical[:300], "status": "fixing"}
    errors_log.append(entry)
    stats["errors_encountered"] += 1
    save_errors()
    log("errors", "failed", f"[{stage}] {entry['plain']}")
    return entry

def resolve(entries, status):
    for e in entries:
        if e["status"] == "fixing":
            e["status"] = status
            if status == "fixed":
                stats["errors_fixed"] += 1
    save_errors()

def ask(agent, system, user, model=None):
    log(agent, "running")
    api_errs = []
    for _ in range(4):
        try:
            r = client.chat.completions.create(
                model=model or MODEL_FAST, temperature=0.3,
                messages=[{"role": "system", "content": system},
                          {"role": "user", "content": user}])
            break
        except Exception as e:
            print("API error, retrying in 15s:", e)
            api_errs.append(record_error(
                f"{agent} agent (AI service)", str(e),
                plain="The AI service did not answer. It may be busy, out of credits, or the model name is wrong. The factory waited and tried again."))
            time.sleep(15)
    else:
        resolve(api_errs, "not fixed")
        raise SystemExit("OpenAI API kept failing. Check your key, credits, and model name.")
    resolve(api_errs, "fixed")
    out = r.choices[0].message.content
    stats["llm_calls"] += 1
    log(agent, "done", out)
    return out

def extract_html(text):
    m = re.search(r"```html\n(.*?)```", text, re.S)
    if m: return m.group(1)
    i = text.find("<!DOCTYPE")
    if i == -1: i = text.find("<html")
    return text[i:] if i != -1 else text

def extract_json(text):
    m = re.search(r"\[.*\]", text, re.S)
    return json.loads(m.group(0))

def run_tests(path, steps):
    errors = []
    with sync_playwright() as p:
        b = p.chromium.launch()
        pg = b.new_context().new_page()
        pg.set_default_timeout(3000)
        pg.on("pageerror", lambda e: errors.append(f"JS error: {e}"))
        try:
            pg.goto("file://" + os.path.abspath(path))
            pg.wait_for_timeout(500)
        except Exception as e:
            errors.append(f"Page failed to load: {str(e)[:200]}")
        for i, s in enumerate(steps, 1):
            try:
                a = s["action"]
                if a == "fill":
                    pg.fill(s["selector"], s["value"])
                elif a == "click":
                    pg.click(s["selector"])
                elif a == "check":
                    pg.check(s["selector"])
                elif a == "expect_text":
                    pg.wait_for_function(
                        "t => document.body.innerText.includes(t)", arg=s["text"])
                else:
                    errors.append(f"Step {i}: unknown action {a}")
            except Exception as e:
                errors.append(f"Step {i} {s} failed: {str(e)[:200]}")
        pg.screenshot(path="out/screenshot.png")
        b.close()
    return errors

# ---------- STAGE 1: SPECIFICATION ----------
spec = ask("pm",
    "You are a product manager. Write a short PRD for a tiny single-page web app: "
    "target user, 5 user stories, and a table of EXACT HTML element IDs the app must contain "
    "(Connect buttons for each source, claim display areas, application buttons, consent "
    "checkboxes, submit buttons, consent log container, revoke buttons). "
    "Use simple lowercase-hyphen IDs. Keep scope very small: max 15 IDs. "
    "All data is fake and the app must show a 'Simulated data' badge.",
    IDEA)
open("out/prd.md", "w", encoding="utf-8").write(spec)

# ---------- STAGE 2: SPEC -> EXECUTABLE TESTS ----------
steps = None
json_errs = []
for _ in range(3):
    tests_raw = ask("qa-writer",
        "You write browser tests from a PRD. Output ONLY a JSON array of 5-8 steps. "
        "Allowed steps: {\"action\":\"fill\",\"selector\":\"#id\",\"value\":\"text\"}, "
        "{\"action\":\"click\",\"selector\":\"#id\"}, "
        "{\"action\":\"check\",\"selector\":\"#checkbox-id\"}, "
        "{\"action\":\"expect_text\",\"text\":\"text that must appear on the page\"}. "
        "Only use element IDs listed in the PRD. Test the main flow: connect a source, see a "
        "claim appear, apply to a program, consent, submit, see it in the consent log. "
        "expect_text must be short text likely to appear (e.g. 'Simulated data'). "
        "No explanation, only the JSON array.",
        spec, model=MODEL_STRONG)
    try:
        steps = extract_json(tests_raw)
        break
    except Exception as e:
        print("Could not parse tests JSON, retrying...", e)
        json_errs.append(record_error(
            "Writing tests", f"Test plan was not valid JSON: {e}",
            plain="The test writer gave back a test plan the factory could not read, so it asked the writer again."))
if steps is None:
    resolve(json_errs, "not fixed")
    raise SystemExit("Test writer failed to produce valid JSON. Just run again.")
resolve(json_errs, "fixed")
stats["tests_total"] = len(steps)
json.dump(steps, open("out/tests.json", "w"), indent=2)

# ---------- STAGE 3: CODE GENERATION ----------
reply = ask("builder",
    "You are a senior frontend engineer. Build the product as ONE self-contained index.html "
    "(inline CSS and JS, no external libraries, state in JS variables and localStorage, "
    "clean modern design with a trustworthy blue/white look). Use EXACTLY the element IDs from "
    "the PRD. Include one hardcoded fake persona (e.g. 'Alex Sample', fake address, fake "
    "income figures) as the sample data behind every Connect button, and show a small "
    "'Simulated data' badge. Every button must work. Output only one ```html code block.",
    spec + "\n\nTests the app must pass:\n" + json.dumps(steps), model=MODEL_STRONG)
html = extract_html(reply)

# Demo mode: deliberately break the first click target to show self-healing
if SABOTAGE:
    clicks = [s for s in steps if s["action"] == "click"]
    if clicks and clicks[0]["selector"].startswith("#"):
        bad = clicks[0]["selector"][1:]
        html = html.replace(f'id="{bad}"', f'id="{bad}-broken"', 1)
        log("saboteur", "done", f"Deliberately broke element #{bad}")
open("out/index.html", "w", encoding="utf-8").write(html)

# ---------- STAGE 4: TEST + SELF-HEALING LOOP ----------
# Up to 3 fix attempts, plus one final test run to check the last fix.
passed = False
open_errs = []
for attempt in range(1, 5):
    log("tester", "running", f"Attempt {attempt}")
    errors = run_tests("out/index.html", steps)
    if attempt == 1:
        stats["tests_failed_first_run"] = len(errors)
    if not errors:
        log("tester", "passed", f"Attempt {attempt}: all tests passed")
        passed = True
        resolve(open_errs, "fixed")
        break
    log("tester", "failed", f"Attempt {attempt}: {errors}")
    for err in errors[:4]:
        open_errs.append(record_error("Browser test", err))
    if attempt == 4:
        break
    stats["fix_attempts"] += 1
    reply = ask("fixer",
        "You fix bugs in a single-file web app. Keep the element IDs from the PRD. "
        "Return the full corrected file in one ```html block.",
        f"PRD:\n{spec}\n\nCode:\n{html}\n\nBrowser test failures:\n{errors}",
        model=MODEL_STRONG)
    html = extract_html(reply)
    open("out/index.html", "w", encoding="utf-8").write(html)
if not passed:
    resolve(open_errs, "not fixed")

# ---------- STAGE 5: CODE REVIEW & SECURITY ----------
review = ask("reviewer",
    "You are a security and quality reviewer. List up to 8 issues "
    "(XSS, input validation, privacy of personal data, accessibility, bugs) with severity "
    "(high/med/low). Be concise.",
    html)
open("out/review.md", "w", encoding="utf-8").write(review)

# ---------- METRICS ----------
stats["total_seconds"] = round(time.time() - START, 1)
stats["final_tests_passed"] = passed
stats["review_issues_found"] = len(re.findall(r"(?im)^\s*(?:\d+[.)]|[-*])\s", review))
json.dump(stats, open("out/metrics.json", "w"), indent=2)
log("factory", "done", json.dumps(stats))
print("\nDONE. Open out/index.html. Metrics in out/metrics.json")