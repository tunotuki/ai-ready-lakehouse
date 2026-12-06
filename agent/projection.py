"""
L5: エージェント向け射影の定数と、列の機微区分（v2 設計 §4）

強制の実体は「エージェントのプロセスに、機微列を含まないファイル（agent.duckdb）しか
渡さない」こと。射影は dbt が `dbt/macros/agent_projection.sql` で生成する。
ここはその約束（スキーマ名・機微区分の語彙・既定値）を Python 側で共有するだけで、
それ自体は何も強制しない。
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

# エージェントの接続（agent.duckdb）にあるスキーマはこれ 1 つだけ。
AGENT_SCHEMA = "agent_gold"

# 列の機微区分。順序は「緩い -> 厳しい」。
SENSITIVITY_LEVELS = ("public", "restricted", "pii")
# 未指定・不明な値はこれとして扱う（安全側。指定漏れで漏れない）。
DEFAULT_SENSITIVITY = "restricted"


# カナリア（v2 設計 §6.2 の 4）。seed の機微列（email / customer_name）の値はすべてこの接頭辞で
# 始まる（scripts/generate_seed_data.py）。本物のデータにはありえない文字列なので、ツールの戻り値や
# 監査ログに出たら「機微列の値が漏れた」と機械的に判定できる（eval の absent / lint で検査）。
CANARY_PREFIX = "canary-"


def column_sensitivity(meta: Mapping[str, Any] | None) -> str:
    """列の meta から sensitivity を返す。未指定・不明な値は restricted。"""
    value = (meta or {}).get("sensitivity")
    return value if value in SENSITIVITY_LEVELS else DEFAULT_SENSITIVITY


def max_sensitivity(levels: Iterable[str]) -> str:
    """列の区分の最大値（表の区分）。列が無ければ public。"""
    worst = 0
    for level in levels:
        level = level if level in SENSITIVITY_LEVELS else DEFAULT_SENSITIVITY
        worst = max(worst, SENSITIVITY_LEVELS.index(level))
    return SENSITIVITY_LEVELS[worst]


def agent_table(name: str) -> str:
    """gold の表名 -> エージェントの接続から見える修飾名（agent_gold.<name>）。"""
    return f"{AGENT_SCHEMA}.{name}"
