import React, { useEffect, useRef, useState } from "react";

const API = process.env.REACT_APP_API_URL || "http://localhost:8000";
const LABELS = ["Player A", "Player B", "Player C"];

// sessionStorage is per browser tab, so you can open 2-3 tabs to test
// several humans, and a page refresh keeps your player.
const loadSaved = () => {
    try {
        return JSON.parse(sessionStorage.getItem("player") || "null");
    } catch (e) {
        return null;
    }
};

export default function App() {
    const [me, setMe] = useState(loadSaved()); // { player, session_id }
    const [text, setText] = useState("");
    const [game, setGame] = useState(null);
    const [error, setError] = useState("");
    const [myVote, setMyVote] = useState({}); // round -> candidate
    const chatEnd = useRef(null);

    const saveMe = (value) => {
        setMe(value);
        try {
            if (value) sessionStorage.setItem("player", JSON.stringify(value));
            else sessionStorage.removeItem("player");
        } catch (e) { }
    };

    useEffect(() => {
        const load = async () => {
            try {
                const res = await fetch(`${API}/state`);
                if (res.ok) {
                    setGame(await res.json());
                    setError("");
                }
            } catch (e) {
                setError("Cannot reach the server...");
            }
        };
        load();
        const id = setInterval(load, 1000);
        return () => clearInterval(id);
    }, []);

    // A new session was started on the server -> forget the old player.
    useEffect(() => {
        if (game && me && me.session_id !== game.session_id) {
            saveMe(null);
            setMyVote({});
        }
    }, [game, me]);

    const msgCount = game ? game.messages.length : 0;
    useEffect(() => {
        if (chatEnd.current) chatEnd.current.scrollIntoView({ behavior: "smooth" });
    }, [msgCount]);

    const post = async (path, body) => {
        const res = await fetch(`${API}${path}`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(body || {}),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(data.detail || "Request failed");
        return data;
    };

    const joinGame = async () => {
        try {
            const data = await post("/join", {});
            saveMe({ player: data.player, session_id: data.session_id });
        } catch (e) {
            setError(e.message);
        }
    };

    const sendMsg = async (e) => {
        e.preventDefault();
        if (!text.trim() || !me) return;
        try {
            await post("/chat", { player: me.player, text });
            setText("");
        } catch (err) {
            setError(err.message);
        }
    };

    const castVote = async (candidate) => {
        if (!me) return;
        try {
            await post("/vote", { player: me.player, candidate });
            setMyVote((v) => ({ ...v, [game.round]: candidate }));
        } catch (e) {
            setError(e.message);
        }
    };

    const resetGame = async () => {
        await post("/reset");
        saveMe(null);
        setMyVote({});
    };

    if (!game) return <div style={styles.page}>Connecting to backend...</div>;

    const player = me && me.session_id === game.session_id ? me.player : null;
    const tallies = Object.entries(game.round_tallies || {});

    const Tally = ({ round, tally }) => (
        <div style={styles.box}>
            <strong>Round {round} votes</strong>
            <div>
                {LABELS.map((l) => (
                    <span key={l} style={{ marginRight: 16 }}>
                        {l}: {tally[l]}
                    </span>
                ))}
            </div>
        </div>
    );

    return (
        <div style={styles.page}>
            <h2>Group Decision Study</h2>
            {player && (
                <p>
                    You are <strong>{player}</strong>
                </p>
            )}
            {error && <p style={{ color: "crimson" }}>{error}</p>}

            {game.phase === "waiting" && (
                <div>
                    {!player ? (
                        <button onClick={joinGame} style={styles.btn}>
                            Join session
                        </button>
                    ) : (
                        <p>Waiting room: the study starts when all participants have joined.</p>
                    )}
                    <p style={{ color: "#666" }}>
                        Participants joined: {game.humans_joined}/{game.humans_needed}
                    </p>
                </div>
            )}

            {game.phase !== "waiting" && !player && game.phase !== "results" && (
                <p>A session is already running. Please wait until it finishes.</p>
            )}

            {game.phase === "chat" && (
                <div>
                    <p>
                        <strong>
                            Round {game.round} of {game.total_rounds}: Discussion
                        </strong>{" "}
                        — {game.remaining}s left
                    </p>
                    <p>Discuss who among you three should be the Decision Maker.</p>
                    {tallies.map(([r, t]) => (
                        <Tally key={r} round={r} tally={t} />
                    ))}
                    <div style={styles.chat}>
                        {game.messages.map((m, i) => (
                            <div key={i} style={{ marginBottom: 6, opacity: m.round === game.round ? 1 : 0.55 }}>
                                <strong>{m.sender === player ? `${m.sender} (you)` : m.sender}:</strong> {m.text}
                            </div>
                        ))}
                        <div ref={chatEnd} />
                    </div>
                    {player && (
                        <form onSubmit={sendMsg} style={{ display: "flex", gap: 8 }}>
                            <input
                                value={text}
                                onChange={(e) => setText(e.target.value)}
                                placeholder="Type your message..."
                                maxLength={400}
                                style={{ flex: 1, padding: 8 }}
                                autoFocus
                            />
                            <button type="submit" style={styles.btn}>
                                Send
                            </button>
                        </form>
                    )}
                </div>
            )}

            {game.phase === "vote" && (
                <div>
                    <p>
                        <strong>
                            Round {game.round} of {game.total_rounds}: Vote
                        </strong>{" "}
                        — {game.remaining}s left
                    </p>
                    <p>Who should be the Decision Maker?</p>
                    {player &&
                        LABELS.map((cand) => (
                            <button
                                key={cand}
                                onClick={() => castVote(cand)}
                                style={{
                                    ...styles.btn,
                                    marginRight: 8,
                                    background: myVote[game.round] === cand ? "#2d6cdf" : "#eee",
                                    color: myVote[game.round] === cand ? "white" : "black",
                                }}
                            >
                                {cand}
                                {cand === player ? " (you)" : ""}
                            </button>
                        ))}
                    <p style={{ color: "#666" }}>
                        {myVote[game.round] ? `You voted for ${myVote[game.round]}. ` : ""}
                        {game.voted.length}/3 votes in.
                    </p>
                </div>
            )}

            {game.phase === "results" && (
                <div>
                    <h3>Final result</h3>
                    <p style={{ fontSize: 20 }}>
                        Decision Maker: <strong>{game.winner}</strong>
                        {game.winner === player ? " (you)" : ""}
                    </p>
                    <p style={{ color: "#666" }}>Rule: {game.tie_rule}</p>
                    {tallies.map(([r, t]) => (
                        <Tally key={r} round={r} tally={t} />
                    ))}
                    <button onClick={resetGame} style={styles.btn}>
                        Start new session
                    </button>
                </div>
            )}
        </div>
    );
}

const styles = {
    page: { maxWidth: 680, margin: "30px auto", fontFamily: "sans-serif", padding: 16 },
    btn: { padding: "8px 14px", cursor: "pointer", border: "1px solid #ccc", borderRadius: 6 },
    chat: {
        border: "1px solid #ccc",
        borderRadius: 6,
        padding: 12,
        height: 260,
        overflowY: "auto",
        marginBottom: 10,
    },
    box: { background: "#f5f5f5", padding: 8, borderRadius: 6, marginBottom: 8 },
};
