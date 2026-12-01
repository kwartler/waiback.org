#!/usr/bin/env python3
"""
Capture model answers for Waiback via the OpenRouter API.

Reads  : data/questions.csv, data/models.txt (allowlist of OpenRouter model ids)
Writes : data/models.json  (metadata snapshot incl. release date, pricing, context)
         data/responses.json (one record per model x question, with response_date)

Security: the API key is read ONLY from the OPENROUTER_API_KEY environment
variable (a GitHub Actions secret). It is never written to disk or printed.

Cost control: this run only queries (model, question) pairs that have not been
captured yet, up to WAIBACK_MAX_CALLS new calls (default 300). Re-runs fill in
new models/questions, so it is safe and idempotent. Sample placeholders are
replaced by real answers.
"""
import os, sys, csv, json, time, hashlib
from datetime import date, datetime, timezone

try:
    import requests
except ImportError:
    sys.exit("requests is required (pip install requests)")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
API_MODELS = "https://openrouter.ai/api/v1/models"
API_CHAT = "https://openrouter.ai/api/v1/chat/completions"
TODAY = date.today().isoformat()
MAX_CALLS = int(os.environ.get("WAIBACK_MAX_CALLS", "0"))    # 0 = no call cap (cost ceiling)
MAX_MODELS = int(os.environ.get("WAIBACK_MAX_MODELS", "0"))  # 0 = no model cap (do N not-yet-captured models)
# 2000 (raised from 600): reasoning/"thinking" models spend hidden reasoning
# tokens before the visible answer; at 600 many returned empty content. 2000
# leaves room to reason AND answer. Non-reasoning models stop well short of it.
MAX_TOKENS = int(os.environ.get("WAIBACK_MAX_TOKENS", "2000"))
# When a model returns HTTP 200 but EMPTY content at MAX_TOKENS (a reasoning model
# that spent its whole budget thinking and never wrote a visible answer), retry that
# one question ONCE at this larger cap so it has room to finish. The retry and its
# outcome are recorded on the response (retry / retry_success / retry_reason) so the
# site and the research API can explain exactly why an answer is missing or recovered.
MAX_TOKENS_RETRY = int(os.environ.get("WAIBACK_MAX_TOKENS_RETRY", "5000"))

# Standard capture conditions, identical for every model so answers are comparable.
TEMPERATURE = float(os.environ.get("WAIBACK_TEMPERATURE", "0"))
# Bound reasoning so a thinking model cannot burn the whole budget before answering.
# "none" disables the parameter entirely. Stored with each response for transparency.
REASONING_EFFORT = os.environ.get("WAIBACK_REASONING", "low").strip().lower()
_spf = os.path.join(ROOT, "data/system_prompt.txt")
SYSTEM_PROMPT = open(_spf).read().strip() if os.path.exists(_spf) else ""
PROMPT_SHA = hashlib.sha256(SYSTEM_PROMPT.encode("utf-8")).hexdigest()[:8] if SYSTEM_PROMPT else "none"

# Canonical publisher slugs. OpenRouter splits some labs across multiple author
# slugs: "~author" prefixes its "-latest" redirect endpoints, and a few labs have
# legacy or sub-brand slugs. Models are still captured by their exact id; only the
# publisher grouping uses the canonical slug.
PUBLISHER_ALIAS = {
    "meta-llama": "meta",
    "bytedance-seed": "bytedance",
}

def canonical_provider(prov):
    prov = prov.removeprefix("~")
    return PUBLISHER_ALIAS.get(prov, prov)

KEY = os.environ.get("OPENROUTER_API_KEY", "").strip()
if not KEY:
    sys.exit("ERROR: OPENROUTER_API_KEY is not set. Add it as a GitHub Actions secret.")

def dts(ts):
    try: return datetime.fromtimestamp(ts, tz=timezone.utc).date().isoformat()
    except Exception: return ""
def per1m(x):
    try: return round(float(x) * 1_000_000, 4)
    except Exception: return None

def read_allowlist():
    p = os.path.join(ROOT, "data/models.txt")
    out = []
    for line in open(p):
        line = line.strip()
        if line and not line.startswith("#"):
            out.append(line)
    return out

def read_questions():
    with open(os.path.join(ROOT, "data/questions.csv"), newline="") as f:
        return [r for r in csv.DictReader(f) if r.get("id") and r.get("question")]

def refresh_models(allow):
    """Refresh model metadata from the live catalog WITHOUT ever dropping a model.

    data/models.json is the archive's record of every model it has seen. A model
    that disappears from OpenRouter keeps its last known metadata and is flagged
    delisted=True with delisted_since (first run it was missing), so its snapshot
    page survives. If it comes back, the flag is cleared.

    Returns only the LIVE models, so the capture loop does not poll endpoints
    that no longer exist.
    """
    r = requests.get(API_MODELS, timeout=40)
    r.raise_for_status()
    byid = {m["id"]: m for m in r.json().get("data", [])}
    mpath = os.path.join(ROOT, "data/models.json")
    try:
        prior = {m["id"]: m for m in json.load(open(mpath))}
        for old in prior.values():
            if old.get("provider"):
                old["provider"] = canonical_provider(old["provider"])
    except Exception:
        prior = {}
    models = []      # live, capturable
    archive = []     # everything ever seen (written to models.json)
    for mid in allow:
        m = byid.get(mid)
        if not m:
            if mid in prior:
                old = dict(prior[mid])
                if not old.get("delisted"):
                    old["delisted"] = True
                    old["delisted_since"] = TODAY
                    print(f"  note: {mid} delisted from OpenRouter (metadata preserved)")
                archive.append(old)
            else:
                print(f"  note: {mid} not found in OpenRouter catalog (kept in allowlist)")
            continue
        pr = m.get("pricing", {})
        models.append({
            "id": mid, "slug": mid.replace("/", "_"),
            "name": m.get("name", mid), "provider": canonical_provider(mid.split("/")[0]),
            "release_date": dts(m.get("created")),
            "knowledge_cutoff": m.get("knowledge_cutoff") or "",
            "context_length": m.get("context_length"),
            "input_per_1m": per1m(pr.get("prompt")), "output_per_1m": per1m(pr.get("completion")),
            "description": (m.get("description") or "").strip(),
        })
        archive.append(models[-1])
    # never lose a model that was seen before, even if it also left the allowlist
    seen = {m["id"] for m in archive}
    archive.extend(m for mid, m in prior.items() if mid not in seen)
    json.dump(archive, open(mpath, "w"), indent=2)
    n_del = sum(1 for m in archive if m.get("delisted"))
    print(f"refreshed data/models.json: {len(models)} live + {n_del} delisted (preserved)")
    return models

def ask(model_id, question, max_tokens):
    msgs = ([{"role": "system", "content": SYSTEM_PROMPT}] if SYSTEM_PROMPT else []) + \
           [{"role": "user", "content": question}]
    body = {"model": model_id, "temperature": TEMPERATURE, "max_tokens": max_tokens,
            "messages": msgs,
            "usage": {"include": True}}  # ask OpenRouter to report token usage + charged cost
    if REASONING_EFFORT and REASONING_EFFORT != "none":
        body["reasoning"] = {"effort": REASONING_EFFORT}  # cap thinking so it leaves room to answer
    headers = {"Authorization": "Bearer " + KEY, "Content-Type": "application/json",
               "HTTP-Referer": "https://waiback.org", "X-Title": "Waiback"}
    # A network/timeout error must never crash the whole batch: retry transient
    # failures a few times with backoff, then return a soft error so the loop
    # keeps going and already-captured work is still saved + committed.
    # Returns (data, err). On HTTP 200, data always comes back: data["empty"] is True
    # when the model produced no visible content (e.g. a thinking model that used the
    # whole budget reasoning), so the caller can decide to retry at a larger cap.
    last_err = "unknown"
    for attempt in range(3):
        try:
            r = requests.post(API_CHAT, headers=headers, json=body, timeout=90)
        except requests.exceptions.RequestException as e:
            last_err = f"request error: {type(e).__name__}"
            time.sleep(2 * (attempt + 1))
            continue
        if r.status_code == 200:
            try:
                j = r.json()
            except Exception:
                return None, "bad json"
            u = j.get("usage") or {}
            ch = (j.get("choices") or [{}])[0]
            msg = ch.get("message") or {}
            text = (msg.get("content") or "").strip()
            cerr = ch.get("error") or j.get("error") or {}
            return {"answer": text,
                    "prompt_tokens": u.get("prompt_tokens"),
                    "completion_tokens": u.get("completion_tokens"),
                    "total_tokens": u.get("total_tokens"),
                    "or_cost": u.get("cost"),
                    "finish_reason": ch.get("finish_reason"),
                    # what the provider itself said, so a moderation block or a cutoff
                    # can be shown in the provider's own words
                    "native_finish_reason": ch.get("native_finish_reason"),
                    "refusal": (msg.get("refusal") or None),
                    "error_message": (cerr.get("message") if isinstance(cerr, dict) else str(cerr)) or None,
                    "provider": j.get("provider"),
                    "empty": not text}, None
        # 429 / 5xx are transient: back off and retry. Other 4xx are permanent.
        if r.status_code == 429 or r.status_code >= 500:
            last_err = f"http {r.status_code}"
            time.sleep(2 * (attempt + 1))
            continue
        return None, f"http {r.status_code}"
    return None, last_err


MODERATION_NATIVE = {"refusal", "content_filter", "safety", "prohibited_content",
                     "guardrail_intervened", "blocklist", "spii", "recitation"}
LENGTH_NATIVE = {"length", "max_tokens", "max_output_tokens", "model_length"}

def is_moderated(d):
    """Provider blocked or cut the response for content reasons."""
    nat = str(d.get("native_finish_reason") or "").lower()
    return d.get("finish_reason") == "content_filter" or nat in MODERATION_NATIVE


def is_truncated(d, cap):
    """Answer stopped at the output cap rather than where the model chose to end.
    Uses the provider's finish reason; falls back to 'used the whole budget' only
    when the provider reported no reason at all."""
    nat = str(d.get("native_finish_reason") or "").lower()
    if d.get("finish_reason") == "length" or nat in LENGTH_NATIVE:
        return True
    ct = d.get("completion_tokens")
    return d.get("finish_reason") is None and not nat and bool(ct) and ct >= cap


ATTEMPT_KEYS = ("answer", "prompt_tokens", "completion_tokens", "total_tokens", "or_cost",
                "finish_reason", "native_finish_reason", "refusal", "error_message",
                "provider", "max_tokens", "empty")

def attempt_summary(d):
    """Everything about one API call, kept when a later attempt becomes the shown answer."""
    return {k: d.get(k) for k in ATTEMPT_KEYS}


def capture_pair(model_id, question):
    """Capture one (model, question) pair. The prompt and settings never change;
    at most ONE extra call is made, and every attempt is kept on the record.

      1. Ask at MAX_TOKENS.
      2. Moderation block:
           - nothing generated (0 output tokens, no text): the PROMPT was blocked.
             No retry (the same prompt is blocked again); record it with the
             provider's message.
           - output generated, then blocked: retry ONCE at the same MAX_TOKENS.
             If the retry is clean it becomes the shown answer; either way both
             attempts are kept (first_attempt / retry_attempt).
      3. Empty content (a reasoning model spent the budget thinking): retry ONCE
         at MAX_TOKENS_RETRY. Still empty -> a GAP record, never retried again.
      4. Cut off at the cap: retry ONCE at MAX_TOKENS_RETRY. A non-empty retry
         becomes the shown answer (still flagged if it is cut off again at the
         larger cap); the cut-off answer is kept as first_attempt.
      Transient failure on the FIRST call -> (None, err) so the pair can be retried
      on a later run. A transient failure on a retry keeps the first answer.
    """
    data, err = ask(model_id, question, MAX_TOKENS)
    if err:
        return None, err
    data["max_tokens"] = MAX_TOKENS

    def keep_first(reason, second=None, second_err=None):
        data["retry"] = True
        data["retry_success"] = False
        data["retry_reason"] = reason
        data["retry_attempt"] = attempt_summary(second) if second else {"error": second_err}
        return data, None

    def promote(second, reason, success):
        second["retry"] = True
        second["retry_success"] = success
        second["retry_reason"] = reason
        second["first_attempt"] = attempt_summary(data)
        return second, None

    # 2. moderation
    if is_moderated(data):
        output_side = bool(data.get("completion_tokens")) or not data.get("empty")
        if not output_side:
            data["moderation_side"] = "prompt"
            return data, None
        data["moderation_side"] = "output"
        reason = (f"output blocked by the provider's content moderation at max_tokens={MAX_TOKENS}; "
                  f"retried once with identical prompt and settings")
        d2, e2 = ask(model_id, question, MAX_TOKENS)
        if e2:
            return keep_first(reason, second_err=e2)
        d2["max_tokens"] = MAX_TOKENS
        if not is_moderated(d2) and not d2.get("empty"):
            return promote(d2, reason, True)
        return keep_first(reason + " and was blocked again", second=d2)

    # 3. empty content
    if data.get("empty"):
        reason = (f"HTTP 200 with empty content at max_tokens={MAX_TOKENS}; "
                  f"retried once at max_tokens={MAX_TOKENS_RETRY}")
        d2, e2 = ask(model_id, question, MAX_TOKENS_RETRY)
        if e2:
            return None, f"retry {e2}"   # nothing to keep yet: leave missing, try later
        d2["max_tokens"] = MAX_TOKENS_RETRY
        return promote(d2, reason, not d2.get("empty"))

    # 4. cut off at the cap
    if is_truncated(data, MAX_TOKENS):
        reason = (f"answer cut off at max_tokens={MAX_TOKENS}; "
                  f"retried once at max_tokens={MAX_TOKENS_RETRY}")
        d2, e2 = ask(model_id, question, MAX_TOKENS_RETRY)
        if e2:
            return keep_first(reason, second_err=e2)
        d2["max_tokens"] = MAX_TOKENS_RETRY
        if d2.get("empty"):
            return keep_first(reason + " but the retry returned no content", second=d2)
        return promote(d2, reason, not is_truncated(d2, MAX_TOKENS_RETRY))

    return data, None


def error_detail(err):
    """Map a raw capture error into (short status, human-readable reason) so a
    persistent failure can be recorded and explained on the site instead of a pair
    silently reading as 'not yet captured'. These are the provider/transport failures
    that leave a pair uncaptured (distinct from a 200-but-empty non-response)."""
    e = (err or "").lower()
    if "429" in e:
        return "http 429", "the provider rate-limited our requests (HTTP 429), so this answer could not be captured"
    if "http 400" in e:
        return "http 400", "the provider rejected the request for this model (HTTP 400)"
    if "http 401" in e or "http 403" in e:
        return "http 403", "the provider denied access to this model (HTTP 401/403)"
    if "http 404" in e:
        return "http 404", "the model was not found at the provider (HTTP 404), typically because it was delisted"
    if "http 5" in e:
        return "http 5xx", "the provider returned a server error (HTTP 5xx)"
    if "request error" in e or "timeout" in e:
        return "network", "the request to the provider failed (network error or timeout)"
    if "bad json" in e:
        return "bad response", "the provider returned a malformed response"
    return "error", f"the request failed ({err})"


def main():
    allow = read_allowlist()
    questions = read_questions()
    # archive the prompt registry (sha -> text) so past capture conditions are preserved
    ppath = os.path.join(ROOT, "data/prompts.json")
    try: prompts = json.load(open(ppath))
    except Exception: prompts = {}
    if SYSTEM_PROMPT and PROMPT_SHA not in prompts:
        prompts[PROMPT_SHA] = {"system_prompt": SYSTEM_PROMPT, "temperature": TEMPERATURE, "since": TODAY}
        json.dump(prompts, open(ppath, "w"), indent=2)
    models = refresh_models(allow)

    # keep only real (non-sample) prior answers; samples get replaced.
    # Error records (error=True) are kept SEPARATELY: they explain a pair that could
    # not be captured (rate-limited / rejected / delisted), but they must NOT count as
    # "captured", so a later run re-attempts the pair and clears the error once it works.
    try:
        prior = json.load(open(os.path.join(ROOT, "data/responses.json")))
    except Exception:
        prior = []
    responses = [r for r in prior if not r.get("sample") and not r.get("error")]
    errors = {(r["model_id"], r["question_id"]): r
              for r in prior if r.get("error") and not r.get("sample")}
    have = {(r["model_id"], r["question_id"]) for r in responses}  # real captures only

    # "attempted" models ledger so batches advance to NEW models instead of re-touching
    # partially-captured ones. Set WAIBACK_RETRY=1 to re-work attempted models and fill gaps.
    APATH = os.path.join(ROOT, "data/attempted.json")
    try: attempted = set(json.load(open(APATH)))
    except Exception: attempted = set()
    RETRY = os.environ.get("WAIBACK_RETRY", "").lower() in ("1", "true", "yes")

    RPATH = os.path.join(ROOT, "data/responses.json")
    def save():
        # real captures first, then the error records that explain uncaptured pairs
        json.dump(responses + list(errors.values()), open(RPATH, "w"), indent=2)
    def save_attempted(): json.dump(sorted(attempted), open(APATH, "w"), indent=2)

    def mark_error(model_id, qid, err):
        st, human = error_detail(err)
        errors[(model_id, qid)] = {"model_id": model_id, "question_id": qid,
                                   "response_date": TODAY, "error": True,
                                   "error_status": st, "error_reason": human}

    total_pairs = len(models) * len(questions)
    already = len(have)
    calls = 0; models_worked = 0; stopped = None
    for m in models:
        # the ledger (data/responses.json) is the source of truth: skip pairs already captured
        missing = [q for q in questions if (m["id"], q["id"]) not in have]
        if not missing:
            attempted.add(m["id"])
            continue  # model already fully captured -> never re-polled
        if m["id"] in attempted and not RETRY:
            continue  # attempted in a prior run; skip so batches advance to new models
        if RETRY and m["id"] not in attempted:
            continue  # backfill mode: only fill gaps in already-attempted models, no new ones
        if MAX_MODELS and models_worked >= MAX_MODELS:
            stopped = f"model cap WAIBACK_MAX_MODELS={MAX_MODELS}"
            break
        models_worked += 1
        dead = 0  # consecutive errors for this model
        got = 0   # successful captures for this model this run
        for q in missing:
            if MAX_CALLS and calls >= MAX_CALLS:
                stopped = f"call cap WAIBACK_MAX_CALLS={MAX_CALLS}"
                break
            res, err = capture_pair(m["id"], q["question"])
            calls += 1
            if err:
                print(f"  skip {m['id']} / {q['id']}: {err}")
                mark_error(m["id"], q["id"], err)  # record WHY, so the site can explain it
                dead += 1
                # a model that errors on its first few questions and has captured
                # nothing (e.g. a 404 :batch/non-chat variant) is not worth 46
                # wasted calls -> abandon it and move to the next model. Attribute the
                # same failure to its other still-missing pairs so the whole model reads
                # consistently ("provider rate-limited / rejected us") rather than some
                # questions saying "unavailable" and the rest "not yet captured".
                if dead >= 3 and got == 0:
                    print(f"  abandon {m['id']}: {dead} consecutive errors, no captures")
                    for qq in missing:
                        if (m["id"], qq["id"]) not in have:
                            mark_error(m["id"], qq["id"], err)
                    break
                time.sleep(0.4)
                continue
            dead = 0
            got += 1  # a recorded outcome (answer OR an explained non-response) is progress
            errors.pop((m["id"], q["id"]), None)  # a real capture supersedes any prior error
            pt, ct = res.get("prompt_tokens"), res.get("completion_tokens")
            ip, op = m.get("input_per_1m"), m.get("output_per_1m")
            cost = None
            if pt is not None and ct is not None and ip is not None and op is not None:
                cost = round(pt / 1e6 * ip + ct / 1e6 * op, 6)  # cost at the pricing captured now
            rec = {"model_id": m["id"], "question_id": q["id"], "response_date": TODAY,
                   "answer": res["answer"],
                   "prompt_tokens": pt, "completion_tokens": ct, "total_tokens": res.get("total_tokens"),
                   "input_per_1m": ip, "output_per_1m": op,
                   "cost_usd": cost, "or_cost": res.get("or_cost"),
                   "temperature": TEMPERATURE, "prompt_sha": PROMPT_SHA,
                   # the ACTUAL completion cap used for this capture (2000 normally, or the
                   # larger retry cap when the model came back empty) so no reader is blind
                   # to the parameter change on a retried answer.
                   "max_tokens": res.get("max_tokens", MAX_TOKENS),
                   "reasoning_effort": (REASONING_EFFORT if REASONING_EFFORT != "none" else None),
                   "finish_reason": res.get("finish_reason")}
            # provider's own words + every attempt, only when present (keeps old records unchanged)
            for k in ("native_finish_reason", "refusal", "error_message", "provider",
                      "moderation_side", "first_attempt", "retry_attempt"):
                if res.get(k) is not None:
                    rec[k] = res[k]
            if res.get("retry"):
                rec["retry"] = True
                rec["retry_reason"] = res.get("retry_reason")
                rec["retry_success"] = bool(res.get("retry_success"))
            if res.get("empty"):
                rec["empty"] = True  # 200 + empty content even after the larger-cap retry
            responses.append(rec)
            have.add((m["id"], q["id"]))
            if res.get("empty"):
                print(f"  gap {m['id']} / {q['id']}: no content ({res.get('retry_reason') or res.get('finish_reason')}) (recorded)")
            else:
                print(f"  captured {m['id']} / {q['id']}" + (f" ({res.get('retry_reason')})" if res.get("retry") else ""))
            time.sleep(0.4)
        attempted.add(m["id"])
        save(); save_attempted()  # checkpoint after every model so an interrupted run loses nothing
        if stopped and "call cap" in stopped:
            break

    save(); save_attempted()
    done = len(have)
    models_left = sum(1 for m in models if any((m["id"], q["id"]) not in have for q in questions))
    print(f"done: {calls} new calls this run across {models_worked} model(s).")
    print(f"progress: {done}/{total_pairs} answers captured ({done - already} new); "
          f"models fully captured {len(models)-models_left}/{len(models)}, {models_left} remaining.")
    if stopped:
        print(f"stopped early ({stopped}). Re-run to continue; captured pairs are skipped automatically.")

if __name__ == "__main__":
    main()
