# 3-Player Group Decision App

A 3-player group decision experiment built with React, FastAPI, MongoDB and Docker Compose. Players join anonymously as `Player A`, `Player B` and `Player C`. They discuss for 2 timed rounds, vote after each round, and elect a Decision Maker.

## Run

1. Start Docker Desktop.
2. Copy `.env.example` to `.env` and put your Gemini key in it (`GEMINI_API_KEY=...`). Without a key, the AI agents use short scripted lines. To check the AI connection, open http://localhost:8000/debug/llm (it never shows the key).
3. Run `docker compose up --build` and open http://localhost:3000.
4. To test several humans on one machine, open one browser **tab per human**. Each tab keeps its own player.
5. Stop with `docker compose down`.

## Switch conditions

Edit `config.yml`, then click **Start new session** on the results screen (or restart the backend):

```yaml
condition: "2_humans_1_ai"   # 3_humans | 2_humans_1_ai | 1_human_2_ais
chat_round_seconds: 60
vote_round_seconds: 30
total_rounds: 2
```

You can also list `participants:` with `type: human|ai` explicitly (see the comments in `config.yml`).

## Design decisions

- **Blind condition:** AI and human slots are randomly assigned to labels A/B/C. The waiting room counts only human slots, so it doesn't reveal that AI players are "already there". The UI never shows participant types.
- **AI behavior:** AI agents read the whole conversation (both rounds) and reply through Gemini (`gemini-flash-lite-latest` by default because it is fast and was available when other models were overloaded; set `GEMINI_MODEL` to change it. If a model is busy (503) the backend retries and falls back to other Gemini models), with a persona prompt to act like a casual human participant. To feel human, they:
  - wait 3–8 s before replying, as if typing
  - don't answer every message (85% chance after a human, 50% after the other AI, so in `1_human_2_ais` the two AIs also talk to each other)
  - send at most 4 messages per round
  - open the conversation themselves if the room is silent for about 10 s
  - LLM calls run off the event loop so they never block the other players.
- **AI voting:** the AI asks the LLM whom to vote for based on the discussion. Fallback: the player mentioned most often in the chat.
- **Intermediate feedback:** round 1 vote counts are shown during round 2.
- **Winner and ties:** final-round votes decide. A tie is broken by round 1 votes among the tied players, then randomly. The rule used is shown on the results screen.
- **Missing votes:** a voting phase ends when all 3 have voted or the timer runs out. Players who didn't vote are skipped.
- **Storage:** game state is kept in memory (one session at a time, simple and fast). Every finished session (config, roles, messages, votes, winner) is saved to MongoDB, in `experiment.sessions`.
- **Real-time updates:** the frontend polls `/state` every second instead of using WebSockets. This is simpler and fine for 3 users within the time limit.

## Trade-offs / not done

- Only one session at a time (no parallel groups)
- No authentication
- Polling instead of WebSockets
