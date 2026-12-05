"""
監査ログ（audit.jsonl）

v2 設計 §5.2 に対応。ゲートウェイがツール呼び出し 1 回につき 1 行書く。

- 書くのは `Gateway.call()`（ツール呼び出しの外側）だけ。`Warehouse.query()` は書かない。
- 拒否（ガードレール違反・SemanticError・クォータ超過など）も 1 行書く。
- 引数の全文は載せない（`args_hash` のみ）。機微が混ざる恐れがあるため。
- `question` などの自由文は、長さを切り詰め、メール・電話番号をマスクしてから載せる。
- `metric_names` / `dimensions` は、意味層に定義された名前だけをそのまま載せる。
  それ以外（クライアントが送った任意の文字列）はマスクと短い上限をかける。
- 拒否（denied）の `error` には、クライアント由来の文字列を入れない。ゲートウェイが
  error_code ごとの定型文（ガードレール違反は種別）を書く。
- 追記に失敗したら AuditWriteError を投げる。ゲートウェイはこれを受けて
  ツール呼び出しを失敗させる（fail closed: 監査の無い回答は出さない）。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from typing import Any, Iterable

AUDIT_LOG_PATH = os.environ.get("AUDIT_LOG_PATH", "/workspace/warehouse/audit.jsonl")

# 監査に載せる自由文の上限（文字数）。超えた分は切り詰めて末尾に印を付ける。
MAX_FREE_TEXT_CHARS = 500
# 意味層に無い指標名・軸名の上限（文字数）と、配列の要素数の上限。
MAX_NAME_CHARS = 64
MAX_NAMES = 20

# 監査行の必須フィールド。eval（E5）と README の表はこの定義を正とする。
AUDIT_FIELDS = (
    "timestamp",
    "principal",
    "tool_used",
    "outcome",          # ok / denied / error
    "error_code",
    "error",
    "question",
    "lookup",           # 検索系ツールで何を探したか（マスク済み）
    "args_hash",
    "metric_names",
    "dimensions",
    "generated_sql",
    "semantic_explain",
    "row_count",
    "truncated",
    "screened",         # 戻り値のマスク件数（P3 で実装。それまで 0）
    "duration_ms",
    "warehouse_path",
    "table_snapshot_time",
)

OUTCOMES = ("ok", "denied", "error")

_EMAIL = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
# 日本の電話番号の代表的な書き方（ハイフン/スペース区切り / +81 / 10〜11 桁の連続）。
# 取りこぼしはありうる（多層防御の一枚であって強制ではない）。
_PHONE = re.compile(
    r"(?<!\d)(?:\+81[- ]?\d{1,4}[- ]?\d{1,4}[- ]?\d{3,4}"
    r"|0\d{1,4}[- ]\d{1,4}[- ]\d{3,4}"
    r"|0\d{9,10})(?!\d)"
)


class AuditWriteError(Exception):
    """監査ログに追記できなかった。"""


def mask_text(value: Any, max_chars: int = MAX_FREE_TEXT_CHARS) -> str | None:
    """自由文を監査に載せられる形にする（マスク + 長さ上限）。"""
    if value is None:
        return None
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    text = _EMAIL.sub("[email]", text)
    text = _PHONE.sub("[phone]", text)
    if len(text) > max_chars:
        text = text[:max_chars] + f"…(truncated {len(text) - max_chars} chars)"
    return text


def audit_names(value: Any, known: Iterable[str]) -> list[str] | None:
    """指標名・軸名の配列を監査に載せられる形にする。

    意味層に定義された名前はそのまま残す（カバレッジ集計に使う）。
    定義されていない名前はクライアントが任意に送れる文字列なので、
    マスクと短い上限（MAX_NAME_CHARS）をかける。文字列以外は "[invalid]"。
    要素数も MAX_NAMES で打ち切る。
    """
    if value is None:
        return None
    items = value if isinstance(value, list) else [value]
    known_set = set(known)
    out: list[str] = []
    for item in items[:MAX_NAMES]:
        if isinstance(item, str) and item in known_set:
            out.append(item)
        elif isinstance(item, str):
            out.append(mask_text(item, MAX_NAME_CHARS))
        else:
            out.append("[invalid]")
    if len(items) > MAX_NAMES:
        out.append(f"…(truncated {len(items) - MAX_NAMES} items)")
    return out


def args_hash(args: Any) -> str:
    """引数の正規化 JSON の SHA-256。同じ引数の呼び出しを突き合わせるのに使う。"""
    canonical = json.dumps(args, ensure_ascii=False, sort_keys=True, default=str, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class AuditLog:
    """JSON Lines の追記専用シンク。"""

    def __init__(self, path: str = AUDIT_LOG_PATH):
        self.path = path

    def write(self, record: dict[str, Any]) -> None:
        missing = [k for k in AUDIT_FIELDS if k not in record]
        if missing:
            raise AuditWriteError(f"監査行に必須フィールドがありません: {missing}")
        if record["outcome"] not in OUTCOMES:
            raise AuditWriteError(f"不明な outcome: {record['outcome']!r}")
        line = json.dumps(record, ensure_ascii=False, default=str) + "\n"
        try:
            parent = os.path.dirname(self.path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(line)
                f.flush()
        except OSError as e:
            raise AuditWriteError(f"{type(e).__name__}: {e}") from e
