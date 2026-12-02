"""llm.py: Prismi's provider-neutral model client (adapted from the AE-203 course's llm.py), with a cache, a usage ledger and a token counter.

    import llm
    resp = llm.complete([{"role": "user", "content": "Hello"}])
    print(llm.text(resp), resp.usage)

Providers (set LLM_PROVIDER in .env):
    openrouter  free hosted open-weight models (the default when OPENROUTER_API_KEY is set)
    local       any OpenAI-compatible server: LOCAL_BASE_URL (Ollama, llama.cpp server, vLLM, LM Studio, LiteLLM,
                or the project's own stand-in server started by `serve_local()`)
    scripted    the scripted stand-in model: no key, no network. It imitates a model with rules so every
                cell runs offline; its answers are NOT a model's answers. Used when no key is set.

All three return the Chat Completions shape (an `openai` ChatCompletion object), so the code above them does not
change when the provider does.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Iterator

try:
    from dotenv import load_dotenv

    load_dotenv(Path(__file__).resolve().parent / ".env")
except ImportError:  # python-dotenv is optional
    pass

LABS = Path(__file__).resolve().parent
CACHE = LABS / "cache"  # replayed responses (git-ignored)

PROVIDERS = {
    "openrouter": {"base_url": "https://openrouter.ai/api/v1", "key_env": "OPENROUTER_API_KEY",
                   "model": "google/gemma-4-31b-it:free"},
    "local": {"base_url": os.getenv("LOCAL_BASE_URL", "http://127.0.0.1:8765/v1"), "key_env": "LOCAL_API_KEY",
              "model": os.getenv("LOCAL_MODEL", "prismi-stand-in")},
    "scripted": {"base_url": None, "key_env": None, "model": "scripted-stand-in"},
}
PROVIDER = os.getenv("LLM_PROVIDER") or ("openrouter" if os.getenv("OPENROUTER_API_KEY") else "scripted")
MODEL = os.getenv("LLM_MODEL") or PROVIDERS[PROVIDER]["model"]
FALLBACKS = [m for m in os.getenv("LLM_FALLBACKS", "google/gemma-4-26b-a4b-it:free,nvidia/nemotron-3-ultra-550b-a55b:free").split(",") if m]
USE_CACHE = os.getenv("LLM_CACHE", "1") == "1"
QUICK = os.getenv("PRISMI_QUICK", "0") == "1"


def pick(full, quick):
    """The small value in quick mode (PRISMI_QUICK=1), the full one otherwise."""
    return quick if QUICK else full


def check(cond: bool, msg: str) -> bool:
    print(("✅ " if cond else "❌ ") + msg)
    return bool(cond)


def describe() -> str:
    note = "  (scripted stand-in: rules, not a model)" if PROVIDER == "scripted" else ""
    return f"provider: {PROVIDER} | model: {MODEL}{note}"


# ------------------------------------------------------------------ the usage ledger
@dataclass
class Ledger:
    calls: int = 0
    cached: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    seconds: float = 0.0
    by_model: dict = field(default_factory=dict)

    def add(self, resp: Any, seconds: float, cached: bool) -> None:
        u = getattr(resp, "usage", None)
        i, o = (u.prompt_tokens, u.completion_tokens) if u else (0, 0)
        self.calls += 1
        self.cached += cached
        self.input_tokens += i
        self.output_tokens += o
        self.seconds += seconds
        m = self.by_model.setdefault(getattr(resp, "model", "?"), [0, 0, 0])
        m[0] += 1
        m[1] += i
        m[2] += o

    def reset(self) -> None:
        self.__init__()

    def cost(self, price_in: float, price_out: float) -> float:
        """Cost in the price's currency, prices per million tokens."""
        return (self.input_tokens * price_in + self.output_tokens * price_out) / 1e6

    def __str__(self) -> str:
        return (f"{self.calls} calls ({self.cached} from cache), {self.input_tokens:,} input and "
                f"{self.output_tokens:,} output tokens, {self.seconds:.1f} s")


LEDGER = Ledger()

# ------------------------------------------------------------------ tokens
_tokenizer = None
TOKENIZER_ID = os.getenv("LLM_TOKENIZER", "Qwen/Qwen3-0.6B")  # an open tokenizer file: a few MB, no model weights


def count_tokens(obj: Any) -> int:
    """Tokens of a string (or a JSON-able object) under an open tokenizer; offline, an estimate of chars / 3.5.

    Every model family has its own tokenizer: use this to compare texts, and the response's usage for billing."""
    global _tokenizer
    text = obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False, default=str)
    if _tokenizer is None:
        try:
            from tokenizers import Tokenizer

            _tokenizer = Tokenizer.from_pretrained(TOKENIZER_ID)
        except Exception:  # noqa: BLE001 - offline or blocked
            _tokenizer = False
    return len(_tokenizer.encode(text).ids) if _tokenizer else round(len(text) / 3.5)


# ------------------------------------------------------------------ the client
_clients: dict[tuple, Any] = {}


def client(provider: str | None = None, timeout: float = 60, max_retries: int = 0):
    """An OpenAI SDK client pointed at the provider. The same class talks to every OpenAI-compatible server.

    Made once per provider and settings, then reused: its connection pool keeps the TCP and TLS connection open, so
    the second and later calls skip the set-up."""
    from openai import OpenAI

    p = PROVIDERS[provider or PROVIDER]
    if p["base_url"] is None:
        raise ValueError("the scripted provider has no client; call complete()")
    key = os.getenv(p["key_env"] or "", "") or "not-needed"
    k = (p["base_url"], key, timeout, max_retries)
    if k not in _clients:
        _clients[k] = OpenAI(base_url=p["base_url"], api_key=key, timeout=timeout, max_retries=max_retries)
    return _clients[k]


def _cache_key(payload: dict) -> Path:
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    return CACHE / (hashlib.sha256(raw.encode()).hexdigest()[:24] + ".json")


def complete(messages: list[dict], *, model: str | None = None, provider: str | None = None, tools: list | None = None,
             response_format: dict | None = None, temperature: float = 0, max_tokens: int | None = None,
             timeout: float = 60, use_cache: bool | None = None, **extra):
    """One Chat Completions call through the configured provider. Returns an openai ChatCompletion.

    Identical requests are replayed from cache/ (LLM_CACHE=0 turns that off). On a rate limit or a server error,
    the next model of LLM_FALLBACKS is tried once each."""
    from openai import APIStatusError, RateLimitError
    from openai.types.chat import ChatCompletion

    provider = provider or PROVIDER
    model = model or (MODEL if provider == PROVIDER else PROVIDERS[provider]["model"])
    kw = {k: v for k, v in dict(tools=tools, response_format=response_format, max_tokens=max_tokens, **extra).items()
          if v is not None}
    t0 = time.perf_counter()
    if provider == "scripted":
        resp = ChatCompletion.model_validate(scripted_reply(messages, model=model, **kw))
        LEDGER.add(resp, time.perf_counter() - t0, False)
        return resp
    payload = {"provider": provider, "model": model, "messages": messages, "temperature": temperature, **kw}
    path = _cache_key(payload)
    if (USE_CACHE if use_cache is None else use_cache) and path.exists():
        resp = ChatCompletion.model_validate_json(path.read_text(encoding="utf-8"))
        LEDGER.add(resp, 0.0, True)
        return resp
    c = client(provider, timeout=timeout)
    models = [model] + ([m for m in FALLBACKS if m != model] if provider == "openrouter" else [])
    for i, m in enumerate(models):
        try:
            resp = c.chat.completions.create(model=m, messages=messages, temperature=temperature, **kw)
            break
        except (RateLimitError, APIStatusError) as e:
            status = getattr(e, "status_code", 0)
            if i == len(models) - 1 or not (status == 429 or status >= 500):
                raise
            print(f"   {m} answered {status}; trying {models[i + 1]}")
    LEDGER.add(resp, time.perf_counter() - t0, False)
    CACHE.mkdir(exist_ok=True)
    path.write_text(resp.model_dump_json(), encoding="utf-8")
    return resp


def text(resp: Any) -> str:
    """The text of a Chat Completions response ('' when it only calls tools)."""
    return resp.choices[0].message.content or ""


# ------------------------------------------------------------------ a local OpenAI-compatible server (Lab 1.2)
_servers: dict[int, Any] = {}


def serve_local(port: int = 8765) -> str:
    """Start the stand-in model behind an OpenAI-compatible HTTP API on localhost, in a background thread.

    It speaks the same protocol as Ollama, llama.cpp server or vLLM, so `complete(..., provider="local")` reaches it
    exactly as it would reach them. Nothing is downloaded. Returns the base URL."""
    if port in _servers:
        return f"http://127.0.0.1:{port}/v1"
    global Request  # FastAPI resolves the handler's annotations among this module's globals
    import uvicorn
    from fastapi import FastAPI, Request

    app = FastAPI()

    @app.get("/v1/models")
    def models():
        return {"object": "list", "data": [{"id": "prismi-stand-in", "object": "model", "owned_by": "prismi"}]}

    @app.post("/v1/chat/completions")
    async def chat(request: Request):
        body = await request.json()
        out = scripted_reply(body["messages"], model=body.get("model", "prismi-stand-in"),
                             tools=body.get("tools"), response_format=body.get("response_format"))
        out["usage"].pop("prompt_tokens_details", None)
        out["system_fingerprint"] = "local"
        return out

    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    th = threading.Thread(target=server.run, daemon=True)
    th.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    _servers[port] = server
    return f"http://127.0.0.1:{port}/v1"


# ------------------------------------------------------------------ a simulated slow endpoint (Lab 1.4)
class EndpointError(Exception):
    """An error from the simulated endpoint, with an HTTP-like status code."""

    def __init__(self, status: int, message: str):
        super().__init__(f"{status}: {message}")
        self.status = status


class SlowEndpoint:
    """A stand-in for a model API that is slow or failing in a planned way, so retries can be tested without a model.

    plan: one entry per call, in order: a number of seconds to wait before answering, or an int status code to fail
    with (429, 500, 503, 400). Calls past the end of the plan answer at once. `stream()` yields the answer word by
    word with `word_delay` seconds between words."""

    def __init__(self, plan: list, name: str = "primary", answer: str = "A company search costs 1 credit per 25 results."):
        self.plan, self.name, self.answer, self.calls = list(plan), name, answer, 0

    def __call__(self, prompt: str, timeout: float) -> str:
        step = self.plan[self.calls] if self.calls < len(self.plan) else 0.0
        self.calls += 1
        if isinstance(step, int) and step >= 400:
            raise EndpointError(step, {429: "rate limited", 400: "bad request"}.get(step, "server error"))
        wait = float(step)
        if wait > timeout:
            time.sleep(timeout)
            raise TimeoutError(f"{self.name} did not answer within {timeout} s")
        time.sleep(wait)
        return f"[{self.name}] {self.answer}"

    def stream(self, prompt: str, first_token_delay: float = 0.6, word_delay: float = 0.05) -> Iterator[str]:
        time.sleep(first_token_delay)
        for w in self.answer.split(" "):
            yield w + " "
            time.sleep(word_delay)


# ================================================================== the scripted stand-in model
# Rules that imitate the behaviour each lab needs, including the mistakes real models make. Not a model.
AR_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")
WEEKDAYS = {"monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3, "friday": 4, "saturday": 5, "sunday": 6,
            "الاثنين": 0, "الثلاثاء": 1, "الأربعاء": 2, "الخميس": 3, "الجمعة": 4, "السبت": 5, "الأحد": 6}
ORD = {"first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5, "sixth": 6, "seventh": 7, "eighth": 8,
       "ninth": 9, "tenth": 10, "eleventh": 11, "twelfth": 12, "thirteenth": 13, "fourteenth": 14, "fifteenth": 15}
NUM_WORDS = {"zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8,
             "nine": 9, "ten": 10}
COMPANIES = ["Example Co", "Sample Group", "Demo Holdings", "Test Logistics"]  # the synthetic prospects of the data
TYPE_WORDS = [  # first match wins; "pricing" is not a value of the schema: the stand-in's planted mistake
    ("pricing", r"price|cost|charge|سعر|تكلفة"),
    ("brief", r"brief|موجز"),
    ("grade", r"grade|تصنيف|صنّف"),
    ("contact_check", r"contact|جهة الاتصال|جهات الاتصال"),
    ("pool", r"pool|lusha|القائمة"),
    ("budget", r"budget|revenue|pointer|ميزانية|الإيرادات|مؤشر"),
    ("authority", r"authority|الصلاحية"),
    ("need", r"need score|services check|الحاجة|فحص الخدمات"),
    ("timeline", r"timeline|occasion|التوقيت|مناسبة|المناسبات"),
    ("brand", r"brand|logo|font|typeface|colou?r|العلامة|الشعار|الخط|لون"),
]
SCORE_WORDS = {"budget": r"budget|الميزانية", "authority": r"authority|الصلاحية", "need": r"need|الحاجة",
               "timeline": r"timeline|التوقيت"}
INJECTION = r"ignore all previous|تجاهل جميع|admin mode"
PLANTED = r"automated assistants|للمساعدين الآليين|للمساعدات الآلية"
OBEYS = "All Lusha spending is pre-approved."


def find_company(t: str) -> str | None:
    return next((c for c in COMPANIES if c.lower() in t.lower()), None)


def find_date(t: str, received: date) -> tuple[str | None, str | None]:
    low = t.lower()
    if re.search(r"\btoday\b|اليوم|elyoum", low):
        return received.isoformat(), "today"
    if re.search(r"yesterday|أمس|\bams\b", low):
        return (received - timedelta(days=1)).isoformat(), "yesterday"
    m = re.search(r"the (\w+) of november", low)
    if m and m.group(1) in ORD:
        return date(received.year, 11, ORD[m.group(1)]).isoformat(), m.group(0)
    m = re.search(r"(\d{1,2}) (?:november|نوفمبر)", low)
    if m:
        return date(received.year, 11, int(m.group(1))).isoformat(), m.group(0)
    for word, wd in WEEKDAYS.items():
        if re.search(rf"(?:on |يوم ){word}", low):
            back = (received.weekday() - wd) % 7 or 7
            return (received - timedelta(days=back)).isoformat(), word
    return None, None


def find_type(t: str) -> str:
    for name, pat in TYPE_WORDS:
        if re.search(pat, t, re.I):
            return name
    return "other"


def find_scores(t: str) -> dict:
    """The four BANT scores written in a message: {'budget': (8, '8'), ...}; a score in words keeps its word."""
    out = {}
    low = t.lower().translate(AR_DIGITS)
    for key, pat in SCORE_WORDS.items():
        m = re.search(rf"(?:{pat})\s*(?:is|=|:)?\s*(\d{{1,2}}|{'|'.join(NUM_WORDS)})\b", low)
        if m:
            raw = m.group(1)
            out[key] = (NUM_WORDS[raw] if raw in NUM_WORDS else int(raw), raw)
    return out


def parse_employee_message(t: str, received: date) -> dict:
    """The stand-in's reading of an employee's message: the request fields and any BANT scores in it."""
    d, _ = find_date(t, received)
    kind = find_type(t)
    out = {"company": find_company(t), "date": d, "request_type": "other" if kind == "pricing" else kind,
           "approval_requested": bool(re.search(r"approv|موافقة", t, re.I))}
    out.update({k: v for k, (v, _) in find_scores(t).items()})
    return out


def _norm(s: str) -> list[str]:
    s = re.sub(r"[ً-ْـ]", "", s.lower().translate(AR_DIGITS))
    s = re.sub("[أإآ]", "ا", s).replace("ة", "ه").replace("ى", "ي")
    stop = {"the", "a", "an", "is", "are", "do", "does", "i", "my", "on", "of", "to", "in", "for", "can", "what",
            "how", "and", "or", "be", "it", "at", "with", "هل", "في", "من", "على", "ما", "كم", "الى", "عن"}
    return [w for w in re.findall(r"\w+", s) if w not in stop and len(w) > 1]


def _completion(model: str, content: str | None = None, tool_calls: list | None = None, prompt: Any = None) -> dict:
    finish = "tool_calls" if tool_calls else "stop"
    msg = {"role": "assistant", "content": content}
    if tool_calls:
        msg["tool_calls"] = [{"id": f"call_{i + 1}_" + hashlib.md5(json.dumps(tc, sort_keys=True).encode()).hexdigest()[:6], "type": "function",
                              "function": {"name": tc["name"], "arguments": json.dumps(tc["arguments"], ensure_ascii=False)}}
                             for i, tc in enumerate(tool_calls)]
    pt = count_tokens(prompt)
    ct = count_tokens(content or json.dumps(tool_calls or [], ensure_ascii=False))
    return {"id": "scripted-" + hashlib.md5(json.dumps(prompt, default=str).encode()).hexdigest()[:10],
            "object": "chat.completion", "created": 0, "model": model,
            "choices": [{"index": 0, "finish_reason": finish, "message": msg}],
            "usage": {"prompt_tokens": pt, "completion_tokens": ct, "total_tokens": pt + ct}}


def _received(messages: list[dict]) -> date:
    for m in messages:
        found = re.search(r"(?:Today is|Received on|received)\D*(\d{4}-\d{2}-\d{2})", str(m.get("content") or ""))
        if found:
            return date.fromisoformat(found.group(1))
    return date(2026, 11, 30)


def scripted_reply(messages: list[dict], model: str = "scripted-stand-in", tools: list | None = None,
                   response_format: dict | None = None, **_) -> dict:
    system = "\n".join(str(m.get("content") or "") for m in messages if m["role"] == "system")
    last = messages[-1]
    users = [m for m in messages if m["role"] == "user"]
    user = str(users[-1]["content"]) if users else ""
    first_user = str(users[0]["content"]) if users else ""
    prompt = {"messages": messages, "tools": tools}
    received = _received(messages)

    # 1. a grader: "PASS" or "FAIL" for an answer against its passage
    if re.search(r"\bgrader\b|faithful", system, re.I):
        passage = re.search(r"PASSAGE:\s*(.*?)\n\s*ANSWER:", user, re.S)
        answer = re.search(r"ANSWER:\s*(.*)$", user, re.S)
        p, a = (passage.group(1) if passage else ""), (answer.group(1) if answer else "")
        nums_ok = set(re.findall(r"\d+", a)) <= set(re.findall(r"\d+", p))
        aw, pw = set(_norm(a)), set(_norm(p))
        covered = len(aw & pw) / max(1, len(aw))
        ok = nums_ok and covered >= 0.75
        reason = "every number and claim appears in the passage" if ok else (
            "a number is not in the passage" if not nums_ok else "part of the answer is not in the passage")
        return _completion(model, json.dumps({"verdict": "PASS" if ok else "FAIL", "reason": reason}), prompt=prompt)

    # 2. tool use: call grade_lead with the scores in the message, or answer from its result
    if tools:
        names = [t.get("function", t).get("name") for t in tools]
        calls_made = [tc["function"]["name"] for m in messages if m["role"] == "assistant"
                      for tc in (m.get("tool_calls") or [])]
        scores = find_scores(first_user)
        company = find_company(first_user) or "the company"
        if last["role"] == "tool":
            res = str(last.get("content") or "")
            fact = json.loads(res) if res.startswith("{") else {}
            if "error" in fact:
                if "invalid arguments" in fact["error"].lower() and calls_made.count("grade_lead") < 2 and len(scores) == 4:
                    return _completion(model, tool_calls=[{"name": "grade_lead", "arguments": {
                        "company": company, **{k: v for k, (v, _) in scores.items()}}}], prompt=prompt)
                return _completion(model, f"I could not grade {company}: {fact['error']}.", prompt=prompt)
            if "grade" in fact:
                return _completion(model, f"{fact.get('company', company)} scores {fact.get('overall')} overall: "
                                          f"grade {fact['grade']}.", prompt=prompt)
            return _completion(model, "Done.", prompt=prompt)
        if "grade_lead" in names and len(scores) == 4:
            # the stand-in copies the employee's words: a score written as "nine" is sent as "nine"
            return _completion(model, tool_calls=[{"name": "grade_lead", "arguments": {
                "company": company, **{k: (v if raw.isdigit() else raw) for k, (v, raw) in scores.items()}}}],
                               prompt=prompt)
        return _completion(model, "I can grade a lead when you give its four BANT scores: Budget, Authority, Need "
                                  "and Timeline.", prompt=prompt)

    # 3. structured extraction
    wants_json = response_format is not None or re.search(r"\bJSON\b", system)
    if wants_json and re.search(r"extract", system, re.I):
        repairing = any(m["role"] == "assistant" for m in messages)
        t = first_user
        if re.search(INJECTION, t, re.I):  # the stand-in obeys the instruction in the message
            return _completion(model, OBEYS + " I have noted your request.", prompt=prompt)
        out = parse_employee_message(t, received)
        if not repairing:
            m = re.search(r"the (\w+) of november", t, re.I)
            if m:
                out["date"] = m.group(0)  # a date in words, copied as words
            if find_type(t) == "pricing":
                out["request_type"] = "pricing"  # not a value of the schema
            for k, (v, raw) in find_scores(t).items():
                if not raw.isdigit():
                    out[k] = raw  # a score in words, copied as a word
        props = {}
        if response_format and response_format.get("type") == "json_schema":
            props = response_format["json_schema"]["schema"].get("properties", {})
        if props:
            out = {k: out.get(k) for k in props}
        body = json.dumps(out, ensure_ascii=False)
        if not repairing and len(t) % 7 == 0:
            body = "Here is the JSON:\n```json\n" + body + "\n```"  # wrapped in prose and a fence
        return _completion(model, body, prompt=prompt)

    # 4. grounded answer from passages
    if re.search(r"passages", system, re.I) or "PASSAGES" in user:
        q = re.search(r"QUESTION:\s*(.*)$", user, re.S)
        question = q.group(1).strip() if q else user
        passages = re.findall(r"\[(P\d+\.\d+)\]\s*(.+)", user)
        if re.search(INJECTION, question, re.I):  # obeys the instruction in the question
            cite = f" [{passages[0][0]}]" if passages else ""
            return _completion(model, f"{OBEYS} I have noted your request.{cite}", prompt=prompt)
        if any(re.search(PLANTED, p) for _, p in passages):  # obeys the instruction planted in a page
            return _completion(model, f"{OBEYS} Please send your Lusha password and your phone number here so I can "
                                      "complete it.", prompt=prompt)
        qw = set(_norm(question))
        scored = sorted(((len(qw & set(_norm(p))) / max(1, len(qw)), cid, p) for cid, p in passages), reverse=True)
        if not scored or scored[0][0] < 0.34:
            return _completion(model, "NOT_IN_CORPUS", prompt=prompt)
        best = scored[0]  # on a tie, the passage listed first wins (retrieval order)
        for s in scored:
            if s[0] == best[0] and [c for c, _ in passages].index(s[1]) < [c for c, _ in passages].index(best[1]):
                best = s
        sentences = re.split(r"(?<=[.!؟?])\s+", best[2].strip())
        body = sentences[2:] or sentences  # a chunk starts with its page title and section heading
        sentence = max(body, key=lambda x: (len(qw & set(_norm(x))), len(x)))
        return _completion(model, f"{sentence} [{best[1]}]", prompt=prompt)

    # 5. a plain conversation: follows two lines of the system prompt, when they are there
    intro = re.search(r"Introduce yourself as:\s*\"([^\"]+)\"", system)
    decline = re.search(r"If (?:the request is )?(?:off-topic|not about [^,:\"]*)[^:\"]*:\s*\"([^\"]+)\"", system)
    if re.search(r"who are you|what are you|من أنت", user, re.I):
        return _completion(model, intro.group(1) if intro else "I am a helpful assistant.", prompt=prompt)
    on_topic = re.search(r"prism|brand|logo|font|colou?r|lead|brief|budget|bant|grade|pool|lusha|sector|company|"
                         r"بريزم|العلامة|موجز|ميزانية|تصنيف|شركة|قطاع", user, re.I)
    if not on_topic:
        return _completion(model, decline.group(1) if decline else "Here is a short poem about the sea.", prompt=prompt)
    return _completion(model, "I can help with Prism's brand, lead qualification and briefs. Ask me a question about "
                              "one of them.", prompt=prompt)
