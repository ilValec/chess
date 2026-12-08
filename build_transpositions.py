import json
import re
from datetime import datetime
from pathlib import Path
import chess

from sync_chess_variants import (
    extract_default_data_span,
    js_object_to_json,
)
from extend_tree_to_12 import extract_all_move_tokens, san_it_to_en

INDEX_PATH = Path(__file__).resolve().parent / "index.html"


def first_move_key(text: str) -> str:
    """Return canonical English SAN of the first move token in text, or empty string."""
    cleaned = re.sub(r"\([^)]*\)", " ", text or "")
    toks = extract_all_move_tokens(cleaned)
    return san_it_to_en(toks[0]) if toks else ""


def compute_transposition_map(default_data: dict) -> dict[str, list[str]]:
    """
    Walk white and black trees with python-chess to compute exact board FEN/EPD
    for every node, and return { node_id: [other_node_ids...] } for nodes that
    share the exact same position and offer additional continuations.
    """
    trans_map: dict[str, list[str]] = {}

    for color_key, user_color in [("white", chess.WHITE), ("black", chess.BLACK)]:
        epd_groups: dict[str, list[dict]] = {}

        def walk(node: dict, board: chess.Board, is_root: bool) -> None:
            cur = board.copy()
            if is_root:
                if user_color == chess.WHITE:
                    try:
                        cur.push_san("e4")
                    except Exception:
                        pass
            else:
                st = extract_all_move_tokens(re.sub(r"\([^)]*\)", " ", node.get("situation", "")))
                mt = extract_all_move_tokens(re.sub(r"\([^)]*\)", " ", node.get("myMove", "")))
                ok = True
                for t in st + mt:
                    try:
                        cur.push_san(san_it_to_en(t))
                    except Exception:
                        ok = False
                        break
                if ok and st and node.get("id"):
                    epd = cur.epd()
                    epd_groups.setdefault(epd, []).append(node)

            for ch in node.get("children", []):
                walk(ch, cur, False)

        root = default_data.get(color_key)
        if isinstance(root, dict):
            walk(root, chess.Board(), True)

        for epd, nodes in epd_groups.items():
            if len(nodes) < 2:
                continue
            # Sort richest nodes first so main lines appear first
            nodes_sorted = sorted(nodes, key=lambda n: len(n.get("children", [])), reverse=True)
            for n in nodes_sorted:
                nid = n.get("id")
                own_moves = {first_move_key(c.get("situation", "")) for c in n.get("children", [])}
                targets = []
                for other in nodes_sorted:
                    oid = other.get("id")
                    if not oid or oid == nid:
                        continue
                    other_moves = {first_move_key(c.get("situation", "")) for c in other.get("children", [])}
                    if other_moves - own_moves:
                        targets.append(oid)
                if targets:
                    trans_map[nid] = targets

    return trans_map


def update_transpositions_in_html(html_text: str, default_data: dict) -> tuple[str, int]:
    """Insert or replace `const TRANSPOSITION_MAP = ...;` in index.html."""
    trans_map = compute_transposition_map(default_data)
    js_block = f"const TRANSPOSITION_MAP = {json.dumps(trans_map, ensure_ascii=False, separators=(',', ':'))};"

    pattern = re.compile(r"const\s+TRANSPOSITION_MAP\s*=\s*\{.*?\};", re.S)
    if pattern.search(html_text):
        new_html = pattern.sub(lambda _: js_block, html_text, count=1)
    else:
        _, end_idx = extract_default_data_span(html_text)
        # Insert right after the closing semicolon of DEFAULT_DATA
        semi_idx = html_text.find(";", end_idx)
        insert_pos = (semi_idx + 1) if semi_idx != -1 else end_idx
        new_html = html_text[:insert_pos] + "\n    " + js_block + html_text[insert_pos:]

    return new_html, len(trans_map)


def main() -> None:
    html = INDEX_PATH.read_text(encoding="utf-8")
    a, b = extract_default_data_span(html)
    data = js_object_to_json(html[a:b])
    new_html, count = update_transpositions_in_html(html, data)

    new_ver = f"v97_transpositions_{datetime.now().strftime('%Y%m%d_%H%M')}"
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
    INDEX_PATH.write_text(new_html, encoding="utf-8")
    print(f"Updated TRANSPOSITION_MAP with {count} linked nodes. Cache: {new_ver}")


if __name__ == "__main__":
    main()
