import json
import re
from datetime import datetime
from pathlib import Path
import chess

from sync_chess_variants import (
    collect_all_ids,
    extract_default_data_span,
    js_object_to_json,
    san_en_to_it,
    serialize_default_data,
    unique_id,
)
from extend_tree_to_12 import extract_all_move_tokens, san_it_to_en

INDEX_PATH = Path(__file__).resolve().parent / "index.html"

PIECE_NAMES_IT = {
    chess.PAWN: "Pedone",
    chess.KNIGHT: "Cavallo",
    chess.BISHOP: "Alfiere",
    chess.TORRE if hasattr(chess, "TORRE") else chess.ROOK: "Torre",
    chess.QUEEN: "Donna",
    chess.KING: "Re",
}


def auto_comment_for_move(board_before: chess.Board, move: chess.Move) -> str:
    """Generate a concise, accurate Italian chess comment for a single legal move."""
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


def clean_comment_text(raw_sit: str) -> str:
    """Extract and clean any meaningful parenthetical comment from situation."""
    # Remove noisy prefixes like "Ramo 3...exd4! (#1 Motore) -> "
    s = re.sub(r"^Ramo\s+.*?->\s*", "", raw_sit).strip()
    m = re.search(r"\(([^)]*)\)", s)
    if not m:
        return ""
    comment = m.group(1).strip()
    # Remove "— La tua partita" / "- La tua partita" / "Come nella tua partita" / "Partita Chess.com"
    comment = re.sub(r"\s*[—–-]\s*(?:Come nella\s+)?La tua partita!?\s*$", "", comment, flags=re.IGNORECASE).strip()
    comment = re.sub(r"\s*[—–-]\s*Come nella tua partita!?\s*$", "", comment, flags=re.IGNORECASE).strip()
    comment = re.sub(r"^(?:Come nella\s+)?La tua partita!?$", "", comment, flags=re.IGNORECASE).strip()
    comment = re.sub(r"^Partita Chess\.com$", "", comment, flags=re.IGNORECASE).strip()
    comment = re.sub(r"^Giocata in partita$", "", comment, flags=re.IGNORECASE).strip()
    comment = re.sub(r"^dopo\s+.*$", "", comment, flags=re.IGNORECASE).strip()
    return comment


def format_move_with_num(fullmove: int, turn: chess.Color, san_en: str, bang: str = "") -> str:
    it = san_en_to_it(san_en)
    prefix = f"{fullmove}." if turn == chess.WHITE else f"{fullmove}..."
    return f"{prefix}{it}{bang}"


def split_multi_my_if_needed(
    node: dict,
    board_after_opp: chess.Board,
    opp_str: str,
    used_ids: set[str],
    color_prefix: str,
    stats: dict,
) -> None:
    """If node['myMove'] contains multiple legal moves, split into 1-turn = 1-move chain."""
    raw_my = node.get("myMove", "")
    # Ignore parenthetical alternatives like "(oppure 4...Cf6!)" when extracting primary moves
    cleaned_my = re.sub(r"\([^)]*\)", " ", raw_my)
    tokens = extract_all_move_tokens(cleaned_my)
    if len(tokens) <= 1:
        return

    b = board_after_opp.copy()
    parsed_moves: list[tuple[int, chess.Color, chess.Move, str]] = []
    for tok in tokens:
        try:
            mv = b.parse_san(san_it_to_en(tok))
            parsed_moves.append((b.fullmove_number, b.turn, mv, b.san(mv)))
            b.push(mv)
        except Exception:
            break

    if len(parsed_moves) <= 1:
        # Keep only the first move token if remaining moves weren't legal at this position
        node["myMove"] = tokens[0].rstrip("!") + "!"
        stats["split_my"] += 1
        return

    stats["split_my"] += 1
    first_fm, first_turn, _, first_san = parsed_moves[0]
    first_my_str = format_move_with_num(first_fm, first_turn, first_san, "!")
    node["myMove"] = first_my_str
    node["sequence"] = f"{opp_str} {first_my_str}".strip()

    orig_children = node.get("children", [])
    node["children"] = []
    curr = node

    # Pair remaining moves as (opp_move, user_move)
    b_step = board_after_opp.copy()
    b_step.push(parsed_moves[0][2])

    idx = 1
    while idx < len(parsed_moves):
        o_fm, o_turn, o_mv, o_san = parsed_moves[idx]
        o_comment = auto_comment_for_move(b_step, o_mv)
        b_step.push(o_mv)
        o_str = format_move_with_num(o_fm, o_turn, o_san)

        if idx + 1 < len(parsed_moves):
            u_fm, u_turn, u_mv, u_san = parsed_moves[idx + 1]
            b_step.push(u_mv)
            u_str = format_move_with_num(u_fm, u_turn, u_san, "!")
            seq = f"{o_str} {u_str}"
            idx += 2
        else:
            u_str = "Fine linea"
            seq = o_str
            idx += 1

        slug = re.sub(r"[^a-z0-9]+", "", o_str.lower())[:10]
        nid = unique_id(f"{color_prefix}-s{o_fm}-{slug}", used_ids)
        child = {
            "id": nid,
            "situation": f"{o_str} ({o_comment})",
            "myMove": u_str,
            "summary": node.get("summary", f"Continuazione dopo {o_str}."),
            "sequence": seq,
            "tag": node.get("tag", "TEORIA"),
            "tagType": node.get("tagType", "emerald"),
            "children": [],
        }
        curr["children"].append(child)
        curr = child

    curr["children"].extend(orig_children)


def find_or_create_path(
    anchor_node: dict,
    anchor_board: chess.Board,
    pairs: list[tuple[chess.Move, chess.Move | None]],
    used_ids: set[str],
    color_prefix: str,
    leaf_payload: dict,
) -> None:
    """Insert a sequence of (opp_move, user_move) pairs under anchor_node, merging existing nodes."""
    curr = anchor_node
    b = anchor_board.copy()
    for i, (opp_mv, usr_mv) in enumerate(pairs):
        opp_fm = b.fullmove_number
        opp_turn = b.turn
        opp_san = b.san(opp_mv)
        opp_str = format_move_with_num(opp_fm, opp_turn, opp_san)
        opp_comment = auto_comment_for_move(b, opp_mv)
        b.push(opp_mv)

        usr_str = ""
        if usr_mv is not None:
            usr_fm = b.fullmove_number
            usr_turn = b.turn
            usr_san = b.san(usr_mv)
            usr_str = format_move_with_num(usr_fm, usr_turn, usr_san, "!")
            b.push(usr_mv)

        # Look for matching existing child
        matched = None
        for ch in curr.get("children", []):
            ch_toks = extract_all_move_tokens(ch.get("situation", ""))
            if ch_toks and san_it_to_en(ch_toks[0]) == opp_san:
                ch_my_toks = extract_all_move_tokens(ch.get("myMove", ""))
                if usr_mv is None or not ch_my_toks or san_it_to_en(ch_my_toks[0]) == usr_san:
                    matched = ch
                    break

        is_last = i == len(pairs) - 1
        if matched is not None:
            if is_last and leaf_payload.get("children"):
                matched.setdefault("children", []).extend(leaf_payload["children"])
            curr = matched
        else:
            slug = re.sub(r"[^a-z0-9]+", "", opp_str.lower())[:10]
            nid = unique_id(f"{color_prefix}-m{opp_fm}-{slug}", used_ids)
            if is_last:
                # Preserve original meaningful comment if available
                orig_c = clean_comment_text(leaf_payload.get("situation", ""))
                if orig_c:
                    opp_comment = orig_c
                new_node = {
                    "id": nid,
                    "situation": f"{opp_str} ({opp_comment})",
                    "myMove": usr_str or leaf_payload.get("myMove", ""),
                    "summary": leaf_payload.get("summary", f"Continuazione dopo {opp_str}."),
                    "sequence": f"{opp_str} {usr_str}".strip(),
                    "tag": leaf_payload.get("tag", "TEORIA"),
                    "tagType": leaf_payload.get("tagType", "emerald"),
                    "children": list(leaf_payload.get("children", [])),
                }
            else:
                new_node = {
                    "id": nid,
                    "situation": f"{opp_str} ({opp_comment})",
                    "myMove": usr_str,
                    "summary": f"Sviluppo dopo {opp_str}.",
                    "sequence": f"{opp_str} {usr_str}".strip(),
                    "tag": "TEORIA",
                    "tagType": "emerald",
                    "children": [],
                }
            curr.setdefault("children", []).append(new_node)
            curr = new_node


def process_tree(
    node: dict,
    board: chess.Board,
    user_color: chess.Color,
    is_root: bool,
    used_ids: set[str],
    stats: dict,
) -> None:
    color_prefix = "w" if user_color == chess.WHITE else "b"
    b = board.copy()

    if is_root:
        if user_color == chess.WHITE:
            # w-root plays 1.e4
            try:
                b.push_san("e4")
            except Exception:
                pass
    else:
        raw_sit = node.get("situation", "")
        clean_sit = re.sub(r"^Ramo\s+.*?->\s*", "", raw_sit).strip()
        sit_toks = extract_all_move_tokens(re.sub(r"\([^)]*\)", " ", clean_sit))

        opp_mv = None
        if sit_toks:
            try:
                opp_mv = b.parse_san(san_it_to_en(sit_toks[0]))
            except Exception:
                opp_mv = None

        if opp_mv is not None:
            opp_fm = b.fullmove_number
            opp_turn = b.turn
            opp_san = b.san(opp_mv)
            opp_str = format_move_with_num(opp_fm, opp_turn, opp_san)

            comment = clean_comment_text(raw_sit)
            if not comment:
                comment = auto_comment_for_move(b, opp_mv)

            new_sit = f"{opp_str} ({comment})"
            if new_sit != raw_sit:
                node["situation"] = new_sit
                stats["renamed_sit"] += 1

            b.push(opp_mv)

            # Split multi-move myMove if needed
            split_multi_my_if_needed(node, b, opp_str, used_ids, color_prefix, stats)

            # Push single user move onto board
            my_toks = extract_all_move_tokens(re.sub(r"\([^)]*\)", " ", node.get("myMove", "")))
            my_str_for_seq = ""
            if my_toks:
                try:
                    u_mv = b.parse_san(san_it_to_en(my_toks[0]))
                    u_fm = b.fullmove_number
                    u_turn = b.turn
                    u_san = b.san(u_mv)
                    my_str_for_seq = format_move_with_num(u_fm, u_turn, u_san, "!")
                    b.push(u_mv)
                except Exception:
                    my_str_for_seq = my_toks[0]

            # Keep sequence concise: "<opp> <my>"
            concise_seq = f"{opp_str} {my_str_for_seq}".strip() if my_str_for_seq else opp_str
            if node.get("sequence") != concise_seq:
                node["sequence"] = concise_seq
                stats["cleaned_seq"] += 1
        else:
            # Fallback text cleanup even if board state didn't align
            fallback_comment = clean_comment_text(raw_sit)
            if sit_toks:
                tok0 = sit_toks[0]
                if not fallback_comment:
                    fallback_comment = "Sviluppo"
                new_sit = f"{tok0} ({fallback_comment})"
            else:
                new_sit = re.sub(r"\s*[—–-]\s*(?:Come nella\s+)?(?:La tua partita|Partita Chess\.com)", "", clean_sit, flags=re.IGNORECASE).strip()
            if new_sit and new_sit != raw_sit:
                node["situation"] = new_sit
                stats["renamed_sit"] += 1

            # Fallback: if myMove still has multiple moves, keep only the first move token
            raw_my = node.get("myMove", "")
            my_toks_fb = extract_all_move_tokens(re.sub(r"\([^)]*\)", " ", raw_my))
            if len(my_toks_fb) > 1:
                node["myMove"] = my_toks_fb[0].rstrip("!") + "!"
                stats["split_my"] += 1

    # Before descending into children, check if any child is a misplaced multi-move shortcut
    # (e.g. "5...Cf6 6.Ad2" placed directly under "3.Cc3 Da5!")
    children = node.get("children", [])
    kept_children = []
    relocated = []
    for ch in children:
        ch_sit = ch.get("situation", "")
        ch_sit_clean = re.sub(r"^Ramo\s+.*?->\s*", "", ch_sit).strip()
        ch_toks = extract_all_move_tokens(re.sub(r"\([^)]*\)", " ", ch_sit_clean))
        first_legal = False
        if ch_toks:
            try:
                b.parse_san(san_it_to_en(ch_toks[0]))
                first_legal = True
            except Exception:
                first_legal = False

        if not first_legal and ch.get("sequence"):
            # Try replaying sequence from current board `b` (or see if sequence starts with a prior move)
            seq_toks = extract_all_move_tokens(re.sub(r"\([^)]*\)", " ", ch.get("sequence", "")))
            relocated.append((ch, seq_toks))
        else:
            kept_children.append(ch)

    node["children"] = kept_children

    for ch, seq_toks in relocated:
        # Try finding where seq_toks aligns with `b`
        # Case 1: seq_toks starts after `b`'s last move, or includes `node`'s moves as prefix
        aligned = False
        for skip in range(len(seq_toks)):
            test_b = b.copy()
            pairs: list[tuple[chess.Move, chess.Move | None]] = []
            sub = seq_toks[skip:]
            ok = True
            j = 0
            while j < len(sub):
                try:
                    om = test_b.parse_san(san_it_to_en(sub[j]))
                    test_b.push(om)
                except Exception:
                    ok = False
                    break
                um = None
                if j + 1 < len(sub):
                    try:
                        um = test_b.parse_san(san_it_to_en(sub[j + 1]))
                        test_b.push(um)
                    except Exception:
                        ok = False
                        break
                    j += 2
                else:
                    j += 1
                pairs.append((om, um))
            if ok and pairs:
                find_or_create_path(node, b, pairs, used_ids, color_prefix, ch)
                stats["relocated"] += 1
                aligned = True
                break
        if not aligned:
            # Keep it as-is if it starts from an alternate root (like 1.d4 under w-root)
            # Clean its text at least
            node["children"].append(ch)

    # Deduplicate siblings with same opp_move
    deduped = []
    seen_map: dict[str, dict] = {}
    for ch in node.get("children", []):
        o_toks = extract_all_move_tokens(re.sub(r"\([^)]*\)", " ", ch.get("situation", "")))
        key = san_it_to_en(o_toks[0]) if o_toks else ch.get("situation", "")
        if key in seen_map:
            existing = seen_map[key]
            existing.setdefault("children", []).extend(ch.get("children", []))
            stats["merged_dups"] += 1
        else:
            seen_map[key] = ch
            deduped.append(ch)
    node["children"] = deduped

    for ch in node.get("children", []):
        process_tree(ch, b, user_color, False, used_ids, stats)


def main() -> None:
    html = INDEX_PATH.read_text(encoding="utf-8")
    start_idx, end_idx = extract_default_data_span(html)
    data = js_object_to_json(html[start_idx:end_idx])

    used_ids: set[str] = set()
    collect_all_ids(data["white"], used_ids)
    collect_all_ids(data["black"], used_ids)

    stats = {"renamed_sit": 0, "split_my": 0, "cleaned_seq": 0, "relocated": 0, "merged_dups": 0}
    process_tree(data["white"], chess.Board(), chess.WHITE, True, used_ids, stats)
    process_tree(data["black"], chess.Board(), chess.BLACK, True, used_ids, stats)

    new_js = serialize_default_data(data)
    new_html = html[:start_idx] + new_js + html[end_idx:]

    new_ver = f"v96_clean_names_{datetime.now().strftime('%Y%m%d_%H%M')}"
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

    INDEX_PATH.write_text(new_html, encoding="utf-8")
    print("Cleanup stats:", stats, "Cache:", new_ver)


if __name__ == "__main__":
    main()
