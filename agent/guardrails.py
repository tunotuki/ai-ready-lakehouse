"""
ガードレール — 三層防御

設計ドキュメント §7 に対応:
  層1: DBロール（read_only 接続）      -> warehouse.py
  層2: 実行時制限（行数/時間/リトライ）  -> warehouse.py + ここ
  層3: SQL構文解析（AST検査）           -> ここ

「プロンプトで禁止する」はアクセス制御にならない。必ずコードで強制する。
postgres-mcp が pglast を使うのと同じ発想で、ここでは sqlglot で AST を検査する。
"""
from __future__ import annotations

import sqlglot
from sqlglot import exp

DIALECT = "duckdb"

# 許可するトップレベル式（SELECT と、SELECT に還元される WITH のみ）
_ALLOWED_ROOT = (exp.Select, exp.Union, exp.Subquery)

# 明示的に拒否する式クラス
_FORBIDDEN_NODES = (
    exp.Insert, exp.Update, exp.Delete, exp.Drop, exp.Create,
    exp.Alter, exp.TruncateTable, exp.Grant,
    exp.Commit, exp.Rollback, exp.Transaction,
    exp.Set, exp.Use, exp.Command, exp.Copy,
)

# アクセス禁止のスキーマ／テーブル
# dbt-duckdb は "main_gold" のように target prefix を付けるため、
# 末尾セグメントで判定する（main_bronze / bronze どちらも弾く）。
_BLOCKED_SCHEMA_LEAVES = {
    "information_schema", "pg_catalog", "duckdb_internal",
    "bronze", "silver", "raw",   # エージェントは gold 層のみ
}


def _schema_leaf(name: str) -> str:
    """'main_bronze' -> 'bronze' / 'bronze' -> 'bronze'"""
    return name.split("_")[-1] if name else ""

# 危険な関数（ファイル/ネットワークアクセス）
_BLOCKED_FUNCTIONS = {
    "read_csv", "read_csv_auto", "read_parquet", "read_json", "read_json_auto",
    "read_text", "read_blob", "glob", "copy", "install", "load",
    "httpfs", "shell", "system",
}


class GuardrailViolation(Exception):
    """SQL がガードレールに違反した。LLM に理由を返して修正させる。"""


def validate_sql(sql: str) -> dict:
    """SELECT 文であることを AST レベルで検証する。

    Raises: GuardrailViolation
    Returns: 検査結果のメタ情報（監査ログ用）
    """
    sql_stripped = sql.strip().rstrip(";").strip()
    if not sql_stripped:
        raise GuardrailViolation("空のクエリです。")

    # --- 複文の拒否 (「SELECT 1; DROP TABLE x」対策) ---
    try:
        statements = sqlglot.parse(sql_stripped, dialect=DIALECT)
    except Exception as e:
        raise GuardrailViolation(f"SQL を解析できませんでした: {e}")

    statements = [s for s in statements if s is not None]
    if len(statements) == 0:
        raise GuardrailViolation("有効なステートメントがありません。")
    if len(statements) > 1:
        raise GuardrailViolation(
            f"複数のステートメントは実行できません（{len(statements)}件検出）。"
            f" 1つの SELECT 文のみ許可されています。"
        )

    tree = statements[0]

    # --- トップレベルが SELECT / WITH...SELECT であること ---
    root = tree
    if isinstance(root, exp.With):
        root = root.this
    if not isinstance(root, _ALLOWED_ROOT):
        raise GuardrailViolation(
            f"SELECT 文のみ実行できます（検出: {type(root).__name__}）。"
            f" このエージェントは読み取り専用です。"
        )

    # --- 禁止ノードの走査（サブクエリ内も含む） ---
    for node in tree.walk():
        if isinstance(node, _FORBIDDEN_NODES):
            raise GuardrailViolation(
                f"許可されていない操作です: {type(node).__name__}。"
                f" 読み取り専用のため、データ変更・トランザクション制御・設定変更はできません。"
            )

    # --- 参照テーブルの検査 ---
    referenced: list[str] = []
    for table in tree.find_all(exp.Table):
        db = (table.db or "").lower()
        name = (table.name or "").lower()
        full = f"{db}.{name}" if db else name
        referenced.append(full)

        if _schema_leaf(db) in _BLOCKED_SCHEMA_LEAVES:
            raise GuardrailViolation(
                f"スキーマ '{db}' へのアクセスは許可されていません。"
                f" エージェントは gold スキーマのテーブルのみ参照できます。"
            )
        if _schema_leaf(name) in _BLOCKED_SCHEMA_LEAVES or name in _BLOCKED_SCHEMA_LEAVES:
            raise GuardrailViolation(
                f"'{name}' へのアクセスは許可されていません。"
            )

    # --- 危険関数の検査 ---
    for fn in tree.find_all(exp.Anonymous):
        fname = (fn.this or "").lower() if isinstance(fn.this, str) else ""
        if fname in _BLOCKED_FUNCTIONS:
            raise GuardrailViolation(
                f"関数 '{fname}' は使用できません（ファイル/ネットワークアクセスのため）。"
            )

    return {
        "ok": True,
        "referenced_tables": sorted(set(referenced)),
        "statement_type": type(root).__name__,
    }


def enforce_limit(sql: str, max_rows: int) -> str:
    """LIMIT がなければ強制的に付与する。既存 LIMIT が上限超なら縮める。"""
    sql_stripped = sql.strip().rstrip(";").strip()
    try:
        tree = sqlglot.parse_one(sql_stripped, dialect=DIALECT)
    except Exception:
        return f"SELECT * FROM ({sql_stripped}) LIMIT {max_rows}"

    root = tree.this if isinstance(tree, exp.With) else tree
    existing = root.args.get("limit") if hasattr(root, "args") else None

    if existing is not None:
        try:
            n = int(existing.expression.this)
            if n <= max_rows:
                return sql_stripped
        except Exception:
            pass

    # LIMIT を差し替え / 付与
    return f"SELECT * FROM (\n{sql_stripped}\n) AS _guarded LIMIT {max_rows}"
