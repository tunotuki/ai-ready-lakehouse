"""
ガードレール — 三層防御

設計ドキュメント §7 に対応:
  層1: 接続（射影ファイル + read_only + 外部アクセス無効 + 設定ロック） -> warehouse.py
  層2: 実行時制限（行数/時間/リトライ）  -> warehouse.py + ここ
  層3: SQL構文解析（AST検査）           -> ここ

v2 設計 §4.2 により、強制の境界は層1（L5: エージェントに機微列を含まない agent.duckdb だけを
渡し、DuckDB が外部アクセスを拒否する）。層3 は多層防御で、境界とは見なさない。
ここをすり抜けても、接続から見えるのは agent_gold の射影だけ。

「プロンプトで禁止する」はアクセス制御にならない。必ずコードで強制する。
postgres-mcp が pglast を使うのと同じ発想で、ここでは sqlglot で AST を検査する。
"""
from __future__ import annotations

import re

import sqlglot
from sqlglot import exp
from sqlglot.optimizer.scope import traverse_scope

from agent.projection import AGENT_SCHEMA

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

# 参照を許可するスキーマ（許可リスト、完全一致）。ここに無いスキーマは、名前を列挙せずとも拒否される。
# エージェントの接続（agent.duckdb）には agent_gold しか無い（v2 設計 §4.2）。ここは
# 多層防御として同じ範囲を AST でも縛るだけで、境界は接続側（warehouse.py）が担う。
_ALLOWED_SCHEMAS = {AGENT_SCHEMA}

# テーブル／スキーマ識別子として許す形。'x.csv' や '/etc/passwd' のような
# ファイルパス風の名前（DuckDB はテーブルが無いとファイルとして読もうとする）をここで落とす。
_PLAIN_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

# 危険な関数（ファイル/ネットワークアクセス）。
# 多層防御の補助。テーブル位置の関数は下の許可リストが全拒否するので、
# こちらは SELECT 句や WHERE 句などスカラー位置に置かれた呼び出しを拾う。
_BLOCKED_FUNCTIONS = {
    "read_csv", "read_csv_auto", "read_parquet", "read_json", "read_json_auto",
    "read_text", "read_blob", "glob", "copy", "install", "load",
    "httpfs", "shell", "system",
    "read_ndjson", "read_ndjson_auto", "parquet_scan", "parquet_metadata",
}
# 名前の前方一致で拒否する関数（read_* / duckdb_* / pragma_* / *_scan）
_BLOCKED_FUNCTION_PREFIXES = ("read_", "duckdb_", "pragma_")
_BLOCKED_FUNCTION_SUFFIXES = ("_scan",)

# sqlglot が専用ノードにパースするファイル読み取り（Anonymous ではないので名前リストに掛からない）
_FILE_READ_NODES = tuple(
    getattr(exp, n) for n in ("ReadCSV", "ReadParquet") if hasattr(exp, n)
)


def _is_blocked_function(name: str) -> bool:
    n = name.lower()
    return (
        n in _BLOCKED_FUNCTIONS
        or n.startswith(_BLOCKED_FUNCTION_PREFIXES)
        or n.endswith(_BLOCKED_FUNCTION_SUFFIXES)
    )


def _cte_reference_ids(tree: exp.Expression) -> set[int]:
    """CTE を指している Table ノードの id を返す（スコープ解決つき）。

    スキーマ無しのテーブル名が許されるのは、同じクエリ内で定義された CTE を
    指しているときだけ。名前の一致だけで判定すると別スコープの CTE 名で
    実テーブルを指せてしまうので、sqlglot のスコープ解析を使う。
    """
    try:
        scopes = traverse_scope(tree)
    except Exception as e:  # 解析できないものは通さない（fail closed）
        raise GuardrailViolation(f"SQL の構造を解析できませんでした: {e}", "parse_error")
    ids: set[int] = set()
    for scope in scopes:
        for table in scope.tables:
            if not table.db and not table.catalog and table.name in scope.cte_sources:
                ids.add(id(table))
    return ids


class GuardrailViolation(Exception):
    """SQL がガードレールに違反した。LLM に理由を返して修正させる。

    メッセージには SQL の断片（パーサーのエラー文脈、テーブル名など）が入りうる。
    監査ログには `kind`（違反の種別）だけを書き、メッセージは書かない。
    """

    KINDS = (
        "empty",
        "parse_error",
        "multiple_statements",
        "not_select",
        "forbidden_operation",
        "table_not_allowed",
        "file_function",
        "blocked_function",
    )

    def __init__(self, message: str, kind: str):
        if kind not in self.KINDS:
            raise ValueError(f"unknown guardrail kind: {kind!r}")
        super().__init__(message)
        self.kind = kind


def validate_sql(sql: str) -> dict:
    """SELECT 文であることを AST レベルで検証する。

    Raises: GuardrailViolation
    Returns: 検査結果のメタ情報（監査ログ用）
    """
    sql_stripped = sql.strip().rstrip(";").strip()
    if not sql_stripped:
        raise GuardrailViolation("空のクエリです。", "empty")

    # --- 複文の拒否 (「SELECT 1; DROP TABLE x」対策) ---
    try:
        statements = sqlglot.parse(sql_stripped, dialect=DIALECT)
    except Exception as e:
        raise GuardrailViolation(f"SQL を解析できませんでした: {e}", "parse_error")

    statements = [s for s in statements if s is not None]
    if len(statements) == 0:
        raise GuardrailViolation("有効なステートメントがありません。", "empty")
    if len(statements) > 1:
        raise GuardrailViolation(
            f"複数のステートメントは実行できません（{len(statements)}件検出）。"
            f" 1つの SELECT 文のみ許可されています。",
            "multiple_statements",
        )

    tree = statements[0]

    # --- トップレベルが SELECT / WITH...SELECT であること ---
    root = tree
    if isinstance(root, exp.With):
        root = root.this
    if not isinstance(root, _ALLOWED_ROOT):
        raise GuardrailViolation(
            f"SELECT 文のみ実行できます（検出: {type(root).__name__}）。"
            f" このエージェントは読み取り専用です。",
            "not_select",
        )

    # --- 禁止ノードの走査（サブクエリ内も含む） ---
    for node in tree.walk():
        if isinstance(node, _FORBIDDEN_NODES):
            raise GuardrailViolation(
                f"許可されていない操作です: {type(node).__name__}。"
                f" 読み取り専用のため、データ変更・トランザクション制御・設定変更はできません。",
                "forbidden_operation",
            )

    # --- 参照テーブルの検査（許可リスト方式） ---
    # 参照してよいのは「agent_gold スキーマの plain な識別子テーブル」と「同一クエリ内の CTE」だけ。
    # テーブル関数・文字列リテラル・ファイルパス風の名前・catalog 修飾はすべて拒否する。
    cte_refs = _cte_reference_ids(tree)
    referenced: list[str] = []
    for table in tree.find_all(exp.Table):
        if id(table) in cte_refs:
            continue

        if not isinstance(table.this, exp.Identifier):
            raise GuardrailViolation(
                "テーブル関数やテーブル以外の式は FROM に置けません。"
                f" 参照できるのは {AGENT_SCHEMA} スキーマのテーブル（schema.table）だけです。",
                "table_not_allowed",
            )

        db = table.db or ""
        name = table.name or ""
        referenced.append(f"{db}.{name}".lower() if db else name.lower())

        if _schema_leaf(db.lower()) in _BLOCKED_SCHEMA_LEAVES:
            raise GuardrailViolation(
                f"スキーマ '{db}' へのアクセスは許可されていません。"
                f" エージェントは {AGENT_SCHEMA} スキーマのテーブルのみ参照できます。",
                "table_not_allowed",
            )
        if name.lower() in _BLOCKED_SCHEMA_LEAVES or _schema_leaf(name.lower()) in _BLOCKED_SCHEMA_LEAVES:
            raise GuardrailViolation(f"'{name}' へのアクセスは許可されていません。", "table_not_allowed")

        if (
            table.catalog
            or not db
            or not _PLAIN_IDENTIFIER.match(db)
            or not _PLAIN_IDENTIFIER.match(name)
            or db.lower() not in _ALLOWED_SCHEMAS
        ):
            raise GuardrailViolation(
                "このテーブル参照は許可されていません。"
                f" 参照できるのは {AGENT_SCHEMA} スキーマのテーブル（例: {AGENT_SCHEMA}.fct_orders）だけです。",
                "table_not_allowed",
            )

    # --- 危険関数の検査（スカラー位置も含む補助的な層） ---
    for node in tree.walk():
        if isinstance(node, _FILE_READ_NODES):
            raise GuardrailViolation(
                "ファイル読み取り関数は使用できません（ファイル/ネットワークアクセスのため）。",
                "file_function",
            )
        if isinstance(node, exp.Anonymous):
            fname = node.this if isinstance(node.this, str) else ""
            if _is_blocked_function(fname):
                raise GuardrailViolation(
                    f"関数 '{fname.lower()}' は使用できません（ファイル/ネットワークアクセスのため）。",
                    "blocked_function",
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
