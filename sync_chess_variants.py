#!/usr/bin/env python3
"""
Sincronizza automaticamente le partite recenti su Chess.com con index.html,
senza MAI cancellare o sovrascrivere nodi esistenti in DEFAULT_DATA.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import Any, Optional

import chess
import chess.engine
import chess.pgn
import requests

# ==============================================================================
# CONFIGURAZIONE UTENTE
# ==============================================================================
CHESSCOM_USERNAME = "ilValec"  # <-- Inserisci qui il tuo username Chess.com (o usa --username)
DAYS_BACK = 14          # Numero di giorni indietro da controllare
BLUNDER_THRESHOLD_CP = 80   # Soglia errore in centipawn (> 80 cp -> correzione Stockfish)
MAX_FULL_MOVES = 12         # Regola: 1 turno = 1 singola mossa fino a mossa 12 compresa
STOCKFISH_PATH = ""     # Lascia vuoto per auto-rilevamento, oppure specifica il path di stockfish.exe

BASE_DIR = Path(__file__).resolve().parent
INDEX_HTML_PATH = BASE_DIR / "index.html"
PROCESSED_GAMES_PATH = BASE_DIR / "processed_games.json"

USER_AGENT = "ChessOpeningTreeSync/1.0 (local-personal-tool)"

PIECE_IT_MAP = {
    "N": "C",
    "B": "A",
    "R": "T",
    "Q": "D",
    "K": "R",
}

PIECE_NAMES_IT = {
    chess.PAWN: "Pedone",
    chess.KNIGHT: "Cavallo",
    chess.BISHOP: "Alfiere",
    chess.ROOK: "Torre",
    chess.QUEEN: "Donna",
    chess.KING: "Re",
}


def describe_move_it(board_before: chess.Board, move: chess.Move) -> str:
    """Genera un commento breve e preciso in italiano per la mossa."""
    san = board_before.san(move)
    if san.startswith("O-O-O"):
        return "Arrocco lungo"
    if san.startswith("O-O"):
        return "Arrocco corto"
    board_after = board_before.copy()
    board_after.push(move)
    is_check = board_after.is_check()
    is_capture = board_before.is_capture(move)
    dest = chess.square_name(move.to_square)
    piece = board_before.piece_at(move.from_square)
    ptype = piece.piece_type if piece else chess.PAWN
    if is_check and is_capture:
        return f"Cattura in {dest} con scacco"
    if is_check:
        return f"Scacco in {dest}"
    if is_capture:
        return f"Cattura in {dest}"
    if ptype == chess.PAWN:
        return f"Spinta in {dest}"
    pname = PIECE_NAMES_IT.get(ptype, "Pezzo")
    if ptype in (chess.KNIGHT, chess.BISHOP):
        return f"Sviluppo {pname} in {dest}"
    return f"{pname} in {dest}"


def san_en_to_it(san: str) -> str:
    """Converte una mossa SAN inglese (es. Nf3, Qxd5+, O-O) in notazione italiana."""
    if san.startswith("O-O"):
        return san
    out = []
    for ch in san:
        if ch in PIECE_IT_MAP:
            out.append(PIECE_IT_MAP[ch])
        else:
            out.append(ch)
    return "".join(out)


def find_stockfish_binary() -> Optional[str]:
    """Cerca il binario Stockfish in configurazione, PATH o cartelle standard Windows."""
    if STOCKFISH_PATH and Path(STOCKFISH_PATH).is_file():
        return STOCKFISH_PATH

    for candidate in ("stockfish", "stockfish.exe", "/usr/games/stockfish", "/usr/bin/stockfish", "/usr/local/bin/stockfish"):
        found = shutil.which(candidate) if not candidate.startswith("/") else (candidate if Path(candidate).is_file() else None)
        if found:
            return found

    search_roots = [
        Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WinGet" / "Packages",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Programs",
        Path(os.environ.get("ProgramFiles", "")),
        Path("C:/stockfish"),
        BASE_DIR,
    ]
    for root in search_roots:
        if not root or not root.exists():
            continue
        for exe in root.rglob("*stockfish*.exe"):
            if exe.is_file():
                return str(exe)
    return None


def extract_default_data_span(html_text: str) -> tuple[int, int]:
    """Individua gli indici [start, end) dell'oggetto JS `const DEFAULT_DATA = { ... };`."""
    marker = re.search(r"const\s+DEFAULT_DATA\s*=\s*\{", html_text)
    if not marker:
        raise ValueError("Impossibile trovare `const DEFAULT_DATA = {` in index.html")
    brace_start = html_text.index("{", marker.start())
    depth = 0
    in_str = False
    quote_char = ""
    escaped = False
    for idx in range(brace_start, len(html_text)):
        ch = html_text[idx]
        if escaped:
            escaped = False
            continue
        if in_str:
            if ch == "\\":
                escaped = True
            elif ch == quote_char:
                in_str = False
        else:
            if ch in ('"', "'", "`"):
                in_str = True
                quote_char = ch
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return brace_start, idx + 1
    raise ValueError("Graffe non bilanciate in DEFAULT_DATA")


def js_object_to_json(js_text: str) -> Any:
    """Converte l'oggetto JS literal DEFAULT_DATA in dict Python senza toccare le stringhe."""
    out: list[str] = []
    i = 0
    n = len(js_text)
    while i < n:
        ch = js_text[i]
        if ch == '"':
            j = i + 1
            while j < n:
                if js_text[j] == "\\":
                    j += 2
                    continue
                if js_text[j] == '"':
                    j += 1
                    break
                j += 1
            out.append(js_text[i:j])
            i = j
        elif ch.isalpha() or ch == "_":
            j = i + 1
            while j < n and (js_text[j].isalnum() or js_text[j] == "_"):
                j += 1
            ident = js_text[i:j]
            k = j
            while k < n and js_text[k] in " \t\r\n":
                k += 1
            if k < n and js_text[k] == ":":
                out.append(f'"{ident}"')
            else:
                out.append(ident)
            i = j
        else:
            out.append(ch)
            i += 1
    return json.loads("".join(out))


def serialize_node(node: dict[str, Any], indent: int) -> str:
    """Serializza un nodo nel formato JS esatto di index.html."""
    pad = " " * indent
    lines = [
        f"{pad}{{",
        f'{pad}  id: {json.dumps(node["id"], ensure_ascii=False)},',
        f'{pad}  situation: {json.dumps(node["situation"], ensure_ascii=False)},',
        f'{pad}  myMove: {json.dumps(node["myMove"], ensure_ascii=False)},',
        f'{pad}  summary: {json.dumps(node["summary"], ensure_ascii=False)},',
        f'{pad}  sequence: {json.dumps(node.get("sequence", ""), ensure_ascii=False)},',
        f'{pad}  tag: {json.dumps(node.get("tag", "PARTITA"), ensure_ascii=False)},',
        f'{pad}  tagType: {json.dumps(node.get("tagType", "blue"), ensure_ascii=False)},',
    ]
    children = node.get("children", [])
    if not children:
        lines.append(f"{pad}  children: []")
    else:
        lines.append(f"{pad}  children: [")
        for idx, child in enumerate(children):
            child_str = serialize_node(child, indent + 4)
            if idx < len(children) - 1:
                child_str += ","
            lines.append(child_str)
        lines.append(f"{pad}  ]")
    lines.append(f"{pad}}}")
    return "\n".join(lines)


def serialize_default_data(data: dict[str, Any]) -> str:
    """Serializza l'intero oggetto DEFAULT_DATA."""
    parts = ["{"]
    for side_idx, side in enumerate(("white", "black")):
        root = data[side]
        parts.append(f"      {side}: {{")
        parts.append(f'        id: {json.dumps(root["id"], ensure_ascii=False)},')
        parts.append(f'        situation: {json.dumps(root["situation"], ensure_ascii=False)},')
        parts.append(f'        myMove: {json.dumps(root["myMove"], ensure_ascii=False)},')
        parts.append(f'        summary: {json.dumps(root["summary"], ensure_ascii=False)},')
        parts.append(f'        sequence: {json.dumps(root.get("sequence", ""), ensure_ascii=False)},')
        parts.append(f'        tag: {json.dumps(root.get("tag", "SELEZIONA MOSSA"), ensure_ascii=False)},')
        parts.append(f'        tagType: {json.dumps(root.get("tagType", "emerald"), ensure_ascii=False)},')
        parts.append("        children: [")
        children = root.get("children", [])
        for idx, child in enumerate(children):
            c_str = serialize_node(child, 10)
            if idx < len(children) - 1:
                c_str += ","
            parts.append(c_str)
        parts.append("        ]")
        parts.append("      }" + ("," if side_idx == 0 else ""))
    parts.append("    }")
    return "\n".join(parts)


def collect_all_ids(node: dict[str, Any], out: set[str]) -> None:
    out.add(node["id"])
    for ch in node.get("children", []):
        collect_all_ids(ch, out)


def unique_id(base: str, used_ids: set[str]) -> str:
    clean = re.sub(r"[^a-z0-9_-]+", "-", base.lower()).strip("-")
    if not clean:
        clean = "node"
    candidate = clean
    n = 2
    while candidate in used_ids:
        candidate = f"{clean}-{n}"
        n += 1
    used_ids.add(candidate)
    return candidate


def extract_move_token(text: str) -> str:
    """Estrae il prefisso mossa normalizzato (es. '3...Cf6', '4.Ac4') da situation/myMove."""
    m = re.match(r"^(?:Ramo\s+)?([0-9]+\.(?:\.\.\.)?[^\s(!?,]+)", text.strip())
    if m:
        return m.group(1).rstrip("!?+#")
    return ""


def fetch_recent_games(username: str, days_back: int) -> list[dict[str, Any]]:
    """Scarica le partite recenti dell'utente dalle API pubbliche di Chess.com."""
    headers = {"User-Agent": USER_AGENT}
    archives_url = f"https://api.chess.com/pub/player/{username.lower()}/games/archives"
    resp = requests.get(archives_url, headers=headers, timeout=20)
    if resp.status_code == 404:
        raise ValueError(f"Utente Chess.com '{username}' non trovato (404).")
    resp.raise_for_status()
    archives = resp.json().get("archives", [])
    if not archives:
        return []

    cutoff_ts = int((datetime.now(timezone.utc) - timedelta(days=days_back)).timestamp())
    games: list[dict[str, Any]] = []
    # Controlla gli ultimi 2 archivi mensili per coprire eventuali cambi mese
    for arch_url in reversed(archives[-2:]):
        r = requests.get(arch_url, headers=headers, timeout=20)
        r.raise_for_status()
        for g in r.json().get("games", []):
            if g.get("rules", "chess") != "chess":
                continue
            if g.get("end_time", 0) >= cutoff_ts and g.get("pgn"):
                games.append(g)
    games.sort(key=lambda g: g.get("end_time", 0))
    return games


def score_to_cp(score: chess.engine.PovScore, perspective: chess.Color) -> int:
    pov = score.pov(perspective)
    if pov.is_mate():
        mate_in = pov.mate() or 0
        return 10000 - abs(mate_in) * 10 if mate_in > 0 else -10000 + abs(mate_in) * 10
    return pov.score() or 0


def analyze_game_steps(
    game_data: dict[str, Any],
    username: str,
    engine: Optional[chess.engine.SimpleEngine],
) -> tuple[str, list[dict[str, Any]], Optional[str]]:
    """
    Estrae i passi atomici fino a mossa 9.
    Ritorna (color_str, steps, correction_note).
    """
    white_user = game_data.get("white", {}).get("username", "").lower()
    black_user = game_data.get("black", {}).get("username", "").lower()
    uname = username.lower()
    if uname == white_user:
        user_color = chess.WHITE
        color_str = "white"
    elif uname == black_user:
        user_color = chess.BLACK
        color_str = "black"
    else:
        raise ValueError("Username non trovato nella partita")

    pgn_game = chess.pgn.read_game(io.StringIO(game_data["pgn"]))
    if pgn_game is None:
        return color_str, [], None

    board = pgn_game.board()
    moves_list = list(pgn_game.mainline_moves())
    max_plies = MAX_FULL_MOVES * 2

    italian_plies: list[tuple[int, chess.Color, str, str]] = []  # (fullmove, turn, tok, summary_extra)
    correction_note: Optional[str] = None
    corrected = False

    ply_idx = 0
    while ply_idx < max_plies:
        turn = board.turn
        fullmove = board.fullmove_number

        if not corrected and ply_idx < len(moves_list):
            move = moves_list[ply_idx]
            if move not in board.legal_moves:
                break
            san_en = board.san(move)
            san_it = san_en_to_it(san_en)
            extra = ""

            if engine is not None and turn == user_color:
                info_before = engine.analyse(board, chess.engine.Limit(time=0.08))
                best_move = info_before.get("pv", [None])[0]
                cp_before = score_to_cp(info_before["score"], user_color)

                board.push(move)
                info_after = engine.analyse(board, chess.engine.Limit(time=0.08))
                cp_after = score_to_cp(info_after["score"], user_color)
                board.pop()

                loss = cp_before - cp_after
                if best_move is not None and best_move != move and loss > BLUNDER_THRESHOLD_CP:
                    best_san_it = san_en_to_it(board.san(best_move))
                    prefix = f"{fullmove}." if turn == chess.WHITE else f"{fullmove}..."
                    correction_note = (
                        f"Mossa {prefix}{san_it} (perdita ~{loss} cp) corretta con Stockfish -> {prefix}{best_san_it}"
                    )
                    extra = (
                        f"Correzione motore (evita {prefix}{san_it}, -{loss} cp): "
                        f"gioca {prefix}{best_san_it}!"
                    )
                    move = best_move
                    san_it = best_san_it
                    corrected = True

            move_desc = describe_move_it(board, move)
            board.push(move)
            prefix = f"{fullmove}." if turn == chess.WHITE else f"{fullmove}..."
            italian_plies.append((fullmove, turn, f"{prefix}{san_it}", extra, move_desc))
            ply_idx += 1
        elif corrected and engine is not None:
            res = engine.play(board, chess.engine.Limit(time=0.08))
            if res.move is None:
                break
            san_it = san_en_to_it(board.san(res.move))
            move_desc = describe_move_it(board, res.move)
            board.push(res.move)
            prefix = f"{fullmove}." if turn == chess.WHITE else f"{fullmove}..."
            italian_plies.append((fullmove, turn, f"{prefix}{san_it}", "Prosegue linea migliore Stockfish.", move_desc))
            ply_idx += 1
        else:
            break

    # Costruisci coppie atomiche (situation = mossa avversario, myMove = tua mossa)
    steps: list[dict[str, Any]] = []
    if user_color == chess.WHITE:
        # Salta 1.e4 se e' gia' il nodo w-root, oppure gestisci 1.X diverso da e4
        start_i = 1 if (italian_plies and italian_plies[0][2] == "1.e4") else 0
        if start_i == 1:
            i = 1
            while i + 1 < len(italian_plies):
                opp_tok = italian_plies[i][2]
                opp_desc = italian_plies[i][4]
                my_tok = italian_plies[i + 1][2]
                extra = italian_plies[i + 1][3]
                steps.append({"opp": opp_tok, "opp_desc": opp_desc, "my": my_tok, "extra": extra})
                i += 2
        else:
            # Apertura diversa da 1.e4: crea passo iniziale 1.X 1...Y 2.Z!
            if len(italian_plies) >= 3:
                opp_tok = f"{italian_plies[0][2]} {italian_plies[1][2]}"
                opp_desc = italian_plies[1][4]
                my_tok = italian_plies[2][2]
                steps.append({"opp": opp_tok, "opp_desc": opp_desc, "my": my_tok, "extra": italian_plies[2][3]})
                i = 3
                while i + 1 < len(italian_plies):
                    steps.append({"opp": italian_plies[i][2], "opp_desc": italian_plies[i][4], "my": italian_plies[i + 1][2], "extra": italian_plies[i + 1][3]})
                    i += 2
    else:
        i = 0
        while i + 1 < len(italian_plies):
            opp_tok = italian_plies[i][2]
            opp_desc = italian_plies[i][4]
            my_tok = italian_plies[i + 1][2]
            extra = italian_plies[i + 1][3]
            steps.append({"opp": opp_tok, "opp_desc": opp_desc, "my": my_tok, "extra": extra})
            i += 2

    return color_str, steps, correction_note


def insert_steps_into_tree(
    root: dict[str, Any],
    color_str: str,
    steps: list[dict[str, Any]],
    used_ids: set[str],
    game_url: str,
) -> int:
    """Inserisce SOLO i nodi mancanti senza modificare o duplicare quelli esistenti."""
    if not steps:
        return 0

    curr = root
    added_count = 0
    seq_acc: list[str] = []

    for idx, step in enumerate(steps):
        opp_tok = step["opp"]
        my_tok = step["my"]
        extra = step["extra"]
        seq_acc.append(f"{opp_tok} {my_tok}")
        opp_key = extract_move_token(opp_tok)
        my_key = extract_move_token(my_tok)

        matched = None
        for ch in curr.get("children", []):
            ch_opp = extract_move_token(ch.get("situation", ""))
            ch_my = extract_move_token(ch.get("myMove", ""))
            if ch_opp == opp_key and (not ch_my or not my_key or ch_my == my_key):
                matched = ch
                break

        if matched is not None:
            curr = matched
            continue

        # Aggiungi il nuovo nodo atomico (senza toccare nodi esistenti)
        prefix = "w-auto" if color_str == "white" else "b-auto"
        node_id = unique_id(f"{prefix}-{opp_key}-{my_key}", used_ids)
        summary = extra if extra else f"Linea importata da Chess.com ({game_url.split('/')[-1]})."
        opp_desc = step.get("opp_desc") or "Sviluppo"
        new_node = {
            "id": node_id,
            "situation": f"{opp_tok} ({opp_desc})",
            "myMove": f"{my_tok}!",
            "summary": summary,
            "sequence": f"{opp_tok} {my_tok}!",
            "tag": "CORREZIONE MOTORE" if extra and "Correzione motore" in extra else "DA PARTITA CHESS.COM",
            "tagType": "rose" if extra and "Correzione motore" in extra else "blue",
            "children": [],
        }
        curr.setdefault("children", []).append(new_node)
        curr = new_node
        added_count += 1

    return added_count


def load_processed_games() -> dict[str, Any]:
    if PROCESSED_GAMES_PATH.exists():
        return json.loads(PROCESSED_GAMES_PATH.read_text(encoding="utf-8"))
    return {"processed_urls": []}


def save_processed_games(data: dict[str, Any]) -> None:
    PROCESSED_GAMES_PATH.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description="Sincronizza partite Chess.com con index.html")
    parser.add_argument("--username", default=CHESSCOM_USERNAME or os.environ.get("CHESSCOM_USERNAME", ""))
    parser.add_argument("--days", type=int, default=DAYS_BACK)
    parser.add_argument("--no-push", action="store_true", help="Non eseguire git commit/push automatico")
    args = parser.parse_args()

    username = args.username.strip()
    if not username:
        print("ERRORE: Specifica il tuo username Chess.com in CHESSCOM_USERNAME o con --username <nome>.")
        return 2

    if not INDEX_HTML_PATH.exists():
        print(f"ERRORE: File non trovato: {INDEX_HTML_PATH}")
        return 1

    if not args.no_push:
        pull_res = subprocess.run(
            ["git", "pull", "--rebase", "--autostash", "origin", "main"],
            cwd=BASE_DIR,
            check=False,
        )
        if pull_res.returncode != 0:
            subprocess.run(["git", "rebase", "--abort"], cwd=BASE_DIR, check=False)

    html_text = INDEX_HTML_PATH.read_text(encoding="utf-8")
    span_start, span_end = extract_default_data_span(html_text)
    default_data = js_object_to_json(html_text[span_start:span_end])

    used_ids: set[str] = set()
    collect_all_ids(default_data["white"], used_ids)
    collect_all_ids(default_data["black"], used_ids)

    sf_bin = find_stockfish_binary()
    engine: Optional[chess.engine.SimpleEngine] = None
    if sf_bin:
        print(f"Stockfish rilevato: {sf_bin}")
        engine = chess.engine.SimpleEngine.popen_uci(sf_bin)
    else:
        print("ATTENZIONE: Stockfish non trovato, importazione senza correzione errori motore.")

    processed = load_processed_games()
    processed_set = set(processed.get("processed_urls", []))

    try:
        games = fetch_recent_games(username, args.days)
        print(f"Partite trovate negli ultimi {args.days} giorni per '{username}': {len(games)}")

        total_added_nodes = 0
        added_lines: list[str] = []

        for g in games:
            g_url = g.get("url", "")
            if g_url in processed_set:
                continue

            color_str, steps, corr = analyze_game_steps(g, username, engine)
            added = insert_steps_into_tree(default_data[color_str], color_str, steps, used_ids, g_url)
            processed_set.add(g_url)

            if added > 0:
                total_added_nodes += added
                seq_preview = " ".join(f"{s['opp']} {s['my']}" for s in steps)
                line_info = f"[{color_str.upper()}] +{added} nodi | {seq_preview}"
                if corr:
                    line_info += f" | {corr}"
                added_lines.append(line_info)

        processed["processed_urls"] = sorted(processed_set)
        save_processed_games(processed)

        if total_added_nodes > 0:
            new_default_data = serialize_default_data(default_data)
            new_html = html_text[:span_start] + new_default_data + html_text[span_end:]
            new_ver = f"v93_auto_sync_{datetime.now().strftime('%Y%m%d_%H%M')}"
            new_html = re.sub(
                r"localStorage\.getItem\('chess_tree_version'\)\s*!==\s*'[^']+'",
                f"localStorage.getItem('chess_tree_version') !== '{new_ver}'",
                new_html,
            )
            new_html = re.sub(
                r"localStorage\.setItem\('chess_tree_version',\s*'[^']+'\)",
                f"localStorage.setItem('chess_tree_version', '{new_ver}')",
                new_html,
            )
            now_str = datetime.now().strftime("%d/%m/%Y %H:%M")
            new_html = re.sub(
                r'<span id="last-updated-text">[^<]*</span>',
                f'<span id="last-updated-text">{now_str}</span>',
                new_html,
            )
            try:
                from build_transpositions import update_transpositions_in_html
                new_html, t_count = update_transpositions_in_html(new_html, default_data)
                print(f"Mappa trasposizioni aggiornata ({t_count} nodi collegati).")
            except Exception as t_err:
                print(f"Avviso: aggiornamento trasposizioni saltato: {t_err}")
            INDEX_HTML_PATH.write_text(new_html, encoding="utf-8")
            print(f"\nAggiornato index.html ({total_added_nodes} nuovi nodi aggiunti, cache={new_ver}):")
            for info in added_lines:
                print(" -", info)

            if not args.no_push:
                print("\nPubblicazione automatica su GitHub (origin/main)...")
                try:
                    subprocess.run(
                        ["git", "add", "index.html", "processed_games.json"],
                        cwd=BASE_DIR,
                        check=True,
                    )
                    subprocess.run(
                        ["git", "commit", "-m", f"Auto-sync Chess.com ({total_added_nodes} nuovi nodi, {new_ver})"],
                        cwd=BASE_DIR,
                        check=True,
                    )
                    pull_res = subprocess.run(
                        ["git", "pull", "--rebase", "--autostash", "origin", "main"],
                        cwd=BASE_DIR,
                        check=False,
                    )
                    if pull_res.returncode != 0:
                        subprocess.run(["git", "rebase", "--abort"], cwd=BASE_DIR, check=False)
                        raise subprocess.CalledProcessError(pull_res.returncode, "git pull --rebase")
                    subprocess.run(
                        ["git", "push", "origin", "main"],
                        cwd=BASE_DIR,
                        check=True,
                    )
                    print("Push su GitHub completato! Il sito online si aggiornera' a breve.")
                except subprocess.CalledProcessError as git_err:
                    print(f"ATTENZIONE: Push automatico non riuscito: {git_err}")
        else:
            print("\nNessuna nuova variante da aggiungere: tutte le partite recenti erano gia' coperte o gia' processate.")

    finally:
        if engine is not None:
            engine.quit()

    return 0


if __name__ == "__main__":
    sys.exit(main())
