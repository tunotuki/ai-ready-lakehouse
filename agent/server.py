"""
MCP サーバー — 既定のツール面（生 SQL なし）

設計ドキュメント §6、v2 設計 §5.1 に対応。ツールは少数に絞る（40〜50個で品質劣化が始まるため）。

  list_metrics       意味層で定義された指標の一覧
  get_metric_detail  指標の定義・使えるディメンション
  query_metrics      ★主経路。決定論的にSQLを生成して実行
  search_tables      メタデータ検索（段階的開示の第1段）
  get_table_schema   1テーブルの詳細（段階的開示の第2段）
  find_context       用語 → 定義文脈・指標・型付き関係・リネージ（L4b、v2 設計 §3.2）

生 SQL（execute_sql）はこのサーバーには無い（v2 設計 §9 判断 3）。分析者向けの別エントリ
`python -m agent.server_analyst`（ENABLE_RAW_SQL=1 が必須）にだけ置く。
既定のツール面で答えられない質問は「定義されていない」と答えるのが正しい振る舞いで、
その需要は監査ログ（unknown_tool / tool_used=execute_sql）から意味層のカバレッジ不足として数える。

ツールの定義（名前・説明・引数の JSON Schema）は `agent/tools.py`、実処理・引数検証・
戻り値のスクリーニング・監査ログは `agent.gateway.Gateway` に集約している
（v2 設計 §5.2: 1 呼び出し 1 行、拒否も記録、追記失敗時は fail closed）。
呼び出し主体は環境変数 AGENT_PRINCIPAL で与える。未設定なら起動しない。

接続先は L5 の射影ファイル（agent.duckdb、v2 設計 §4.2）。起動時に
`Warehouse.verify_agent_projection()` で確かめ、lake.duckdb を指している・未生成・
接続の硬化が効いていない場合は起動しない。

文脈カタログ（catalog/glossary.yml・relations.yml、v2 設計 §3.1）は起動時に読み込んで検査する。
存在しない指標・用語・列を指していたら、理由を stderr に出して終了コード 2 で起動しない。
dbt manifest.json が無いときは、manifest に依存する検査だけを飛ばして起動する
（search_tables は hint 付きで失敗し、find_context はリネージ以外を返す）。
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

from agent.context import ContextModelError           # noqa: E402
from agent.gateway import Gateway                      # noqa: E402
from agent.principal import principal_from_env        # noqa: E402
from agent.tools import SURFACE_DEFAULT               # noqa: E402

server = Server("ai-ready-lakehouse")

_gateway: Gateway | None = None
# ツール面。agent.server_analyst が run() に analyst を渡して差し替える
_surface: str = SURFACE_DEFAULT


def get_gateway() -> Gateway:
    """初回呼び出しで主体を解決してゲートウェイを作る。主体が無ければ PrincipalError。"""
    global _gateway
    if _gateway is None:
        _gateway = Gateway(principal_from_env(), surface=_surface)
    return _gateway


def _ok(payload) -> list[TextContent]:
    return [TextContent(type="text", text=json.dumps(payload, ensure_ascii=False, indent=2, default=str))]


@server.list_tools()
async def list_tools() -> list[Tool]:
    # ツールの名前・説明・引数スキーマは agent/tools.py が正本。ゲートウェイの検証も同じ定義を使う
    return [
        Tool(name=spec.name, description=spec.description, inputSchema=spec.input_schema)
        for spec in get_gateway().list_tools()
    ]


@server.call_tool(validate_input=False)
async def call_tool(name: str, arguments: dict) -> list[TextContent]:
    # mcp の Server は既定（validate_input=True）で inputSchema を自前で検証し、違反を
    # ハンドラに渡さずに返す。そうすると拒否が監査に残らず、jsonschema のエラー文
    # （クライアントが送った値を含む）がそのまま返る。検証はゲートウェイ 1 か所に寄せる。
    return _ok(get_gateway().call(name, arguments))


async def main(surface: str = SURFACE_DEFAULT) -> None:
    global _surface
    _surface = surface
    try:
        gw = get_gateway()  # 主体が未設定・不正、文脈カタログの参照切れならここで起動失敗させる
    except ContextModelError as e:
        print(f"[server] {e}", file=sys.stderr)
        raise SystemExit(2) from None
    gw.warehouse.verify_agent_projection()  # 射影ファイル以外を指していたら起動しない
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


if __name__ == "__main__":
    asyncio.run(main())
