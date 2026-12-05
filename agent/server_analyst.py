"""
MCP サーバー（分析者向け）— 既定のツール面 + execute_sql（生 SQL）

v2 設計 §5.1 / §9 判断 3 に対応。生 SQL は既定のツール面（`agent.server`）から外し、
このエントリにだけ置く。起動には環境変数 ENABLE_RAW_SQL=1 が必要（無ければ起動しない）。

    ENABLE_RAW_SQL=1 AGENT_PRINCIPAL=alice python -m agent.server_analyst
    AGENT_PRINCIPAL=alice docker compose run --rm -T mcp-analyst

execute_sql の結果には「意味層を経由していない」警告が付く。ガードレール（AST）は多層防御で、
強制は L5（接続先が agent.duckdb の射影で、外部アクセス無効・設定ロック）が担う。
引数検証・戻り値のスクリーニング・監査は既定のサーバーと同じゲートウェイを通る。

起動条件の検査は `mcp` を import する前に行う（条件を満たさないときに依存の読み込みで
別の理由で落ちて、原因が分からなくならないように）。
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from agent.tools import SURFACE_ANALYST, RawSqlDisabled, require_raw_sql_enabled  # noqa: E402


def run() -> int:
    try:
        require_raw_sql_enabled()
    except RawSqlDisabled as e:
        print(f"[server_analyst] {e}", file=sys.stderr)
        return 2

    import asyncio

    from agent.server import main

    asyncio.run(main(surface=SURFACE_ANALYST))
    return 0


if __name__ == "__main__":
    sys.exit(run())
