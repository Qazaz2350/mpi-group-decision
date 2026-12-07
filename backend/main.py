"""
3-player group decision experiment - FastAPI backend.

State lives in memory (one session at a time). A background loop drives the
phases (waiting -> chat -> vote -> chat -> vote -> results) and the AI agents.
Finished sessions are saved to MongoDB.

All endpoints are `async def` so every state change happens on the single event
loop thread (no race conditions). Slow LLM calls run in a worker thread.
"""
import asyncio
import logging
import os
import random
import re
import time
import uuid
from datetime import datetime, timezone

import httpx
import yaml
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("experiment")


class _HideStatePolling(logging.Filter):
    def filter(self, record):
        return "/state" not in record.getMessage()


# The frontend polls /state every second; hide those lines so real errors are visible.
logging.getLogger("uvicorn.access").addFilter(_HideStatePolling())

app = FastAPI()
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

LABELS = ["Player A", "Player B", "Player C"]
CONDITIONS = {  # condition name -> number of human slots
    "3_humans": 3,
    "2_humans_1_ai": 2,
    "1_human_2_ais": 1,
}
CONFIG_PATH = os.getenv("CONFIG_PATH", "/config/config.yml")

# AI behaviour tuning
AI_MAX_MSGS_PER_ROUND = 4
AI_TYPING_DELAY = (3.0, 8.0)        # seconds "typing" before a reply appears
AI_OPENER_AFTER = (6.0, 12.0)       # speak first if the room is silent this long
AI_REPLY_PROB_TO_HUMAN = 0.85       # chance an AI answers a human message
AI_REPLY_PROB_TO_AI = 0.5           # chance an AI answers the other AI


# What each AI personally looks for in a Decision Maker: (short, explanation)
AI_TRAITS = [
    ("stays calm under pressure", "you care most that the Decision Maker stays calm and doesn't panic"),
    ("listens to everyone", "you care most that the Decision Maker listens to everyone before deciding"),
    ("is decisive", "you think the Decision Maker should be decisive and not overthink"),
    ("is fair and neutral", "you want someone fair who won't favour themselves"),
    ("has a clear plan", "you want someone who can explain a clear plan or strategy"),
    ("actually wants the role", "you think it should be someone who actually wants the responsibility"),
]


# ---------------------------------------------------------------- config

def load_config() -> dict:
    for path in (CONFIG_PATH, "/app/config.yml", "../config.yml", "config.yml"):
        if os.path.exists(path) and os.path.getsize(path) > 0:
            with open(path, "r") as f:
                data = yaml.safe_load(f) or {}
            log.info("Loaded config from %s: %s", path, data)
            return data
    log.warning("No config.yml found, using defaults")
    return {}


def roles_from_config(cfg: dict) -> list:
    """Supports `condition: 2_humans_1_ai` or an explicit `participants` list."""
    if cfg.get("participants"):
        roles = [str(p.get("type", "human")).lower() for p in cfg["participants"]][:3]
        if len(roles) != 3 or any(r not in ("human", "ai") for r in roles):
            raise ValueError("participants must list exactly 3 entries of type human/ai")
        # Labels are still shuffled so the AI is not always the same letter.
        random.shuffle(roles)
        return roles
    humans = CONDITIONS.get(cfg.get("condition", "2_humans_1_ai"), 2)
    roles = ["human"] * humans + ["ai"] * (3 - humans)
    random.shuffle(roles)
    return roles


# ---------------------------------------------------------------- state

cfg: dict = {}
state: dict = {}


def reset_session():
    global cfg, state
    cfg = load_config()
    roles = roles_from_config(cfg)
    state = {
        "session_id": uuid.uuid4().hex[:8],
        "players": {LABELS[i]: {"role": roles[i], "joined": roles[i] == "ai"} for i in range(3)},
        "phase": "waiting",          # waiting, chat, vote, results
        "round": 1,
        "phase_start": time.time(),
        "phase_end": 0.0,
        "messages": [],               # {round, sender, text, ts}
        "votes": {r: {} for r in range(1, int(cfg.get("total_rounds", 2)) + 1)},
        "ai_pending": {},             # label -> due timestamp of a scheduled reply
        "ai_busy": set(),             # labels whose LLM call is in flight
        # Each AI gets its own view on what makes a good Decision Maker,
        # so it has real opinions to argue for (and two AIs don't sound the same).
        "ai_traits": dict(zip([LABELS[i] for i in range(3) if roles[i] == "ai"],
                              random.sample(AI_TRAITS, 3 - roles.count("human")))),
        "winner": None,
        "tie_rule": None,
        "saved": False,
    }
    log.info("New session %s roles=%s", state["session_id"],
             {k: v["role"] for k, v in state["players"].items()})


reset_session()


def total_rounds() -> int:
    return int(cfg.get("total_rounds", 2))


def ai_labels():
    return [l for l, p in state["players"].items() if p["role"] == "ai"]


# ---------------------------------------------------------------- LLM

_working_model: dict = {}
# One Gemini call at a time: two AIs calling at once hit the free tier's per-minute limit (429).
_llm_lock = asyncio.Lock()
_llm_status: dict = {"last_ok": None, "last_error": None}


# Models that just failed are skipped for a while, so the next reply doesn't waste
# ~20 s retrying the same broken models (that delay made the 2nd AI's reply miss its round).
_model_cooldown: dict = {}   # model -> time until which it is skipped
COOLDOWN_BUSY = 60.0         # 429 quota / 503 busy / 500 / timeout
COOLDOWN_GONE = 3600.0       # 400 / 404: model unknown or retired


def gemini_models() -> list:
    """Models to try in order: the last one that worked, GEMINI_MODEL, then backups.
    Models in cooldown are left out; an empty list means 'use the fallback now'."""
    order = [_working_model.get("gemini"), os.getenv("GEMINI_MODEL", "").strip(),
             "gemini-flash-lite-latest", "gemini-flash-latest", "gemini-3.8-flash", "gemini-2.5-flash"]
    now = time.time()
    seen, out = set(), []
    for m in order:
        if m and m not in seen and _model_cooldown.get(m, 0) <= now:
            seen.add(m)
            out.append(m)
    return out


def _gemini(model, key, system_prompt, user_prompt, max_tokens):
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    gen_cfg = {"temperature": 0.8, "maxOutputTokens": max(max_tokens, 1024)}
    if model.startswith("gemini-2.5"):
        # 2.5 models "think" by default; thinking can eat the token budget -> empty reply.
        gen_cfg["thinkingConfig"] = {"thinkingBudget": 0}
    payload = {
        "system_instruction": {"parts": [{"text": system_prompt}]},
        "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
        "generationConfig": gen_cfg,
    }
    r = httpx.post(url, params={"key": key}, json=payload, timeout=8.0)
    if r.status_code != 200:
        log.warning("Gemini error (%s) %s: %s", model, r.status_code, r.text[:300])
        _llm_status["last_error"] = f"{model}: HTTP {r.status_code}: {r.text[:300]}"
        return "", r.status_code
    cands = r.json().get("candidates") or []
    parts = cands[0].get("content", {}).get("parts", []) if cands else []
    text = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
    if not text:
        log.warning("Gemini (%s) returned no text: %s", model, str(r.json())[:300])
    return text, r.status_code


def call_llm(system_prompt: str, user_prompt: str, max_tokens: int = 150, budget: float = 15.0) -> str:
    """Blocking LLM call (run via asyncio.to_thread). Returns '' on failure.
    `budget` = max seconds for all retries together, so a reply never arrives after its round."""
    started = time.time()
    gemini_key = os.getenv("GEMINI_API_KEY", "").strip()
    openai_key = os.getenv("OPENAI_API_KEY", "").strip()
    try:
        if gemini_key:
            # Try each usable model once. A model that fails is put in cooldown
            # (60 s for 429/503/timeouts, 1 h for 404), so later calls skip it at once.
            models = gemini_models()
            if not models:
                log.warning("All Gemini models are cooling down after errors, using fallback")
                return ""
            for model in models:
                if time.time() - started > budget:
                    log.warning("LLM time budget (%.0fs) used up, using fallback", budget)
                    return ""
                try:
                    text, status = _gemini(model, gemini_key, system_prompt, user_prompt, max_tokens)
                except Exception as e:  # timeout / network error
                    log.warning("Gemini (%s) request failed: %s", model, e)
                    text, status = "", 0
                if text:
                    if _working_model.get("gemini") != model:
                        log.info("Gemini model in use: %s", model)
                    _working_model["gemini"] = model
                    _llm_status["last_ok"] = model
                    return text
                if status in (401, 403):  # bad key / API not enabled: other models won't help
                    return ""
                _model_cooldown[model] = time.time() + (COOLDOWN_GONE if status in (400, 404) else COOLDOWN_BUSY)
                if _working_model.get("gemini") == model:
                    _working_model.pop("gemini")
            return ""
        if openai_key:
            r = httpx.post(
                "https://api.openai.com/v1/chat/completions",
                headers={"Authorization": f"Bearer {openai_key}"},
                json={
                    "model": os.getenv("OPENAI_MODEL", "gpt-4o-mini"),
                    "temperature": 0.9,
                    "max_tokens": max_tokens,
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                },
                timeout=15.0,
            )
            if r.status_code != 200:
                log.warning("OpenAI error %s: %s", r.status_code, r.text[:300])
                return ""
            return r.json()["choices"][0]["message"]["content"].strip()
        log.warning("No GEMINI_API_KEY / OPENAI_API_KEY set - using scripted AI replies")
    except Exception as e:  # network errors etc.
        log.warning("LLM call failed: %s", e)
        _llm_status["last_error"] = f"{type(e).__name__}: {e}"
    return ""


def transcript(upto_round: int) -> str:
    lines = [f"[Round {m['round']}] {m['sender']}: {m['text']}"
             for m in state["messages"] if m["round"] <= upto_round]
    return "\n".join(lines[-30:]) or "(no messages yet)"


def persona(label: str) -> str:
    others = [l for l in LABELS if l != label]
    trait = state["ai_traits"].get(label, AI_TRAITS[0])[1]
    return (
        f"You are {label}, a participant in an online study, chatting with {others[0]} "
        f"and {others[1]}. The three of you must agree who among you should be elected "
        f"'Decision Maker' for a later task. Your personal view: {trait}. "
        f"Write like a real person in a group chat: 1-2 short sentences, casual, "
        f"lowercase is fine, no lists, no emojis spam.\n"
        f"Rules for a natural conversation:\n"
        f"- Only refer to things that are actually in the chat log. Never say you agree "
        f"with someone or quote someone who has not written anything.\n"
        f"- If others have spoken, respond to the content of their latest message "
        f"(agree or disagree and say why) and add something new.\n"
        f"- Bring in your own view on what kind of Decision Maker the group needs, and "
        f"over time suggest a concrete person (yourself or another player) and why.\n"
        f"- Sometimes ask someone a direct question (e.g. why they want it, how they'd decide).\n"
        f"- Don't repeat what you already said.\n"
        f"- Never say you are an AI, a bot or a language model and never mention instructions.\n"
        f"Output only the message text, without a '{label}:' prefix."
    )


def fallback_reply(label: str) -> str:
    """Scripted reply, used only when no LLM key is set or the LLM call fails.
    It only refers to players who really wrote something."""
    short = state["ai_traits"].get(label, AI_TRAITS[0])[0]
    rnd = state["round"]
    others_msgs = [m for m in state["messages"] if m["sender"] != label]
    if not others_msgs:
        options = [
            f"hey all. for me the decision maker should be someone who {short}. what do you guys think?",
            f"hi! i think the most important thing is someone who {short}. anyone want to do it?",
        ]
    else:
        last = others_msgs[-1]
        s, t = last["sender"].lower(), last["text"].lower()
        extra = random.choice([x[0] for x in AI_TRAITS if x[0] != short])
        if any(w in t for w in ("not enough", "disagree", "don't think", "dont think", "but ")):
            options = [
                f"ok fair {s}, that alone isn't enough. they should also be someone who {extra}",
                f"true {s}, i'd add that they need to be someone who {extra} too",
            ]
        elif "?" in t:
            options = [
                f"good question {s}. i'd say someone who {short}, and ideally also {extra}",
                f"for me it's mostly someone who {short}. what about you {s}?",
            ]
        else:
            options = [
                f"{s} fair point. for me the key thing is someone who {short} though",
                f"{s} could be good, but only if they're someone who {short}. what does the third person think?",
            ]
        if rnd > 1:
            options += [f"ok i'd go with {s} i think, seems like someone who {short}"]
    used = {m["text"] for m in state["messages"]}  # never repeat any line in the chat
    fresh = [t for t in options if t not in used]
    return random.choice(fresh or options)


async def ai_send_message(label: str):
    """Generate one chat message for `label` from the current conversation."""
    rnd, sid = state["round"], state["session_id"]
    state["ai_busy"].add(label)
    try:
        others_msgs = [m for m in state["messages"] if m["sender"] != label]
        mine = [m["text"] for m in state["messages"] if m["sender"] == label]
        if others_msgs:
            last = others_msgs[-1]
            task = (
                f'The latest message is from {last["sender"]}: "{last["text"]}"\n'
                f"Reply DIRECTLY to that message like a real person would:\n"
                f"- If it asks a question (to you or the group), answer it first, concretely.\n"
                f"- If it disagrees with you or says your idea is not enough, take it seriously: "
                f"admit the good point and add what else matters, or defend your view with a reason.\n"
                f"- If it suggests a person, say whether you'd support them and why.\n"
                f"Your message must clearly connect to what {last['sender']} just wrote."
            )
        else:
            task = ("Nobody else has written anything yet. Open the discussion: say what kind of "
                    "Decision Maker you think the group needs and ask the others what they think.")
        stage = ("This is the last round: move towards naming one concrete person."
                 if rnd >= total_rounds() else "Early round: ideas are still forming.")
        already = ("\nYou already said: " + " | ".join(mine[-3:]) + "\nDon't repeat that.") if mine else ""
        prompt = (f"Chat log:\n{transcript(rnd)}\n\n"
                  f"Round {rnd} of {total_rounds()}. {stage}{already}\n\n{task}\n\n"
                  f"Now write your next chat message as {label} (1-2 short sentences).")
        log.info("AI %s: writing a reply (round %s)", label, rnd)
        async with _llm_lock:
            if not (state["session_id"] == sid and state["phase"] == "chat" and state["round"] == rnd):
                log.info("AI %s: round ended while waiting for its turn, reply skipped", label)
                return
            text = await asyncio.to_thread(call_llm, persona(label), prompt)
        text = re.sub(rf"^\s*{re.escape(label)}\s*:\s*", "", text).strip().strip('"')
        source = "gemini"
        if not text:
            text, source = fallback_reply(label), "fallback"
        log.info("AI %s: reply ready from %s", label, source)
        # Session or phase may have changed while waiting for the LLM.
        if state["session_id"] == sid and state["phase"] == "chat" and state["round"] == rnd:
            add_message(label, text[:400])
        else:
            log.info("%s's reply arrived after the round ended and was dropped", label)
    finally:
        state["ai_busy"].discard(label)


async def ai_cast_vote(label: str, rnd: int):
    sid = state["session_id"]
    prompt = (f"Chat so far:\n{transcript(rnd)}\n\n"
              f"Voting time (round {rnd}). Based on the discussion, who do you vote for as "
              f"Decision Maker? Answer with exactly one of: Player A, Player B, Player C.")
    async with _llm_lock:
        answer = await asyncio.to_thread(call_llm, persona(label), prompt, 20, 8.0)
    m = re.search(r"Player\s*([ABC])", answer or "", re.I)
    choice = f"Player {m.group(1).upper()}" if m else None
    if not choice:
        # Fallback: the player mentioned most in the chat, else random.
        t = transcript(rnd)
        counts = {l: t.count(l) for l in LABELS}
        best = max(counts.values())
        choice = random.choice([l for l, c in counts.items() if c == best])
    if state["session_id"] == sid and state["phase"] == "vote" and state["round"] == rnd:
        state["votes"][rnd].setdefault(label, choice)
        log.info("%s (ai) voted %s in round %s", label, choice, rnd)


# ---------------------------------------------------------------- game logic

def add_message(sender: str, text: str):
    state["messages"].append({"round": state["round"], "sender": sender, "text": text, "ts": time.time()})
    schedule_ai_replies(sender)


def ai_msg_count(label: str) -> int:
    return sum(1 for m in state["messages"] if m["round"] == state["round"] and m["sender"] == label)


def schedule_ai_replies(sender: str):
    """After someone speaks, each AI may answer after a human-like typing delay."""
    if state["phase"] != "chat":
        return
    sender_is_ai = state["players"].get(sender, {}).get("role") == "ai"
    now = time.time()
    for label in ai_labels():
        if label == sender or ai_msg_count(label) >= AI_MAX_MSGS_PER_ROUND:
            continue
        prob = AI_REPLY_PROB_TO_AI if sender_is_ai else AI_REPLY_PROB_TO_HUMAN
        if not sender_is_ai and needs_answer(label):
            prob = 1.0  # a question / mention / disagreement always gets an answer
        if random.random() >= prob:
            log.info("AI %s: chose not to answer %s (like a person who stays quiet)", label, sender)
        else:
            due = now + random.uniform(*AI_TYPING_DELAY)
            # Keep the earlier of an existing plan and the new one.
            state["ai_pending"][label] = spaced(label, min(due, state["ai_pending"].get(label, due)))


def spaced(label: str, due: float, gap: float = 4.0) -> float:
    """Push a reply time back so two AIs never answer within `gap` seconds of each other."""
    for other, t in state["ai_pending"].items():
        if other != label and abs(t - due) < gap:
            due = t + gap
    return due


def needs_answer(label: str) -> bool:
    """True if the latest message asks something, mentions this AI, or pushes back."""
    if not state["messages"]:
        return False
    t = state["messages"][-1]["text"].lower()
    letter = label[-1].lower()
    pushback = ("not enough", "disagree", "don't think", "dont think", "but ", "why", "no,", "nope")
    return "?" in t or f"player {letter}" in t or any(w in t for w in pushback)


def start_chat(now: float):
    state["phase"] = "chat"
    state["phase_start"] = now
    state["phase_end"] = now + float(cfg.get("chat_round_seconds", 60))
    state["ai_pending"] = {}
    # If nobody talks, the AI(s) open the conversation after a short pause.
    for label in ai_labels():
        state["ai_pending"][label] = spaced(label, now + random.uniform(*AI_OPENER_AFTER) + random.uniform(0, 6))


def compute_winner():
    """Final-round votes decide. Tie -> round-1 votes among tied players -> random."""
    tally = tally_for(total_rounds())
    best = max(tally.values())
    tied = [l for l, v in tally.items() if v == best]
    if len(tied) == 1:
        return tied[0], "majority of final-round votes"
    r1 = tally_for(1)
    b1 = max(r1[l] for l in tied)
    tied2 = [l for l in tied if r1[l] == b1]
    if len(tied2) == 1:
        return tied2[0], "tie broken by round 1 votes"
    return random.choice(tied2), "tie broken randomly"


def tally_for(rnd: int) -> dict:
    t = {l: 0 for l in LABELS}
    for c in state["votes"].get(rnd, {}).values():
        if c in t:
            t[c] += 1
    return t


async def save_results():
    url = os.getenv("MONGO_URL", "").strip()
    if not url or state["saved"]:
        return
    state["saved"] = True
    doc = {
        "session_id": state["session_id"],
        "finished_at": datetime.now(timezone.utc),
        "config": cfg,
        "roles": {k: v["role"] for k, v in state["players"].items()},
        "messages": state["messages"],
        "votes": {str(k): v for k, v in state["votes"].items()},
        "winner": state["winner"],
        "tie_rule": state["tie_rule"],
    }

    def _insert():
        from pymongo import MongoClient
        with MongoClient(url, serverSelectionTimeoutMS=3000) as client:
            client["experiment"]["sessions"].insert_one(doc)

    try:
        await asyncio.to_thread(_insert)
        log.info("Saved session %s to MongoDB", state["session_id"])
    except Exception as e:
        log.warning("Could not save to MongoDB: %s", e)


async def tick():
    now = time.time()
    phase = state["phase"]

    if phase == "waiting":
        if all(p["joined"] for p in state["players"].values()):
            start_chat(now)

    elif phase == "chat":
        for label, due in list(state["ai_pending"].items()):
            if now >= due and label not in state["ai_busy"]:
                del state["ai_pending"][label]
                if ai_msg_count(label) < AI_MAX_MSGS_PER_ROUND and now < state["phase_end"] - 2:
                    asyncio.create_task(ai_send_message(label))
        if now >= state["phase_end"]:
            state["phase"] = "vote"
            state["phase_start"] = now
            state["phase_end"] = now + float(cfg.get("vote_round_seconds", 30))
            state["ai_pending"] = {}
            rnd = state["round"]
            loop = asyncio.get_running_loop()
            for label in ai_labels():
                loop.call_later(random.uniform(2, 6),
                                lambda l=label, r=rnd: asyncio.ensure_future(ai_cast_vote(l, r)))

    elif phase == "vote":
        rnd = state["round"]
        if now >= state["phase_end"] or len(state["votes"][rnd]) == 3:
            if rnd < total_rounds():
                state["round"] += 1
                start_chat(now)
            else:
                state["phase"] = "results"
                state["winner"], state["tie_rule"] = compute_winner()
                await save_results()


@app.on_event("startup")
async def start_loop():
    # Log once whether the LLM works, so a bad/missing key is easy to spot.
    async def llm_check():
        if not (os.getenv("GEMINI_API_KEY", "").strip() or os.getenv("OPENAI_API_KEY", "").strip()):
            log.warning("LLM CHECK: no API key found -> AI uses scripted fallback replies")
            return
        out = await asyncio.to_thread(call_llm, "Reply with the single word: ok", "ping", 10)
        if out:
            log.info("LLM CHECK: OK (AI replies come from the LLM)")
        else:
            log.warning("LLM CHECK: FAILED -> AI uses scripted fallback replies (see error above)")
    asyncio.create_task(llm_check())

    async def loop():
        while True:
            try:
                await tick()
            except Exception:
                log.exception("tick failed")
            await asyncio.sleep(0.5)
    asyncio.create_task(loop())


# ---------------------------------------------------------------- API

class JoinReq(BaseModel):
    name: str = ""


class ChatReq(BaseModel):
    player: str
    text: str


class VoteReq(BaseModel):
    player: str
    candidate: str


@app.post("/join")
async def join_game(req: JoinReq):
    if state["phase"] != "waiting":
        raise HTTPException(status_code=400, detail="Session already running")
    free = [l for l, p in state["players"].items() if p["role"] == "human" and not p["joined"]]
    if not free:
        raise HTTPException(status_code=400, detail="Session full")
    label = random.choice(free)
    state["players"][label]["joined"] = True
    await tick()
    return {"player": label, "session_id": state["session_id"]}


@app.get("/state")
async def get_state():
    humans = [p for p in state["players"].values() if p["role"] == "human"]
    rnd = state["round"]
    return {
        "session_id": state["session_id"],
        "phase": state["phase"],
        "round": rnd,
        "total_rounds": total_rounds(),
        "remaining": max(0, int(state["phase_end"] - time.time())),
        # Only human slots are counted so the waiting room does not reveal AI players.
        "humans_joined": sum(1 for p in humans if p["joined"]),
        "humans_needed": len(humans),
        "messages": [{k: m[k] for k in ("round", "sender", "text")} for m in state["messages"]],
        "voted": list(state["votes"].get(rnd, {}).keys()),
        # Intermediate feedback: vote counts of finished rounds are shown.
        "round_tallies": {str(r): tally_for(r) for r in range(1, total_rounds() + 1)
                          if r < rnd or state["phase"] == "results"},
        "winner": state["winner"],
        "tie_rule": state["tie_rule"],
    }


@app.post("/chat")
async def send_chat(req: ChatReq):
    if state["phase"] != "chat":
        raise HTTPException(status_code=400, detail="Not in chat phase")
    p = state["players"].get(req.player)
    if not p or p["role"] != "human":
        raise HTTPException(status_code=400, detail="Unknown player")
    text = req.text.strip()[:400]
    if not text:
        raise HTTPException(status_code=400, detail="Empty message")
    add_message(req.player, text)
    return {"ok": True}


@app.post("/vote")
async def cast_vote(req: VoteReq):
    if state["phase"] != "vote":
        raise HTTPException(status_code=400, detail="Not in vote phase")
    if req.player not in state["players"] or req.candidate not in LABELS:
        raise HTTPException(status_code=400, detail="Invalid vote")
    state["votes"][state["round"]][req.player] = req.candidate
    await tick()
    return {"ok": True}


@app.get("/debug/llm")
async def debug_llm():
    """Open http://localhost:8000/debug/llm to check the AI connection (never shows the key)."""
    key = os.getenv("GEMINI_API_KEY", "").strip()
    reply = await asyncio.to_thread(call_llm, "Reply with one short friendly sentence.", "Say hello", 50)
    return {
        "gemini_key_found": bool(key),
        "gemini_key_length": len(key),
        "models_to_try": gemini_models(),
        "test_reply": reply or None,
        "working": bool(reply),
        "model_used": _llm_status["last_ok"],
        "last_error": _llm_status["last_error"],
    }


@app.post("/reset")
async def reset():
    reset_session()
    return {"ok": True, "session_id": state["session_id"]}
