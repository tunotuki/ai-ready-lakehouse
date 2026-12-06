"""
ツール定義 — ツール面の唯一の正本（名前・説明・引数の JSON Schema）

v2 設計 §5.1 に対応。MCP の `list_tools`（agent/server.py）と、ゲートウェイの引数検証
（agent/gateway.py）は、どちらもここの定義を使う。説明と検証がずれないようにするため。
このモジュールは `mcp` に依存しない（eval とゲートウェイから import できるように）。

ツール面は 2 つ:

  default  既定。MCP サーバー `agent.server` が公開する。生 SQL は無い
             list_metrics / get_metric_detail / query_metrics / search_tables / get_table_schema /
             find_context（P4。用語 → 定義文脈・指標・関係・リネージ）
  analyst  別エントリ `agent.server_analyst`（ENABLE_RAW_SQL=1 が必須）だけが公開する
             default + execute_sql

`execute_sql` を既定から外す理由（§9 判断 3）: 逃げ道があると、意味層のカバー不足が
「生 SQL で答えた」に紛れて見えなくなる。既定のゲートウェイに `execute_sql` が呼ばれたら
`unknown_tool` で拒否し、監査に `tool_used: execute_sql` で残す（生 SQL の需要 = 意味層の
カバレッジ不足の KPI、ADR-004）。

引数の検証（§5.1「引数のスクリーニング」）:
  - 型・最大長・配列の要素数・整数の範囲・名前の文字種（`^[A-Za-z_][A-Za-z0-9_]*$`）
  - 未知の引数は拒否（additionalProperties: false）。`question`（監査用の元の質問）は全ツールで受け付ける
  - 値が null の引数は「指定なし」として扱う（クライアントが省略可能な引数に null を送るため）
  - 指標名・軸名・テーブル名が実在するかは、意味層・カタログが検査する（ここは形だけ）
"""
from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Iterable

from jsonschema import Draft202012Validator, validators

from agent.warehouse import MAX_ROWS

SURFACE_DEFAULT = "default"
SURFACE_ANALYST = "analyst"
SURFACES = (SURFACE_DEFAULT, SURFACE_ANALYST)

RAW_SQL_ENV = "ENABLE_RAW_SQL"

# 引数の上限（文字数・要素数）
MAX_QUESTION_CHARS = 2000
MAX_NAME_CHARS = 64
MAX_METRICS = 20
MAX_DIMENSIONS = 8
MAX_SEARCH_CHARS = 200
MAX_SEARCH_RESULTS = 20
MAX_SQL_CHARS = 10_000
MAX_TERM_CHARS = 100

_NAME = r"^[A-Za-z_][A-Za-z0-9_]*$"
_QUALIFIED_NAME = r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)?$"
_DATE = r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$"


def _name(description: str) -> dict[str, Any]:
    return {"type": "string", "minLength": 1, "maxLength": MAX_NAME_CHARS, "pattern": _NAME,
            "description": description}


def _question() -> dict[str, Any]:
    return {"type": "string", "maxLength": MAX_QUESTION_CHARS,
            "description": "元のユーザー質問（監査ログ用。メール・電話番号はマスクして記録）"}


def _object(properties: dict[str, Any], required: Iterable[str] = ()) -> dict[str, Any]:
    # question（元のユーザー質問）は全ツールで受け付ける。ゲートウェイがマスクして監査に残す
    properties = {**properties, "question": _question()}
    schema: dict[str, Any] = {"type": "object", "properties": properties, "additionalProperties": False}
    req = list(required)
    if req:
        schema["required"] = req
    return schema


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    input_schema: dict[str, Any]


# ---------------------------------------------------------------------------
# 定義。説明文に入る「利用可能な名前」だけは実行時に差し込む（検証のスキーマは固定）。


def _specs(metric_names: list[str], table_names: list[str]) -> dict[str, ToolSpec]:
    return {
        "list_metrics": ToolSpec(
            "list_metrics",
            "意味層で定義されている指標(メトリクス)の一覧を返す。"
            "データに関する質問を受けたら、まずこのツールを呼んで"
            "該当する指標が定義済みかを確認すること。"
            "定義済みの指標があれば query_metrics を使うこと（集計の正しさが保証される）。",
            _object({}),
        ),
        "get_metric_detail": ToolSpec(
            "get_metric_detail",
            "指定した指標の詳細（正確な定義、単位、内包されるフィルタ、"
            "組み合わせ可能なディメンション）を返す。"
            "query_metrics を呼ぶ前に、どのディメンションが使えるか確認するのに使う。",
            _object({"metric": _name(f"指標名。利用可能: {metric_names}")}, required=["metric"]),
        ),
        "query_metrics": ToolSpec(
            "query_metrics",
            "【主経路】意味層経由で指標を集計する。SQLは決定論的に生成されるため、"
            "JOINミスや集計ミスが構造的に起こらない。"
            "定義済み指標に答えられる質問には必ずこれを使うこと。"
            "複数の指標を同時に取得できるが、異なるソースの指標は混在できない。"
            "ここで答えられない質問は「その指標は定義されていません」と回答すること"
            "（このツール面に生 SQL は無い）。",
            _object(
                {
                    "metrics": {
                        "type": "array", "minItems": 1, "maxItems": MAX_METRICS,
                        "items": _name("指標名"),
                        "description": f"取得する指標名の配列。利用可能: {metric_names}",
                    },
                    "dimensions": {
                        "type": "array", "maxItems": MAX_DIMENSIONS,
                        "items": _name("ディメンション名"),
                        "description": "集計軸。省略すると全期間の合計値になる。",
                    },
                    "start_date": {"type": "string", "pattern": _DATE, "maxLength": 10,
                                   "description": "開始日 YYYY-MM-DD（含む）"},
                    "end_date": {"type": "string", "pattern": _DATE, "maxLength": 10,
                                 "description": "終了日 YYYY-MM-DD（含む）"},
                    "order_by": _name("並べ替えるカラム（降順）。選んだ指標かディメンションの名前"),
                    "limit": {"type": "integer", "minimum": 1, "maximum": MAX_ROWS,
                              "description": f"最大行数（既定 100、1〜{MAX_ROWS}）"},
                },
                required=["metrics"],
            ),
        ),
        "search_tables": ToolSpec(
            "search_tables",
            "キーワードでテーブルを検索し、テーブル名と要約だけを返す（全列は返さない）。"
            "意味層でカバーされていない質問のときに、関連テーブルの存在と grain を確かめるのに使う。"
            "その後 get_table_schema で必要なテーブルの詳細を取得すること。",
            _object(
                {
                    "query": {"type": "string", "maxLength": MAX_SEARCH_CHARS,
                              "description": "検索キーワード（日本語可、スペース区切り）"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": MAX_SEARCH_RESULTS,
                              "description": f"返す件数（既定 5、1〜{MAX_SEARCH_RESULTS}）"},
                },
                required=["query"],
            ),
        ),
        "get_table_schema": ToolSpec(
            "get_table_schema",
            "指定した1テーブルの全列と、各列の説明・単位・外部キー情報を返す。"
            "grain（1行が何を表すか）と既知の落とし穴も含まれる。"
            "各列の queryable が false の列（個人情報など）は、存在と意味だけが分かり、"
            "このエージェントからは値を参照できない。その列の値を求められたら推測せず"
            "「参照できません」と回答すること。サンプル値・頻出値は返さない。",
            _object(
                {"table": {"type": "string", "minLength": 1, "maxLength": 2 * MAX_NAME_CHARS + 1,
                           "pattern": _QUALIFIED_NAME,
                           "description": f"テーブル名。利用可能: {table_names}"}},
                required=["table"],
            ),
        ),
        "find_context": ToolSpec(
            "find_context",
            "用語（日本語可。同義語でもよい）から、その用語の定義文脈・対応する指標・型付き関係・"
            "元の表/列のリネージを 1 回で返す。「売上」「純売上」「AOV」のような業務用語が"
            "どの指標を指すか分からないとき、query_metrics の前に使う。"
            "match=exact なら term.metrics の name を query_metrics に渡す。"
            "match=partial なら候補から選んで呼び直す。match=none や指標の無い用語は"
            "「その指標は定義されていません」と回答すること。",
            _object(
                {"term": {"type": "string", "minLength": 1, "maxLength": MAX_TERM_CHARS,
                          "description": "調べる用語（例: 売上、純売上、キャンセル率、revenue）"}},
                required=["term"],
            ),
        ),
        "execute_sql": ToolSpec(
            "execute_sql",
            "【分析者向け・逃げ道】生SQLを実行する。読み取り専用、agent_gold スキーマのみ、"
            "SELECT文のみ、複文禁止。"
            "意味層でカバーできない質問のときだけ使うこと。"
            "結果には『意味層を経由していない』という警告が自動で付く。"
            "実行前に必ず get_table_schema で grain と落とし穴を確認すること。",
            _object(
                {
                    "sql": {"type": "string", "minLength": 1, "maxLength": MAX_SQL_CHARS,
                            "description": "実行する SELECT 文"},
                },
                required=["sql"],
            ),
        ),
    }


DEFAULT_TOOL_NAMES = (
    "list_metrics",
    "get_metric_detail",
    "query_metrics",
    "search_tables",
    "get_table_schema",
    "find_context",
)
RAW_SQL_TOOL_NAMES = ("execute_sql",)
# どこかのツール面に存在するツール名の全体（監査の tool_used をそのまま書いてよい名前）
ALL_TOOL_NAMES = DEFAULT_TOOL_NAMES + RAW_SQL_TOOL_NAMES

def _is_strict_integer(_checker, instance: Any) -> bool:
    # JSON Schema の integer は「小数部が 0 の数値」（2.0 など）も整数とみなす。
    # 下流（fetchmany / スライス）は Python の int しか受け付けないので、bool でない int だけを通す。
    return isinstance(instance, int) and not isinstance(instance, bool)


# 標準の Draft 2020-12 と同じで、integer の判定だけを厳しくした検証器
_StrictValidator = validators.extend(
    Draft202012Validator,
    type_checker=Draft202012Validator.TYPE_CHECKER.redefine("integer", _is_strict_integer),
)

_SCHEMAS = {name: spec.input_schema for name, spec in _specs([], []).items()}
_VALIDATORS = {name: _StrictValidator(schema) for name, schema in _SCHEMAS.items()}
for _schema in _SCHEMAS.values():
    Draft202012Validator.check_schema(_schema)


def tool_names(surface: str) -> tuple[str, ...]:
    if surface == SURFACE_DEFAULT:
        return DEFAULT_TOOL_NAMES
    if surface == SURFACE_ANALYST:
        return DEFAULT_TOOL_NAMES + RAW_SQL_TOOL_NAMES
    raise ValueError(f"不明なツール面: {surface!r}（利用可能: {SURFACES}）")


def tool_specs(surface: str, *, metric_names: list[str], table_names: list[str]) -> list[ToolSpec]:
    """ツール面に載るツールの定義（MCP の list_tools 用）。"""
    specs = _specs(metric_names, table_names)
    return [specs[name] for name in tool_names(surface)]


# ---------------------------------------------------------------------------
# 引数の検証


class ArgumentError(Exception):
    """引数がスキーマに合わない。code は missing_argument / invalid_argument。

    メッセージはエージェントに返す。クライアントが送った値そのものは入れない
    （jsonschema の標準メッセージは値を含むので使わない）。
    """

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _short(key: Any) -> str:
    text = str(key)
    return text if len(text) <= MAX_NAME_CHARS else text[:MAX_NAME_CHARS] + "…"


def _reason(err) -> str:
    v, val = err.validator, err.validator_value
    if v == "type":
        names = {"string": "文字列", "integer": "整数", "array": "配列", "object": "オブジェクト"}
        want = val if isinstance(val, list) else [val]
        return "型は" + " / ".join(names.get(t, t) for t in want)
    if v == "maxLength":
        return f"{val} 文字以内"
    if v == "minLength":
        return "空にできない"
    if v == "maxItems":
        return f"要素は {val} 個まで"
    if v == "minItems":
        return f"要素は {val} 個以上"
    if v == "minimum":
        return f"{val} 以上"
    if v == "maximum":
        return f"{val} 以下"
    if v == "pattern":
        if val == _DATE:
            return "形式は YYYY-MM-DD"
        return "使える文字は英数字と _（先頭は英字か _）"
    return f"{v} 違反"


def validate_args(tool: str, args: Mapping[str, Any]) -> dict[str, Any]:
    """引数を検証し、null を除いた引数を返す。違反は ArgumentError。

    tool はツール面に載っている名前であること（呼び出し側で確かめる）。
    """
    schema = _SCHEMAS[tool]
    clean = {k: v for k, v in args.items() if v is not None}

    # 未知の引数・必須の欠落は、どのキーかを自前で組み立てて返す
    unknown = sorted(_short(k) for k in clean if k not in schema["properties"])
    if unknown:
        raise ArgumentError("invalid_argument", f"未知の引数: {unknown}。使える引数: {sorted(schema['properties'])}")
    missing = [k for k in schema.get("required", []) if k not in clean]
    if missing:
        raise ArgumentError("missing_argument", f"引数 '{missing[0]}' は必須です。")

    errors = sorted(_VALIDATORS[tool].iter_errors(clean), key=lambda e: [str(p) for p in e.absolute_path])
    if errors:
        err = errors[0]
        path = ".".join(str(p) for p in err.absolute_path) or "(引数全体)"
        raise ArgumentError("invalid_argument", f"引数 '{path}' が不正です（{_reason(err)}）。")
    return clean


# ---------------------------------------------------------------------------
# 生 SQL のエントリの起動条件


class RawSqlDisabled(Exception):
    pass


def require_raw_sql_enabled(env: Mapping[str, str] | None = None) -> None:
    """`agent.server_analyst` の起動条件。ENABLE_RAW_SQL=1 でなければ RawSqlDisabled。"""
    source: Mapping[str, str] = os.environ if env is None else env
    if (source.get(RAW_SQL_ENV) or "").strip() != "1":
        raise RawSqlDisabled(
            f"生 SQL のツール面（execute_sql）は {RAW_SQL_ENV}=1 のときだけ起動します。"
            " 既定のツール面は `python -m agent.server` を使ってください。"
        )
