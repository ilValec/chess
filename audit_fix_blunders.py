import re
import sys
from datetime import datetime
from pathlib import Path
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
)
from extend_tree_to_12 import (
    MAX_FULL_MOVES,
    extract_all_move_tokens,
    extend_linear_to_12,
    san_it_to_en,
)
from build_transpositions import update_transpositions_in_html

INDEX_PATH = Path(__file__).resolve().parent / "index.html"
ANALYSIS_TIME = 0.02
BLUNDER_LOSS_CP = 110  # Fix any move from move 3+ losing > 110 cp vs Stockfish #1


def format_mv(fm: int, turn: chess.Color, san_en: str, bang: str = "") -> str:
    it = san_en_to_it(san_en)
    prefix = f"{fm}." if turn == chess.WHITE else f"{fm}..."
    return f"{prefix}{it}{bang}"


def audit_children(
    parent_node: dict,
    board_at_parent: chess.Board,
    user_color: chess.Color,
    used_ids: set[str],
    engine: chess.engine.SimpleEngine,
    stats: dict,
    fixed_examples: list[str],
) -> None:
    for ch in parent_node.get("children", []):
        b = board_at_parent.copy()
        st = extract_all_move_tokens(re.sub(r"\([^)]*\)", " ", ch.get("situation", "")))
        mt = extract_all_move_tokens(re.sub(r"\([^)]*\)", " ", ch.get("myMove", "")))
        if not st:
            continue
        try:
            opp_mv = b.parse_san(san_it_to_en(st[0]))
        except Exception:
            continue

        opp_fm = b.fullmove_number
        opp_turn = b.turn
        opp_str = format_mv(opp_fm, opp_turn, b.san(opp_mv))
        b.push(opp_mv)

        stats["checked"] += 1
        if stats["checked"] % 500 == 0:
            print(f"  Checked {stats['checked']} nodes (fixed {stats['fixed']} blunders)...")

        if not mt or b.is_game_over():
            continue

        try:
            my_mv = b.parse_san(san_it_to_en(mt[0]))
        except Exception:
            my_mv = None

        my_fm = b.fullmove_number
        my_turn = b.turn

        # Preserve deliberate opening repertoire choices on moves 1-2
        if my_fm >= 3 and my_mv is not None:
            info_before = engine.analyse(b, chess.engine.Limit(time=ANALYSIS_TIME), multipv=1)
            best_mv = info_before[0].get("pv", [None])[0] if info_before else None
            if best_mv is not None and best_mv != my_mv:
                cp_before = score_to_cp(info_before[0]["score"], user_color)
                b.push(my_mv)
                info_after = engine.analyse(b, chess.engine.Limit(time=ANALYSIS_TIME), multipv=1)
                cp_after = score_to_cp(info_after[0]["score"], user_color)
                b.pop()

                loss = cp_before - cp_after
                if loss > BLUNDER_LOSS_CP:
                    old_str = format_mv(my_fm, my_turn, b.san(my_mv))
                    best_san = b.san(best_mv)
                    best_str = format_mv(my_fm, my_turn, best_san, "!")
                    b.push(best_mv)

                    ch["myMove"] = best_str
                    ch["sequence"] = f"{opp_str} {best_str}".strip()
                    ch["summary"] = (
                        f"Correzione Stockfish (evita {old_str}, -{loss} cp): "
                        f"gioca {best_str} e prosegue fino a mossa {MAX_FULL_MOVES}."
                    )
                    ch["tag"] = "CORREZIONE MOTORE"
                    ch["tagType"] = "emerald"
                    ch["children"] = []

                    total_ref = [len(used_ids)]
                    ext_stats = {"added": 0}
                    extend_linear_to_12(ch, b, user_color, used_ids, engine, total_ref, ext_stats)

                    stats["fixed"] += 1
                    stats["regenerated"] += ext_stats["added"]
                    fixed_examples.append(f"{ch.get('id')}: {opp_str} | {old_str} (-{loss} cp) -> {best_str}")
                    continue

        if my_mv is not None:
            b.push(my_mv)
            audit_children(ch, b, user_color, used_ids, engine, stats, fixed_examples)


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

    stats = {"checked": 0, "fixed": 0, "regenerated": 0}
    fixed_examples: list[str] = []

    engine = chess.engine.SimpleEngine.popen_uci(sf_path)
    try:
        b_white = chess.Board()
        b_white.push_san("e4")
        print("Auditing White tree...")
        audit_children(data["white"], b_white, chess.WHITE, used_ids, engine, stats, fixed_examples)
        print("Auditing Black tree...")
        audit_children(data["black"], chess.Board(), chess.BLACK, used_ids, engine, stats, fixed_examples)
    finally:
        engine.quit()

    new_js = serialize_default_data(data)
    new_html = html[:start_idx] + new_js + html[end_idx:]

    new_ver = f"v99_blunder_free_{datetime.now().strftime('%Y%m%d_%H%M')}"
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

    print(f"DONE! Stats: {stats} | Transpositions: {t_count} | Cache: {new_ver}")
    print("Fixed blunders:")
    for ex in fixed_examples[:30]:
        print(" -", ex)
    if len(fixed_examples) > 30:
        print(f" ... and {len(fixed_examples) - 30} more.")


if __name__ == "__main__":
    main()
