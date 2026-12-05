"""
戻り値のスクリーニング（L3 の多層防御）

v2 設計 §5.1「戻り値のスクリーニング」に対応。

ゲートウェイは、ツールが返す行（`rows`）・列名（`columns`）・エラー文（`error`）を
エージェントへ渡す前にここを通す。

  - 文字列のメールアドレス・電話番号のパターンを `[email]` / `[phone]` に置き換える
    （セルの中のリスト・構造体も再帰的に見る）
  - 長すぎる文字列セルを MAX_CELL_CHARS で切り詰める
  - 行数が上限を超えていたら切り詰め、`truncated: true` にする

**これは強制ではない。** 強制は L5（エージェントに機微列を含まない agent.duckdb だけを
渡すこと、v2 設計 §4）が担う。パターン検出は取りこぼす（偽陰性率は測っていない）。
ここは「射影の設定を誤った」「生 SQL でリテラルを作った」ときに、もう一枚で止めるためのもの。

マスクのパターンは監査ログ（agent/audit.py の mask_text）と共有する。
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Any

# ローカル部の前に境界（lookbehind）を置く。境界が無いと、'@' の無い英数字の連続に対して
# 開始位置ごとに末尾まで読んで戻るので二乗時間になる（100k 文字で 18 秒）。境界があると
# 試すのは連続の先頭 1 か所だけになり、線形になる。マッチする範囲は境界なしと同じ
# （最左一致の開始位置は、もともと連続の先頭だから）。
EMAIL_PATTERN = re.compile(r"(?<![A-Za-z0-9._%+\-])[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
# 日本の電話番号の代表的な書き方（ハイフン/スペース区切り / +81 / 10〜11 桁の連続）。
# 前後が数字のときは当てない（ORD0000001 のような ID の一部に当てないため）。
PHONE_PATTERN = re.compile(
    r"(?<!\d)(?:\+81[- ]?\d{1,4}[- ]?\d{1,4}[- ]?\d{3,4}"
    r"|0\d{1,4}[- ]\d{1,4}[- ]\d{3,4}"
    r"|0\d{9,10})(?!\d)"
)

# 1 セルの文字列の上限（文字数）。超えた分は切り詰めて印を付ける。
MAX_CELL_CHARS = int(os.environ.get("SCREEN_MAX_CELL_CHARS", "1000"))
# 再帰の深さの上限（LIST の LIST …）。これより深い値は文字列化せず "[nested]" にする。
_MAX_DEPTH = 8


def mask_patterns(text: str) -> tuple[str, int]:
    """メール・電話番号をマスクし、(マスク後の文字列, 置き換えた件数) を返す。"""
    n_email = 0
    if "@" in text:  # '@' が無ければメールの正規表現は走らせない
        text, n_email = EMAIL_PATTERN.subn("[email]", text)
    text, n_phone = PHONE_PATTERN.subn("[phone]", text)
    return text, n_email + n_phone


@dataclass
class ScreeningReport:
    masked: int = 0           # パターンを置き換えた値の数（セル・列名・エラー文）
    truncated_cells: int = 0  # 切り詰めた文字列セルの数
    dropped_rows: int = 0     # 行数上限で落とした行の数

    @property
    def screened(self) -> int:
        """監査の `screened`: 書き換えた値の数（マスク + 切り詰め）。"""
        return self.masked + self.truncated_cells

    def to_dict(self) -> dict[str, Any]:
        return {
            "masked": self.masked,
            "truncated_cells": self.truncated_cells,
            "dropped_rows": self.dropped_rows,
            "note": (
                "戻り値の一部をマスクまたは切り詰めました（メール・電話番号のパターン、長すぎる値）。"
                "マスクされた値を推測して補わないでください。"
            ),
        }


class _Screener:
    def __init__(self, report: ScreeningReport, max_cell_chars: int):
        self.report = report
        self.max_cell_chars = max_cell_chars

    def text(self, value: str, *, cell: bool) -> str:
        masked, n = mask_patterns(value)
        if n:
            self.report.masked += 1
        if cell and len(masked) > self.max_cell_chars:
            self.report.truncated_cells += 1
            masked = masked[: self.max_cell_chars] + f"…(truncated {len(masked) - self.max_cell_chars} chars)"
        return masked

    def value(self, value: Any, depth: int = 0) -> Any:
        if isinstance(value, str):
            return self.text(value, cell=True)
        if depth >= _MAX_DEPTH and isinstance(value, (list, tuple, dict)):
            self.report.masked += 1
            return "[nested]"
        if isinstance(value, (list, tuple)):
            return [self.value(v, depth + 1) for v in value]
        if isinstance(value, dict):
            return {self.text(str(k), cell=False): self.value(v, depth + 1) for k, v in value.items()}
        return value


def screen_result(
    result: dict[str, Any],
    *,
    max_rows: int,
    max_cell_chars: int = MAX_CELL_CHARS,
) -> ScreeningReport:
    """ツールの戻り値をその場で書き換え、何をしたかを返す。

    対象は `rows` / `columns` / `error` だけ。`generated_sql` や `semantic_explain`
    （意味層が組んだもの）、カタログの説明文（リポジトリの YAML）は対象にしない。
    """
    report = ScreeningReport()
    s = _Screener(report, max_cell_chars)

    if isinstance(result.get("error"), str):
        result["error"] = s.text(result["error"], cell=False)

    # 列名をマスクした結果が既存の列名と重なると、行の dict でキーが衝突して値が消える。
    # 重なったら `[email]#2` のように番号を付けて区別する（元の列名 -> 新しい列名）
    key_cache: dict[str, str] = {}
    used: set[str] = set()

    def column_name(key: str, *, count: bool) -> str:
        if key in key_cache:
            return key_cache[key]
        masked = s.text(key, cell=False) if count else mask_patterns(key)[0]
        name, i = masked, 2
        while name in used:
            name, i = f"{masked}#{i}", i + 1
        used.add(name)
        key_cache[key] = name
        return name

    if isinstance(result.get("columns"), list):
        result["columns"] = [column_name(str(c), count=True) for c in result["columns"]]

    rows = result.get("rows")
    if isinstance(rows, list):
        if len(rows) > max_rows:
            report.dropped_rows = len(rows) - max_rows
            rows = rows[:max_rows]
            result["truncated"] = True
        # 行の dict のキー（= 列名）もマスクするが、件数は上の `columns` で 1 列 1 回だけ数える
        # （行ごとに数えると件数が膨らむ）
        screened_rows = []
        for row in rows:
            if not isinstance(row, dict):
                screened_rows.append(s.value(row))
                continue
            new_row = {}
            for k, v in row.items():
                new_row[column_name(str(k), count=False)] = s.value(v)
            screened_rows.append(new_row)
        result["rows"] = screened_rows
        result["row_count"] = len(screened_rows)

    if report.screened or report.dropped_rows:
        result["screening"] = report.to_dict()
    return report
