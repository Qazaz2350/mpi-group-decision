# AI Usage Log

## Tools and models used

| Phase | Tool / agent | Model |
|---|---|---|
| Part 1: initial scaffold | Google Gemini (chat, code copied manually into VS Code) | Gemini (web chat) |
| Part 2: debugging, AI-agent behaviour, fixes | Claude desktop app (agent with access to the project folder, screen view and Chrome/Postman) | Claude Opus 5.5 (`claude-opus-5-5`) |
| Runtime AI participant inside the app | Google Gemini API | `gemini-flash-lite-latest` (fallbacks: `gemini-3.8-flash`, `gemini-flash-latest`, `gemini-2.5-flash`) |

Workflow: generate code with the AI, run it locally with `docker compose up --build`, test as 2 humans in two browser tabs, describe what looked wrong to the AI, and repeat.

---

## Part 1: Google Gemini

### Prompt 1: Project structure & configuration
> Build a minimal folder structure and `config.yml` for a 3-player group decision web app (React frontend, Python FastAPI backend, Docker Compose) supporting 3 conditions (`3_humans`, `2_humans_1_ai`, `1_human_2_ais`) and configurable round timers.

### Prompt 2: FastAPI backend
> Generate the FastAPI backend (`main.py`, `requirements.txt`, `Dockerfile`) with anonymous player labels (Player A, B, C), randomized role assignment from `config.yml`, 2 rounds of timed chat and voting phases, AI agent chat/voting logic, and a final vote tally screen.

### Prompt 3: React frontend & Docker Compose
> Generate the React frontend (`App.js`, `index.js`, `public/index.html`, `package.json`, `Dockerfile`) and `docker-compose.yml` to run the frontend on port 3000 and backend on port 8000 with live polling and session reset.

---

## Part 2: Claude (Claude desktop app, Claude Opus 5.5)

All prompts are listed in order and copied as typed, with typos kept. The API key I pasted once is redacted.

### Prompt 4
> [attached: the assessment task description]
> in this task ai should reply according to discussion ? tell in short

Claude's answer: yes. Because of the blind condition, the AI must react to the real conversation like a human (LLM with chat history, typing delay, not answering every message, sensible voting).

### Prompt 5
> so 3 player 1 is ai and 2 are human and they discuss like real human

### Prompt 6
> i am coding in vs code please fix the code by controlling my screen

Claude looked at the screen, asked for access to the project folder, and edited the files directly. VS Code only allows click access, so it couldn't type in the editor.

### Prompt 7
> this is folder

Claude reviewed the code and found these problems:
- `gemini-2.5-flash` spent its small token budget on "thinking", so replies came back empty and the canned fallback was used.
- AI replies blocked the whole server.
- The waiting room showed "2/3" right away, which revealed the AI player.
- AI votes were random.
- There was no database.

Fixes:
- The backend was rewritten as an async loop with delayed, context-aware AI replies.
- AI votes now come from the LLM based on the chat.
- Tie-break rule: final-round votes decide, then round 1 votes, then random.
- Round 1 results are shown during round 2.
- Finished sessions are saved to MongoDB.
- Frontend: the session is kept per browser tab, and the player's vote is shown.
- The README was updated.

### Prompt 8
> but i notice ai never give any suggestion like what type of leader he wants
> and also he said i am agree with player b
> but playder b didnt send any messge
> i want he give proper anwer like real convsersation\

Fixes:
- Each AI gets its own view of what makes a good Decision Maker (for example calm, decisive, fair, has a plan).
- The prompt forbids referring to messages that don't exist.
- Fallback lines only mention players who actually spoke.
- A startup "LLM CHECK" log line was added.

### Prompt 9
> docker compose up --build

### Prompt 10
> please test my api here
> [API key - redacted]

Claude didn't enter the key itself (it isn't allowed to type API keys into websites). It set up the Gemini request in Postman so I could paste the key.

### Prompt 11
> ok open i i just add api by my self

### Prompt 12
> 404 error

Finding: `gemini-2.5-flash` is no longer available to new users. Changed the default model to `gemini-3.8-flash`.

### Prompt 13
> still not giving answer
> ai said he should calm
> and i say calm is not enough
> but ai reply something differnt and not answer to my qestion
> he still looks like bot

Fixes:
- The prompt now gives the AI the latest message explicitly and tells it to answer questions first and take disagreement seriously.
- The AI always replies when it's asked something, mentioned, or contradicted.
- Gemini tries backup models.
- `/state` polling lines are hidden from the log so errors are visible.

### Prompt 14
> see model is not working

Finding in Postman: HTTP 503 "model is currently experiencing high demand". Added a retry and switch to the next model on 503/429/500.

### Prompt 15
> webiste main bi thk kro so i can check it

Claude switched the model in the Postman request. `gemini-flash-lite-latest` returned 200 OK, so it was set as the default model in `docker-compose.yml`.

### Prompt 16
> so u find the code write ?
> with working model?

### Prompt 17
> [screenshot of the chat: the AI still sends scripted fallback lines]
> see
> first u need to tell what he think
> and read other player messgae and comment on it
> and if someone ask question to his answer , he reply it to
> and if some again ask his opinien he shloud give
> if someone oppsite it it reply him too
>
> and all other imp thinks so he look like real

The screenshot showed fallback lines, so Gemini wasn't reachable from inside Docker. Added a `GET /debug/llm` check page (key found, test reply, last error) and fixed the grammar in the fallback lines.

### Prompt 18
> so now every think is good?

### Prompt 19
> please do it

Added `.gitignore` (keeps `.env` out of the public repo), `.env.example`, and this complete AI usage log.
