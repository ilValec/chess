import re
import sys
from datetime import datetime
from pathlib import Path
import chess
import chess.engine

from sync_chess_variants import (
    collect_all_ids,
    describe_move_it,
    extract_default_data_span,
    find_stockfish_binary,
    js_object_to_json,
    san_en_to_it,
    serialize_default_data,
    unique_id,
)
from extend_tree_to_12 import (
    ENGINE_TIME,
    MAX_FULL_MOVES,
    extract_all_move_tokens,
    extend_linear_to_12,
    san_it_to_en,
)
from build_transpositions import update_transpositions_in_html

INDEX_PATH = Path(__file__).resolve().parent / "index.html"


def format_mv(fm: int, turn: chess.Color, san_en: str, bang: str = "") -> str:
    it = san_en_to_it(san_en)
    prefix = f"{fm}." if turn == chess.WHITE else f"{fm}..."
    return f"{prefix}{it}{bang}"


def repair_children(
    parent_node: dict,
    board_at_parent: chess.Board,
    user_color: chess.Color,
    used_ids: set[str],
    engine: chess.engine.SimpleEngine,
    stats: dict,
) -> None:
    """Recursively validate and repair children of parent_node."""
    valid_children = []
    seen_opp_sans: set[str] = set()

    for ch in parent_node.get("children", []):
        b = board_at_parent.copy()
        raw_sit = ch.get("situation", "")
        st = extract_all_move_tokens(re.sub(r"\([^)]*\)", " ", raw_sit))
        if not st:
            stats["removed_illegal_sit"] += 1
            continue

        try:
            opp_mv = b.parse_san(san_it_to_en(st[0]))
        except Exception:
            stats["removed_illegal_sit"] += 1
            continue

        opp_san = b.san(opp_mv)
        if opp_san in seen_opp_sans:
            stats["removed_dup"] += 1
            continue
        seen_opp_sans.add(opp_san)

        opp_fm = b.fullmove_number
        opp_turn = b.turn
        opp_str = format_mv(opp_fm, opp_turn, opp_san)
        # Keep existing comment if valid, else auto-generate
        m_comm = re.search(r"\(([^)]*)\)", raw_sit)
        comm = m_comm.group(1).strip() if m_comm else describe_move_it(b, opp_mv)
        ch["situation"] = f"{opp_str} ({comm})"
        b.push(opp_mv)

        # Now check myMove
        raw_my = ch.get("myMove", "")
        mt = extract_all_move_tokens(re.sub(r"\([^)]*\)", " ", raw_my))
        my_mv = None
        if mt and not b.is_game_over():
            try:
                my_mv = b.parse_san(san_it_to_en(mt[0]))
            except Exception:
                my_mv = None

        if my_mv is None and not b.is_game_over():
            # Replace illegal/missing myMove with Stockfish #1 and rebuild subtree linearly to move 12
            info = engine.analyse(b, chess.engine.Limit(time=ENGINE_TIME), multipv=1)
            pv = info[0].get("pv") if info else None
            if not pv:
                stats["removed_illegal_sit"] += 1
                continue
            my_mv = pv[0]
            my_fm = b.fullmove_number
            my_turn = b.turn
            my_san = b.san(my_mv)
            my_str = format_mv(my_fm, my_turn, my_san, "!")
            b.push(my_mv)

            ch["myMove"] = my_str
            ch["sequence"] = f"{opp_str} {my_str}".strip()
            ch["summary"] = f"Risposta legale ottimale di Stockfish ({my_str}) fino a mossa {MAX_FULL_MOVES}."
            ch["tag"] = "CORREZIONE MOTORE"
            ch["tagType"] = "emerald"
            ch["children"] = []
            stats["fixed_illegal_my"] += 1

            total_ref = [len(used_ids)]
            ext_stats = {"added": 0}
            extend_linear_to_12(ch, b, user_color, used_ids, engine, total_ref, ext_stats)
            stats["regenerated_nodes"] += ext_stats["added"]
        elif my_mv is not None:
            my_fm = b.fullmove_number
            my_turn = b.turn
            my_san = b.san(my_mv)
            my_str = format_mv(my_fm, my_turn, my_san, "!")
            b.push(my_mv)
            ch["sequence"] = f"{opp_str} {my_str}".strip()
            repair_children(ch, b, user_color, used_ids, engine, stats)

        valid_children.append(ch)

    parent_node["children"] = valid_children


def main() -> None:
    sf_path = find_stockfish_binary()
    if not sf_path:
        print("ERROR: Stockfish not found", file=sys.stderr)
        sys.exit(1)
    print(f"Using Stockfish: {sf_path}")

    html = INDEX_PATH.read_text(encoding="utf-8")
    start_idx, end_idx = extract_default_data_span(html)
    data = js_object_to_json(html[start_idx:end_idx])

    used_ids: set[str] = set()
    collect_all_ids(data["white"], used_ids)
    collect_all_ids(data["black"], used_ids)

    stats = {
        "removed_illegal_sit": 0,
        "removed_dup": 0,
        "fixed_illegal_my": 0,
        "regenerated_nodes": 0,
    }

    engine = chess.engine.SimpleEngine.popen_uci(sf_path)
    try:
        b_white = chess.Board()
        b_white.push_san("e4")
        repair_children(data["white"], b_white, chess.WHITE, used_ids, engine, stats)
        repair_children(data["black"], chess.Board(), chess.BLACK, used_ids, engine, stats)
    finally:
        engine.quit()

    new_js = serialize_default_data(data)
    new_html = html[:start_idx] + new_js + html[end_idx:]

    new_ver = f"v98_legal_repair_{datetime.now().strftime('%Y%m%d_%H%M')}"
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
    new_html, t_count = update_transpositions_in_html(new_html, data)
    INDEX_PATH.write_text(new_html, encoding="utf-8")

    print("Repair stats:", stats, "| Transpositions:", t_count, "| Cache:", new_ver)


if __name__ == "__main__":
    main()
