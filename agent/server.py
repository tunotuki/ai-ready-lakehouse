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

ツールの実処理・拒否判定・監査ログは `agent.gateway.Gateway` に集約している
（v2 設計 §5.2: 1 呼び出し 1 行、拒否も記録、追記失敗時は fail closed）。
呼び出し主体は環境変数 AGENT_PRINCIPAL で与える。未設定なら起動しない。

接続先は L5 の射影ファイル（agent.duckdb、v2 設計 §4.2）。起動時に
`Warehouse.verify_agent_projection()` で確かめ、lake.duckdb を指している・未生成・
接続の硬化が効いていない場合は起動しない。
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

from agent.gateway import Gateway                      # noqa: E402
from agent.principal import principal_from_env        # noqa: E402
from agent.warehouse import MAX_ROWS                  # noqa: E402

server = Server("ai-ready-lakehouse")

_gateway: Gateway | None = None


def get_gateway() -> Gateway:
    """初回呼び出しで主体を解決してゲートウェイを作る。主体が無ければ PrincipalError。"""
    global _gateway
    if _gateway is None:
        _gateway = Gateway(principal_from_env())
    return _gateway


def _ok(payload) -> list[TextContent]:
    return [TextContent(type="text", text=json.dumps(payload, ensure_ascii=False, indent=2, default=str))]


@server.list_tools()
async def list_tools() -> list[Tool]:
    gw = get_gateway()
    metric_names = sorted(gw.semantic.metrics)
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
                    "question": {"type": "string", "description": "元のユーザー質問（監査ログ用。メール・電話番号はマスクして記録）"},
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
                        "description": f"テーブル名。利用可能: {gw.catalog.table_names}",
                    }
                },
                "required": ["table"],
            },
        ),
        Tool(
            name="execute_sql",
            description=(
                "【逃げ道・非推奨】生SQLを実行する。読み取り専用、agent_gold スキーマのみ、"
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
    return _ok(get_gateway().call(name, arguments))


async def main() -> None:
    gw = get_gateway()  # 主体が未設定・不正ならここで起動失敗させる
    gw.warehouse.verify_agent_projection()  # 射影ファイル以外を指していたら起動しない
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


if __name__ == "__main__":
    asyncio.run(main())
