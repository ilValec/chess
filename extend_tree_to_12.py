import os
import re
import sys
from datetime import datetime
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

INDEX_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.html")
MAX_FULL_MOVES = 12
ENGINE_TIME = 0.02
MAX_TOTAL_NODES = 14500
MAX_VARIANT_CP_DROP = 200

IT_TO_EN_PIECE = {
    "C": "N",
    "A": "B",
    "T": "R",
    "D": "Q",
    "R": "K",
}

MOVE_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9])"
    r"(O-O-O|O-O|[CATDRKQBN]?[a-h]?[1-8]?x?[a-h][1-8](?:=[CATDRQBN])?[+#]?)"
    r"(?![A-Za-z0-9])"
)


def san_it_to_en(tok: str) -> str:
    """Convert an Italian SAN token to standard English SAN."""
    tok = tok.strip().rstrip("!?")
    if tok.startswith("O-O"):
        return tok
    if tok and tok[0] in IT_TO_EN_PIECE:
        tok = IT_TO_EN_PIECE[tok[0]] + tok[1:]
    if "=" in tok:
        base, promo = tok.split("=", 1)
        if promo and promo[0] in IT_TO_EN_PIECE:
            promo = IT_TO_EN_PIECE[promo[0]] + promo[1:]
        tok = f"{base}={promo}"
    return tok


def extract_all_move_tokens(text: str) -> list[str]:
    """Extract SAN-like move tokens from situation/myMove/sequence strings."""
    if not text:
        return []
    # Remove parenthetical notes so Italian prose words aren't matched
    cleaned = re.sub(r"\([^)]*\)", " ", text)
    return MOVE_TOKEN_RE.findall(cleaned)


def try_push_moves(board: chess.Board, text: str) -> list[str]:
    """Try pushing legal SAN moves found in text onto board; return pushed English SANs."""
    pushed = []
    for tok in extract_all_move_tokens(text):
        en_tok = san_it_to_en(tok)
        try:
            move = board.parse_san(en_tok)
            pushed.append(board.san(move))
            board.push(move)
        except Exception:
            continue
    return pushed


def get_first_legal_san(board: chess.Board, text: str) -> str | None:
    """Return the first legal English SAN move found in text for the current board."""
    for tok in extract_all_move_tokens(text):
        en_tok = san_it_to_en(tok)
        try:
            move = board.parse_san(en_tok)
            return board.san(move)
        except Exception:
            continue
    return None


def make_child_node(
    opp_san_en: str,
    opp_fullmove: int,
    user_san_en: str | None,
    user_fullmove: int | None,
    user_color: chess.Color,
    seq_prefix: str,
    used_ids: set[str],
    is_best_opp: bool,
    eval_note: str = "",
) -> dict:
    """Create a properly formatted node for DEFAULT_DATA."""
    opp_it = san_en_to_it(opp_san_en)
    if user_color == chess.WHITE:
        opp_str = f"{opp_fullmove}...{opp_it}"
    else:
        opp_str = f"{opp_fullmove}.{opp_it}"

    if user_san_en is not None and user_fullmove is not None:
        user_it = san_en_to_it(user_san_en)
        if user_color == chess.WHITE:
            user_str = f"{user_fullmove}.{user_it}"
        else:
            user_str = f"{user_fullmove}...{user_it}"
        my_move = f"{user_str} (Migliore del motore)"
        seq = f"{seq_prefix} {opp_str} {user_str}".strip()
        summary = (
            f"Risposta ottimale di Stockfish ({user_str}) fino a mossa {MAX_FULL_MOVES}."
            + (f" {eval_note}" if eval_note else "")
        )
    else:
        my_move = "Fine linea (Mossa 12 raggiunta)"
        seq = f"{seq_prefix} {opp_str}".strip()
        summary = f"Sviluppo completato fino a mossa {MAX_FULL_MOVES}."

    tag = "TEORIA" if is_best_opp else "VARIANTE"
    tag_type = "emerald" if is_best_opp else "amber"
    slug = re.sub(r"[^a-z0-9]+", "", opp_it.lower())[:8] or "m"
    prefix = "w" if user_color == chess.WHITE else "b"
    nid = unique_id(f"{prefix}-m{opp_fullmove}-{slug}", used_ids)

    return {
        "id": nid,
        "situation": f"{opp_str} ({'Variante principale' if is_best_opp else 'Alternativa avversario'})",
        "myMove": my_move,
        "summary": summary,
        "sequence": seq,
        "tag": tag,
        "tagType": tag_type,
        "children": [],
    }


def extend_linear_to_12(
    node: dict,
    board: chess.Board,
    user_color: chess.Color,
    used_ids: set[str],
    engine: chess.engine.SimpleEngine,
    total_nodes_ref: list[int],
    stats: dict,
) -> None:
    """Extend a leaf node linearly using Stockfish #1 moves up to MAX_FULL_MOVES."""
    cur_node = node
    cur_board = board.copy()

    # If somehow it's user's turn at this node, complete user's move first
    if cur_board.turn == user_color and not cur_board.is_game_over() and cur_board.fullmove_number <= MAX_FULL_MOVES:
        info = engine.analyse(cur_board, chess.engine.Limit(time=ENGINE_TIME), multipv=1)
        pv = info[0].get("pv") if info else None
        if not pv:
            return
        cur_board.push(pv[0])

    while not cur_board.is_game_over() and cur_board.fullmove_number <= MAX_FULL_MOVES:
        if total_nodes_ref[0] >= MAX_TOTAL_NODES:
            return
        opp_fullmove = cur_board.fullmove_number
        infos = engine.analyse(cur_board, chess.engine.Limit(time=ENGINE_TIME), multipv=1)
        if not infos or not infos[0].get("pv"):
            break
        opp_move = infos[0]["pv"][0]
        opp_san_en = cur_board.san(opp_move)
        cur_board.push(opp_move)

        user_san_en = None
        user_fullmove = None
        if not cur_board.is_game_over():
            user_fullmove = cur_board.fullmove_number
            u_info = engine.analyse(cur_board, chess.engine.Limit(time=ENGINE_TIME), multipv=1)
            if u_info and u_info[0].get("pv"):
                u_move = u_info[0]["pv"][0]
                user_san_en = cur_board.san(u_move)
                cur_board.push(u_move)

        child = make_child_node(
            opp_san_en=opp_san_en,
            opp_fullmove=opp_fullmove,
            user_san_en=user_san_en,
            user_fullmove=user_fullmove,
            user_color=user_color,
            seq_prefix=cur_node.get("sequence", ""),
            used_ids=used_ids,
            is_best_opp=True,
        )
        cur_node.setdefault("children", []).append(child)
        total_nodes_ref[0] += 1
        stats["added"] += 1
        cur_node = child


def collect_nodes_and_boards(
    node: dict,
    board: chess.Board,
    user_color: chess.Color,
    is_root: bool,
    is_spine: bool,
    out_leaves: list,
    out_branch_candidates: list,
) -> None:
    """Walk the tree, recording leaves and main-spine nodes eligible for 3-way branching."""
    b = board.copy()
    if is_root:
        try_push_moves(b, node.get("sequence") or node.get("myMove") or "")
    else:
        try_push_moves(b, node.get("situation", ""))
        try_push_moves(b, node.get("myMove", ""))

    children = node.get("children") or []
    if not children:
        if not b.is_game_over() and b.fullmove_number <= MAX_FULL_MOVES:
            out_leaves.append((node, b, user_color))
    else:
        # Record this node for BFS 3-way branching if it's on a main spine and < 3 children
        if is_spine and b.turn != user_color and not b.is_game_over() and b.fullmove_number <= MAX_FULL_MOVES:
            if len(children) < 3:
                out_branch_candidates.append((b.fullmove_number, node, b, user_color))
        for idx, ch in enumerate(children):
            collect_nodes_and_boards(
                ch,
                b,
                user_color,
                is_root=False,
                is_spine=(True if is_root else (is_spine and idx == 0)),
                out_leaves=out_leaves,
                out_branch_candidates=out_branch_candidates,
            )


def main() -> None:
    sf_path = find_stockfish_binary()
    if not sf_path:
        print("ERROR: Stockfish binary not found.", file=sys.stderr)
        sys.exit(1)
    print(f"Using Stockfish: {sf_path}")

    with open(INDEX_PATH, "r", encoding="utf-8") as f:
        html = f.read()

    start_idx, end_idx = extract_default_data_span(html)
    raw_js = html[start_idx:end_idx]
    default_data = js_object_to_json(raw_js)
    used_ids: set[str] = set()
    for color_key in ("white", "black"):
        val = default_data.get(color_key)
        if isinstance(val, list):
            for r in val:
                collect_all_ids(r, used_ids)
        elif isinstance(val, dict):
            collect_all_ids(val, used_ids)
    initial_count = len(used_ids)
    total_nodes_ref = [initial_count]
    print(f"Initial nodes: {initial_count}")

    stats = {"added": 0, "branched_nodes": 0}

    engine = chess.engine.SimpleEngine.popen_uci(sf_path)
    try:
        # Phase 1: Extend all existing leaves linearly to move 12
        leaves = []
        branch_candidates = []
        for color_key, user_color in [("white", chess.WHITE), ("black", chess.BLACK)]:
            val = default_data.get(color_key)
            roots = val if isinstance(val, list) else ([val] if isinstance(val, dict) else [])
            for root in roots:
                collect_nodes_and_boards(
                    root,
                    chess.Board(),
                    user_color,
                    is_root=True,
                    is_spine=True,
                    out_leaves=leaves,
                    out_branch_candidates=branch_candidates,
                )

        print(f"Phase 1: Extending {len(leaves)} existing leaves linearly to move {MAX_FULL_MOVES}...")
        for i, (leaf_node, leaf_board, u_color) in enumerate(leaves, 1):
            extend_linear_to_12(leaf_node, leaf_board, u_color, used_ids, engine, total_nodes_ref, stats)
            if i % 50 == 0 or i == len(leaves):
                print(f"  Phase 1 progress: {i}/{len(leaves)} leaves (total nodes: {total_nodes_ref[0]})")

        # Re-collect all main-spine nodes (including newly extended spine nodes) for 3-way branching
        leaves_after = []
        branch_candidates = []
        for color_key, user_color in [("white", chess.WHITE), ("black", chess.BLACK)]:
            val = default_data.get(color_key)
            roots = val if isinstance(val, list) else ([val] if isinstance(val, dict) else [])
            for root in roots:
                collect_nodes_and_boards(
                    root,
                    chess.Board(),
                    user_color,
                    is_root=True,
                    is_spine=True,
                    out_leaves=leaves_after,
                    out_branch_candidates=branch_candidates,
                )

        # Sort BFS by fullmove_number ascending so shallower moves (2, 3, 4...) are filled first
        branch_candidates.sort(key=lambda x: x[0])
        print(f"Phase 2: Checking {len(branch_candidates)} main-spine nodes for 3+ variants (cap {MAX_TOTAL_NODES})...")

        for idx, (opp_fm, node, b, u_color) in enumerate(branch_candidates, 1):
            if total_nodes_ref[0] >= MAX_TOTAL_NODES:
                print(f"  Reached node cap {MAX_TOTAL_NODES} at candidate {idx}/{len(branch_candidates)}.")
                break

            children = node.setdefault("children", [])
            if len(children) >= 3:
                continue

            # Identify existing opponent moves already present in children
            existing_opp_sans = set()
            for ch in children:
                test_b = b.copy()
                san = get_first_legal_san(test_b, ch.get("situation", ""))
                if san:
                    existing_opp_sans.add(san)

            opp_color = b.turn
            legal_count = b.legal_moves.count()
            target_count = min(3, legal_count)
            if len(children) >= target_count:
                continue

            infos = engine.analyse(b, chess.engine.Limit(time=ENGINE_TIME), multipv=min(5, legal_count))
            if not infos:
                continue

            best_cp = score_to_cp(infos[0]["score"], opp_color)
            added_here = 0

            for rank, info in enumerate(infos):
                if len(children) >= target_count or total_nodes_ref[0] >= MAX_TOTAL_NODES:
                    break
                pv = info.get("pv")
                if not pv:
                    continue
                opp_move = pv[0]
                opp_san_en = b.san(opp_move)
                if opp_san_en in existing_opp_sans:
                    continue

                cp = score_to_cp(info["score"], opp_color)
                if rank > 0 and (best_cp - cp) > MAX_VARIANT_CP_DROP:
                    continue

                existing_opp_sans.add(opp_san_en)
                b_after_opp = b.copy()
                b_after_opp.push(opp_move)

                user_san_en = None
                user_fm = None
                if not b_after_opp.is_game_over():
                    user_fm = b_after_opp.fullmove_number
                    u_infos = engine.analyse(b_after_opp, chess.engine.Limit(time=ENGINE_TIME), multipv=1)
                    if u_infos and u_infos[0].get("pv"):
                        u_move = u_infos[0]["pv"][0]
                        user_san_en = b_after_opp.san(u_move)
                        b_after_opp.push(u_move)

                new_child = make_child_node(
                    opp_san_en=opp_san_en,
                    opp_fullmove=opp_fm,
                    user_san_en=user_san_en,
                    user_fullmove=user_fm,
                    user_color=u_color,
                    seq_prefix=node.get("sequence", ""),
                    used_ids=used_ids,
                    is_best_opp=(rank == 0 and len(children) == 0),
                )
                children.append(new_child)
                total_nodes_ref[0] += 1
                stats["added"] += 1
                added_here += 1

                # Extend this new sideline linearly to move 12
                extend_linear_to_12(new_child, b_after_opp, u_color, used_ids, engine, total_nodes_ref, stats)

            if added_here > 0:
                stats["branched_nodes"] += 1
            if idx % 40 == 0 or idx == len(branch_candidates):
                print(
                    f"  Phase 2 progress: {idx}/{len(branch_candidates)} "
                    f"(branched: {stats['branched_nodes']}, total nodes: {total_nodes_ref[0]})"
                )
    finally:
        engine.quit()

    new_js = serialize_default_data(default_data)
    new_html = html[:start_idx] + new_js + html[end_idx:]

    new_ver = f"v95_3variants_m12_{datetime.now().strftime('%Y%m%d_%H%M')}"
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

    with open(INDEX_PATH, "w", encoding="utf-8") as f:
        f.write(new_html)

    print(
        f"DONE! Added {stats['added']} nodes (branched {stats['branched_nodes']} main-spine nodes). "
        f"Total nodes: {total_nodes_ref[0]}. Cache version: {new_ver}"
    )


if __name__ == "__main__":
    main()
