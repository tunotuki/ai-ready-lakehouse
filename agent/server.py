"""
MCP サーバー — 6ツール構成

設計ドキュメント §6 に対応。ツールは6個に絞る（40〜50個で品質劣化が始まるため）。

  list_metrics       意味層で定義された指標の一覧
  get_metric_detail  指標の定義・使えるディメンション
  query_metrics      ★主経路。決定論的にSQLを生成して実行
  search_tables      メタデータ検索（段階的開示の第1段）
  get_table_schema   1テーブルの詳細（段階的開示の第2段）
  execute_sql        逃げ道。三層ガードレール通過が必須、結果に信頼度警告を付与

呼び出しの原則（システムプロンプトで指示する）:
  1. まず list_metrics で該当メトリクスを探す
  2. あれば query_metrics（間違えようがない）
  3. なければ search_tables -> get_table_schema -> execute_sql
  4. execute_sql の結果には「意味層外」の警告が自動で付く
"""
from __future__ import annotations

import asyncio
import json
import os
import sys

from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import TextContent, Tool

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from agent.catalog import Catalog          # noqa: E402
from agent.guardrails import (              # noqa: E402
    GuardrailViolation,
    enforce_limit,
    validate_sql,
)
from agent.semantic import SemanticError, SemanticLayer  # noqa: E402
from agent.warehouse import MAX_ROWS, QuotaExceeded, Warehouse  # noqa: E402

server = Server("ai-ready-lakehouse")

_semantic = SemanticLayer()
_catalog = Catalog()
_warehouse = Warehouse()


def _ok(payload) -> list[TextContent]:
    return [TextContent(type="text", text=json.dumps(payload, ensure_ascii=False, indent=2, default=str))]


def _err(message: str, hint: str | None = None) -> list[TextContent]:
    payload = {"ok": False, "error": message}
    if hint:
        payload["hint"] = hint
    return _ok(payload)


@server.list_tools()
async def list_tools() -> list[Tool]:
    metric_names = sorted(_semantic.metrics)
    return [
        Tool(
            name="list_metrics",
            description=(
                "意味層で定義されている指標(メトリクス)の一覧を返す。"
                "データに関する質問を受けたら、まずこのツールを呼んで"
                "該当する指標が定義済みかを確認すること。"
                "定義済みの指標があれば query_metrics を使うこと（集計の正しさが保証される）。"
            ),
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="get_metric_detail",
            description=(
                "指定した指標の詳細（正確な定義、単位、内包されるフィルタ、"
                "組み合わせ可能なディメンション）を返す。"
                "query_metrics を呼ぶ前に、どのディメンションが使えるか確認するのに使う。"
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "metric": {
                        "type": "string",
                        "description": f"指標名。利用可能: {metric_names}",
                    }
                },
                "required": ["metric"],
            },
        ),
        Tool(
            name="query_metrics",
            description=(
                "【主経路】意味層経由で指標を集計する。SQLは決定論的に生成されるため、"
                "JOINミスや集計ミスが構造的に起こらない。"
                "定義済み指標に答えられる質問には必ずこれを使うこと。"
                "複数の指標を同時に取得できるが、異なるソースの指標は混在できない。"
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "metrics": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": f"取得する指標名の配列。利用可能: {metric_names}",
                    },
                    "dimensions": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "集計軸。省略すると全期間の合計値になる。",
                    },
                    "start_date": {"type": "string", "description": "開始日 YYYY-MM-DD（含む）"},
                    "end_date": {"type": "string", "description": "終了日 YYYY-MM-DD（含む）"},
                    "order_by": {"type": "string", "description": "並べ替えるカラム（降順）"},
                    "limit": {"type": "integer", "description": f"最大行数（既定 100、上限 {MAX_ROWS}）"},
                },
                "required": ["metrics"],
            },
        ),
        Tool(
            name="search_tables",
            description=(
                "キーワードでテーブルを検索し、テーブル名と要約だけを返す（全列は返さない）。"
                "意味層でカバーされていない質問のときに、まずこれで関連テーブルを絞り込む。"
                "その後 get_table_schema で必要なテーブルの詳細を取得すること。"
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "検索キーワード（日本語可、スペース区切り）"},
                    "limit": {"type": "integer", "description": "返す件数（既定 5）"},
                },
                "required": ["query"],
            },
        ),
        Tool(
            name="get_table_schema",
            description=(
                "指定した1テーブルの全列と、各列の説明・単位・外部キー情報を返す。"
                "grain（1行が何を表すか）と既知の落とし穴も含まれるので、"
                "SQLを書く前に必ず読むこと。"
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "table": {
                        "type": "string",
                        "description": f"テーブル名。利用可能: {_catalog.table_names}",
                    }
                },
                "required": ["table"],
            },
        ),
        Tool(
            name="execute_sql",
            description=(
                "【逃げ道・非推奨】生SQLを実行する。読み取り専用、gold スキーマのみ、"
                "SELECT文のみ、複文禁止。"
                "意味層でカバーできない質問のときだけ使うこと。"
                "結果には『意味層を経由していない』という警告が自動で付く。"
                "実行前に必ず get_table_schema で grain と落とし穴を確認すること。"
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "sql": {"type": "string", "description": "実行する SELECT 文"},
                    "question": {"type": "string", "description": "元のユーザー質問（監査ログ用）"},
                },
                "required": ["sql"],
            },
        ),
    ]


@server.call_tool()
async def call_tool(name: str, arguments: dict) -> list[TextContent]:
    try:
        # ---------------- list_metrics ----------------
        if name == "list_metrics":
            metrics = _semantic.list_metrics()
            return _ok({
                "ok": True,
                "metrics": metrics,
                "note": (
                    "ここに無い指標については、勝手に計算せず"
                    "「その指標は定義されていません」と回答してください。"
                    "どうしても必要なら search_tables から生SQLを検討しますが、"
                    "その場合は数値の信頼度が下がることを明示してください。"
                ),
            })

        # ---------------- get_metric_detail ----------------
        if name == "get_metric_detail":
            return _ok({"ok": True, **_semantic.metric_detail(arguments["metric"])})

        # ---------------- query_metrics ----------------
        if name == "query_metrics":
            limit = min(int(arguments.get("limit", 100)), MAX_ROWS)
            sql, explain = _semantic.build_query(
                metrics=arguments["metrics"],
                dimensions=arguments.get("dimensions"),
                start_date=arguments.get("start_date"),
                end_date=arguments.get("end_date"),
                order_by=arguments.get("order_by"),
                limit=limit,
            )
            result = _warehouse.query(
                sql,
                tool="query_metrics",
                question=arguments.get("question"),
                semantic_explain=explain,
                max_rows=limit,
            )
            result["generated_sql"] = sql
            return _ok(result)

        # ---------------- search_tables ----------------
        if name == "search_tables":
            if not _catalog.is_loaded:
                return _err(
                    "カタログが読み込まれていません（dbt manifest.json が未生成）。",
                    "先に `docker compose run --rm dbt` を実行してください。",
                )
            results = _catalog.search_tables(
                arguments.get("query", ""), limit=int(arguments.get("limit", 5))
            )
            return _ok({
                "ok": True,
                "results": results,
                "note": "詳細が必要なテーブルについて get_table_schema を呼んでください。",
            })

        # ---------------- get_table_schema ----------------
        if name == "get_table_schema":
            return _ok({"ok": True, **_catalog.get_table_schema(arguments["table"])})

        # ---------------- execute_sql ----------------
        if name == "execute_sql":
            sql = arguments["sql"]
            check = validate_sql(sql)              # 層3: AST 検査
            guarded = enforce_limit(sql, MAX_ROWS)  # 層2: 行数強制
            result = _warehouse.query(
                guarded,
                tool="execute_sql",
                question=arguments.get("question"),
                semantic_explain=None,   # -> trust_warning が自動で付く
                max_rows=MAX_ROWS,
            )
            result["guardrail"] = check
            result["generated_sql"] = guarded
            return _ok(result)

        return _err(f"不明なツール: {name}")

    except SemanticError as e:
        return _err(str(e), "list_metrics で利用可能な指標を確認してください。")
    except GuardrailViolation as e:
        return _err(f"ガードレール違反: {e}", "読み取り専用の SELECT 文のみ実行できます。")
    except QuotaExceeded as e:
        return _err(str(e), "クエリ数の上限に達しました。")
    except KeyError as e:
        return _err(str(e).strip("'"))
    except Exception as e:  # noqa: BLE001
        return _err(f"{type(e).__name__}: {e}")


async def main() -> None:
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


if __name__ == "__main__":
    asyncio.run(main())
