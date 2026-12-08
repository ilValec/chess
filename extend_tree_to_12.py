#!/usr/bin/env python3
"""
Estende retroattivamente TUTTE le foglie di DEFAULT_DATA in index.html fino a mossa 12
usando Stockfish (senza cancellare nessuna apertura esistente).
A mossa 10 dell'avversario genera fino a 3 varianti principali con risposte fino a mossa 12.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
import re
import sys
from typing import Any, Optional

import chess
import chess.engine

from sync_chess_variants import (
    collect_all_ids,
    extract_default_data_span,
    find_stockfish_binary,
    js_object_to_json,
    san_en_to_it,
    score_to_cp,
    serialize_default_data,
    unique_id,
)

BASE_DIR = Path(__file__).resolve().parent
INDEX_HTML_PATH = BASE_DIR / "index.html"

MAX_FULL_MOVES = 12
ENGINE_TIME = 0.03  # 30ms per analisi per completare centinaia di foglie in ~1-2 min

IT_TO_EN = {
    "C": "N",
    "A": "B",
    "T": "R",
    "D": "Q",
    "R": "K",
}


def san_it_to_en(tok: str) -> str:
    """Converte un token SAN italiano (es. Cf6, Axc4+, O-O) in SAN inglese."""
    s = tok.strip()
    # Rimuovi prefisso numero mossa (es. 3...Cf6 -> Cf6, 4.Ac4 -> Ac4)
    s = re.sub(r"^[0-9]+\.(?:\.\.)?", "", s)
    s = s.rstrip("!?")
    if s.startswith("O-O"):
        return s
    # Sostituisci solo la prima lettera maiuscola se e' un pezzo italiano (non b,c,d,e,f,g,h)
    # oppure una eventuale promozione (=D -> =Q, ecc.)
    out = []
    for idx, ch in enumerate(s):
        if ch in IT_TO_EN and (idx == 0 or (idx > 0 and s[idx - 1] == "=")):
            out.append(IT_TO_EN[ch])
        else:
            out.append(ch)
    return "".join(out)


def extract_all_move_tokens(text: str) -> list[str]:
    """Estrae eventuali mosse SAN italiane da situation/myMove."""
    if not text:
        return []
    # Prendi solo la parte prima di eventuali parentesi o 'oppure' per evitare commenti
    head = text.split("(")[0].split("—")[0].split("oppure")[0]
    raw_tokens = re.findall(r"(?:[0-9]+\.(?:\.\.)?)?(?:O-O-O|O-O|[CATDR]?[a-h]?[1-8]?x?[a-h][1-8](?:=[CATDR])?[+#]?)[!?]*", head)
    cleaned: list[str] = []
    for t in raw_tokens:
        s = t.rstrip("!?")
        if not s:
            continue
        # Evita falsi positivi tipo "a3" dentro parole se non è mossa valida (verra' comunque filtrato da parse_san)
        cleaned.append(s)
    return cleaned


def try_push_moves(board: chess.Board, text: str) -> list[str]:
    """Prova ad applicare le mosse estratte dal testo su `board`, ritorna quelle valide."""
    pushed: list[str] = []
    for tok in extract_all_move_tokens(text):
        en = san_it_to_en(tok)
        try:
            mv = board.parse_san(en)
            board.push(mv)
            pushed.append(tok)
        except Exception:
            # Se fallisce il primo token (es. testo descrittivo), prova il successivo
            continue
    return pushed


def format_move(fullmove: int, turn: chess.Color, san_it: str) -> str:
    prefix = f"{fullmove}." if turn == chess.WHITE else f"{fullmove}..."
    return f"{prefix}{san_it}"


def extend_from_board(
    parent_node: dict[str, Any],
    board: chess.Board,
    user_color: chess.Color,
    used_ids: set[str],
    engine: chess.engine.SimpleEngine,
    stats: dict[str, int],
) -> None:
    """
    Estende ricorsivamente una foglia fino a mossa 12 (compresa).
    Quando tocca all'avversario a mossa 10, genera fino a 3 varianti principali.
    """
    if board.is_game_over():
        return

    # Se siamo gia' oltre mossa 12, fermati
    if board.fullmove_number > MAX_FULL_MOVES:
        return

    # Ogni nodo rappresenta: situation = mossa avversario, myMove = tua mossa
    # Assicuriamoci che sulla scacchiera tocchi all'avversario!
    if board.turn == user_color:
        # Se per qualche motivo la foglia finiva prima della mossa dell'utente, gioca mossa migliore utente
        if board.fullmove_number > MAX_FULL_MOVES:
            return
        res = engine.play(board, chess.engine.Limit(time=ENGINE_TIME))
        if res.move is None:
            return
        san_it = san_en_to_it(board.san(res.move))
        fm = board.fullmove_number
        tok = format_move(fm, board.turn, san_it)
        board.push(res.move)
        # Aggiorna solo se myMove era vuoto/placeholder
        if not parent_node.get("myMove"):
            parent_node["myMove"] = f"{tok}!"

    if board.is_game_over() or board.fullmove_number > MAX_FULL_MOVES:
        return

    # Ora tocca all'avversario (board.turn != user_color)
    opp_fullmove = board.fullmove_number
    if opp_fullmove > MAX_FULL_MOVES:
        return

    # A mossa 10 dell'avversario, genera fino a 3 varianti principali!
    num_branches = 3 if opp_fullmove == 10 else 1

    analyses = engine.analyse(board, chess.engine.Limit(time=ENGINE_TIME), multipv=num_branches)
    if isinstance(analyses, dict):
        analyses = [analyses]

    best_opp_cp: Optional[int] = None
    opp_candidates: list[chess.Move] = []
    seen_moves: set[chess.Move] = set()

    for info in analyses:
        pv = info.get("pv", [])
        if not pv:
            continue
        opp_mv = pv[0]
        if opp_mv in seen_moves or opp_mv not in board.legal_moves:
            continue
        opp_cp = score_to_cp(info["score"], board.turn)
        if best_opp_cp is None:
            best_opp_cp = opp_cp
        # Scarta mosse palesemente perdenti (>180 cp sotto la #1 dell'avversario)
        if len(opp_candidates) > 0 and (best_opp_cp - opp_cp) > 180:
            continue
        seen_moves.add(opp_mv)
        opp_candidates.append(opp_mv)

    if not opp_candidates:
        return

    prefix_id = "w-ext" if user_color == chess.WHITE else "b-ext"

    for idx, opp_mv in enumerate(opp_candidates):
        b_copy = board.copy()
        opp_san_it = san_en_to_it(b_copy.san(opp_mv))
        opp_tok = format_move(b_copy.fullmove_number, b_copy.turn, opp_san_it)
        b_copy.push(opp_mv)

        if b_copy.is_game_over():
            continue

        # Risposta migliore di Stockfish per l'utente
        res = engine.play(b_copy, chess.engine.Limit(time=ENGINE_TIME))
        if res.move is None:
            continue
        my_san_it = san_en_to_it(b_copy.san(res.move))
        my_tok = format_move(b_copy.fullmove_number, b_copy.turn, my_san_it)
        b_copy.push(res.move)

        node_id = unique_id(f"{prefix_id}-{opp_tok}-{my_tok}", used_ids)
        variant_label = f"Variante #{idx + 1} mossa 10" if num_branches > 1 else "Continuazione Stockfish"
        new_node = {
            "id": node_id,
            "situation": f"{opp_tok} ({variant_label})",
            "myMove": f"{my_tok}!",
            "summary": f"Mossa migliore Stockfish fino a mossa 12: rispondi con {my_tok}! mantenendo solidità e iniziativa.",
            "sequence": f"{opp_tok} {my_tok}!",
            "tag": "VARIANTE 10" if num_branches > 1 else "MOTORE #1 (M12)",
            "tagType": "blue" if num_branches > 1 else "emerald",
            "children": [],
        }
        parent_node.setdefault("children", []).append(new_node)
        stats["added_nodes"] += 1

        # Continua ricorsivamente fino a mossa 12
        extend_from_board(new_node, b_copy, user_color, used_ids, engine, stats)


def walk_and_extend(
    node: dict[str, Any],
    board: chess.Board,
    user_color: chess.Color,
    is_root: bool,
    used_ids: set[str],
    engine: chess.engine.SimpleEngine,
    stats: dict[str, int],
) -> None:
    """Attraversa l'albero esistente aggiornando `board` e estendendo le foglie < mossa 12."""
    b_here = board.copy()

    if is_root:
        # w-root inizia con 1.e4, b-root parte da scacchiera iniziale
        if user_color == chess.WHITE:
            try:
                b_here.push_san("e4")
            except Exception:
                pass
    else:
        # Alcuni rami radice alternativi (es. 1.d4 d5 2.Cc3 c5, 1.e3 d5...) partono da startpos
        # Se `situation` contiene mosse che partono da posizione iniziale, riprova da startpos
        b_test = b_here.copy()
        pushed_sit = try_push_moves(b_test, node.get("situation", ""))
        if not pushed_sit and b_here.ply() > 0:
            b_start = chess.Board()
            pushed_start = try_push_moves(b_start, node.get("situation", ""))
            if len(pushed_start) >= 2:
                b_here = b_start
            else:
                b_here = b_test
        else:
            b_here = b_test

        try_push_moves(b_here, node.get("myMove", ""))

    children = node.get("children", [])
    if not children:
        if not is_root and b_here.ply() > 0 and b_here.fullmove_number <= MAX_FULL_MOVES:
            stats["leaves_extended"] += 1
            extend_from_board(node, b_here, user_color, used_ids, engine, stats)
    else:
        for ch in list(children):
            walk_and_extend(ch, b_here, user_color, False, used_ids, engine, stats)


def main() -> int:
    sf_bin = find_stockfish_binary()
    if not sf_bin:
        print("ERRORE: Stockfish non trovato.")
        return 1

    html_text = INDEX_HTML_PATH.read_text(encoding="utf-8")
    span_start, span_end = extract_default_data_span(html_text)
    default_data = js_object_to_json(html_text[span_start:span_end])

    used_ids: set[str] = set()
    collect_all_ids(default_data["white"], used_ids)
    collect_all_ids(default_data["black"], used_ids)

    stats = {"leaves_extended": 0, "added_nodes": 0}
    engine = chess.engine.SimpleEngine.popen_uci(sf_bin)
    try:
        print(f"Avvio estensione retroattiva fino a mossa {MAX_FULL_MOVES} con Stockfish...")
        walk_and_extend(default_data["white"], chess.Board(), chess.WHITE, True, used_ids, engine, stats)
        walk_and_extend(default_data["black"], chess.Board(), chess.BLACK, True, used_ids, engine, stats)
    finally:
        engine.quit()

    print(f"Foglie estese: {stats['leaves_extended']} | Nuovi nodi aggiunti: {stats['added_nodes']}")

    if stats["added_nodes"] > 0:
        new_default_data = serialize_default_data(default_data)
        new_html = html_text[:span_start] + new_default_data + html_text[span_end:]
        new_ver = f"v94_full_m12_variants_{datetime.now().strftime('%Y%m%d_%H%M')}"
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
        INDEX_HTML_PATH.write_text(new_html, encoding="utf-8")
        print(f"Salvato index.html (cache={new_ver}, nodi totali={len(used_ids)}).")

    return 0


if __name__ == "__main__":
    sys.exit(main())
