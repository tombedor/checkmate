import io
import json
import os

import anthropic
import chess
import chess.pgn
from rich.progress import BarColumn, Progress, SpinnerColumn, TextColumn, TimeElapsedColumn

from src.db import get_conn

MODEL = "claude-haiku-4-5-20251001"

SYSTEM_PROMPT = """You are an expert chess coach creating educational study material.
Explain WHY a move is stronger than another in plain language a club player can understand.
Focus on the key idea — piece activity, tactics, king safety, pawn structure — not move sequences.
Be concise and insightful."""


def _uci_to_san(fen: str, uci: str) -> str:
    """Convert a UCI move string to SAN notation given a FEN position."""
    try:
        board = chess.Board(fen)
        move = chess.Move.from_uci(uci)
        return board.san(move)
    except Exception:
        return uci


def analyze_games_llm(limit: int = 100):
    """Run LLM analysis on games that have positions but no game_analysis entry."""
    client = anthropic.Anthropic(api_key=os.environ.get("ANTHROPIC_API_KEY"))

    conn = get_conn()
    cur = conn.cursor()

    # Games that have positions analyzed but no game_analysis yet
    rows = cur.execute("""
        SELECT g.id, g.white, g.black, g.user_color, g.white_elo, g.black_elo,
               g.result, g.user_result, g.time_control, g.eco, g.opening, g.pgn
        FROM games g
        WHERE EXISTS (SELECT 1 FROM positions p WHERE p.game_id = g.id)
          AND NOT EXISTS (SELECT 1 FROM game_analysis ga WHERE ga.game_id = g.id)
        ORDER BY g.instructiveness_score DESC NULLS LAST, g.date DESC
        LIMIT ?
    """, (limit,)).fetchall()
    conn.close()

    if not rows:
        print("No games to analyze with LLM.")
        return

    progress = Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        TextColumn("{task.completed}/{task.total} games"),
        TimeElapsedColumn(),
    )

    with progress:
        task_id = progress.add_task("LLM analysis", total=len(rows))
        for row in rows:
            game_id = row['id']
            user_color = row['user_color']
            opening = row['opening'] or 'Unknown Opening'
            eco = row['eco'] or ''
            user_result = row['user_result']
            time_control = row['time_control'] or '?'

            white = row['white']
            black = row['black']
            white_elo = row['white_elo'] or '?'
            black_elo = row['black_elo'] or '?'

            if user_color == 'white':
                username = white
                user_elo = white_elo
                opp_elo = black_elo
            else:
                username = black
                user_elo = black_elo
                opp_elo = white_elo

            # Fetch user's positions with eval deltas
            conn = get_conn()
            cur = conn.cursor()
            positions = cur.execute("""
                SELECT ply, move_number, side, fen, move_san, move_uci,
                       eval_cp, user_eval_delta_cp, best_move_uci, best_eval_cp, phase
                FROM positions
                WHERE game_id = ?
                  AND side = ?
                  AND user_eval_delta_cp IS NOT NULL
                ORDER BY ABS(user_eval_delta_cp) DESC
                LIMIT 5
            """, (game_id, user_color)).fetchall()
            conn.close()

            if not positions:
                # Insert minimal game_analysis entry
                conn = get_conn()
                cur = conn.cursor()
                cur.execute(
                    "INSERT OR IGNORE INTO game_analysis (game_id, llm_summary) VALUES (?, ?)",
                    (game_id, "No significant mistakes found.")
                )
                conn.commit()
                conn.close()
                progress.update(task_id, advance=1, description=f"LLM analysis [{game_id}]")
                continue

            # Build moments text
            moments_lines = []
            for pos in positions:
                move_num = pos['move_number']
                fen = pos['fen']
                move_san = pos['move_san']
                delta = pos['user_eval_delta_cp']
                best_uci = pos['best_move_uci']
                best_san = _uci_to_san(fen, best_uci) if best_uci else '?'
                phase = pos['phase']

                moments_lines.append(
                    f"Move {move_num} ({phase}): Played {move_san}, "
                    f"Engine recommends {best_san}, Cost: {delta} centipawns"
                )
                moments_lines.append(f"  FEN: {fen}")

            moments_text = "\n".join(moments_lines)

            prompt = f"""You are analyzing a chess game to create educational study material.

Game: {username} playing {user_color} ({user_elo}) vs opponent ({opp_elo})
Opening: {opening} ({eco}) | Result: {user_result} | Time control: {time_control}

Key moments (moves with largest evaluation drops for {username}):
{moments_text}

Each moment shows: move number, position FEN, what was played, what the engine recommends, centipawn cost.

Return JSON (no other text):
{{
  "summary": "<1-2 sentence game summary>",
  "turning_point_move": <int or null>,
  "turning_point_category": "<tactics|piece_coordination|king_safety|pawn_structure|endgame_technique|opening_error|time_pressure>",
  "phase_most_ground_lost": "<opening|middlegame|endgame>",
  "causal_root_move": <int or null>,
  "opening_deviation_move": <int or null>,
  "opening_principle_violated": "<str or null>",
  "key_moments": [
    {{
      "move_number": <int>,
      "user_move_san": "<str>",
      "better_move_san": "<str>",
      "concept": "<str>",
      "explanation": "<1-3 sentences: why the better move is better, in plain language>",
      "causal_connection": "<str or null: if this connects to an earlier mistake>"
    }}
  ]
}}

Include the 2-4 most instructive moments only. Focus on the why, not just listing mistakes."""

            try:
                response = client.messages.create(
                    model=MODEL,
                    max_tokens=1024,
                    system=[
                        {
                            "type": "text",
                            "text": SYSTEM_PROMPT,
                            "cache_control": {"type": "ephemeral"},
                        }
                    ],
                    messages=[
                        {"role": "user", "content": prompt}
                    ],
                )

                raw_text = response.content[0].text.strip()
                # Strip markdown code fences if present
                if raw_text.startswith("```"):
                    raw_text = raw_text.split("\n", 1)[-1]
                    raw_text = raw_text.rsplit("```", 1)[0].strip()

                # Parse JSON response
                try:
                    data = json.loads(raw_text)
                    llm_summary = data.get("summary", "")
                    turning_point_move = data.get("turning_point_move")
                    turning_point_category = data.get("turning_point_category")
                    phase_most_ground_lost = data.get("phase_most_ground_lost")
                    causal_root_move = data.get("causal_root_move")
                    opening_deviation_move = data.get("opening_deviation_move")
                    opening_principle_violated = data.get("opening_principle_violated")
                    key_moments = json.dumps(data.get("key_moments", []))
                except json.JSONDecodeError:
                    # Graceful fallback: store raw text in llm_summary
                    llm_summary = raw_text
                    turning_point_move = None
                    turning_point_category = None
                    phase_most_ground_lost = None
                    causal_root_move = None
                    opening_deviation_move = None
                    opening_principle_violated = None
                    key_moments = None

            except Exception as e:
                progress.console.print(f"[red]{game_id} LLM error:[/red] {e}")
                llm_summary = f"Error during analysis: {e}"
                turning_point_move = None
                turning_point_category = None
                phase_most_ground_lost = None
                causal_root_move = None
                opening_deviation_move = None
                opening_principle_violated = None
                key_moments = None

            # Store result
            conn = get_conn()
            cur = conn.cursor()
            cur.execute("""
                INSERT OR IGNORE INTO game_analysis
                (game_id, opening_deviation_move, opening_principle_violated,
                 phase_most_ground_lost, turning_point_move, turning_point_category,
                 causal_root_move, llm_summary, key_moments)
                VALUES (?,?,?,?,?,?,?,?,?)
            """, (
                game_id, opening_deviation_move, opening_principle_violated,
                phase_most_ground_lost, turning_point_move, turning_point_category,
                causal_root_move, llm_summary, key_moments,
            ))
            conn.commit()
            conn.close()

            progress.update(task_id, advance=1, description=f"LLM analysis [{game_id}]")


def explain_challenges_llm(limit: int = 100):
    """For each challenge without an explanation, call LLM to explain the solution.

    Puzzle positions are already selected mechanically by Stockfish eval_delta.
    The LLM's only job here is to explain WHY the best move is better than what
    the player played, and to label the concept.
    """
    client = anthropic.Anthropic(api_key=os.environ.get("ANTHROPIC_API_KEY"))

    conn = get_conn()
    cur = conn.cursor()
    rows = cur.execute("""
        SELECT c.id, c.move_number, c.fen, c.user_move_san,
               c.correct_move_san, c.eval_delta_cp, c.phase,
               g.user_color, g.opening, g.eco, g.time_control,
               p.top_lines, p.best_eval_cp, p.eval_cp
        FROM challenges c
        JOIN games g ON g.id = c.game_id
        LEFT JOIN positions p
            ON p.game_id = c.game_id
           AND p.move_number = c.move_number
           AND p.side = g.user_color
        WHERE c.explanation IS NULL
        ORDER BY c.priority DESC
        LIMIT ?
    """, (limit,)).fetchall()
    conn.close()

    if not rows:
        print("No challenges need explanation.")
        return

    progress = Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        TextColumn("{task.completed}/{task.total} puzzles"),
        TimeElapsedColumn(),
    )

    with progress:
        task_id = progress.add_task("Explaining puzzles", total=len(rows))
        for row in rows:
            challenge_id = row['id']
            fen = row['fen']
            user_move = row['user_move_san']
            best_move = row['correct_move_san']
            eval_delta = row['eval_delta_cp']
            phase = row['phase'] or 'middlegame'
            opening = row['opening'] or 'Unknown Opening'

            # Include Stockfish continuation lines if available
            engine_lines_text = ""
            if row['top_lines']:
                try:
                    top_lines = json.loads(row['top_lines'])
                    line_parts = []
                    for line in top_lines[:2]:
                        pv = line.get('pv', '')
                        cp = line.get('cp')
                        if pv:
                            ev = f"{cp:+d} cp" if cp is not None else ""
                            line_parts.append(f"  {pv[:40]} ({ev})" if ev else f"  {pv[:40]}")
                    if line_parts:
                        engine_lines_text = "\nEngine continuations:\n" + "\n".join(line_parts)
                except (json.JSONDecodeError, TypeError):
                    pass

            prompt = f"""Explain this chess puzzle to a student.

Position (FEN): {fen}
Phase: {phase} | Opening: {opening}
Student played: {user_move}
Best move: {best_move} (engine advantage gained: {eval_delta} centipawns){engine_lines_text}

Return JSON only:
{{
  "concept": "<one short label, e.g.: fork, pin, skewer, discovered_attack, back_rank, promotion, king_safety, pawn_structure, piece_coordination, endgame_technique, opening_principle, sacrifice, defensive_move>",
  "explanation": "<2-3 sentences: why {best_move} is stronger than {user_move}, in plain language>",
  "next_step": "<1 sentence: what the student should study or practice to improve at this type of position>"
}}"""

            try:
                response = client.messages.create(
                    model=MODEL,
                    max_tokens=512,
                    system=[
                        {
                            "type": "text",
                            "text": SYSTEM_PROMPT,
                            "cache_control": {"type": "ephemeral"},
                        }
                    ],
                    messages=[{"role": "user", "content": prompt}],
                )

                raw_text = response.content[0].text.strip()
                if raw_text.startswith("```"):
                    raw_text = raw_text.split("\n", 1)[-1].rsplit("```", 1)[0].strip()

                data = json.loads(raw_text)
                concept = data.get("concept", "")
                explanation = data.get("explanation", "")
                next_step = data.get("next_step", "")

            except json.JSONDecodeError:
                concept = ""
                explanation = raw_text
                next_step = ""
            except Exception as e:
                progress.console.print(f"[red]challenge {challenge_id} error:[/red] {e}")
                progress.update(task_id, advance=1)
                continue

            conn = get_conn()
            cur = conn.cursor()
            cur.execute("""
                UPDATE challenges
                SET concept = ?, concept_detail = ?, explanation = ?, next_step = ?
                WHERE id = ?
            """, (concept, concept, explanation, next_step, challenge_id))
            conn.commit()
            conn.close()

            progress.update(task_id, advance=1, description=f"Explained puzzle [{challenge_id}]")
