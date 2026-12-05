"""
agent.duckdb（L5 の射影）の指紋を出す — 再生成の冪等性の確認用（v2 設計 §8 E5）

表ごとに 行数・列名・内容のハッシュ（全行を列順に並べて文字列化し、ソートしてから SHA-256）
を出す。`dbt build` を 2 回続けて実行し、前後で出力が同じなら射影の再生成は冪等。

接続はエージェントと同じ硬化済みの接続（agent.warehouse.Warehouse）を使う。

使い方:
    docker compose run --rm -T shell python scripts/projection_fingerprint.py
"""
from __future__ import annotations

import hashlib
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from agent.projection import AGENT_SCHEMA  # noqa: E402
from agent.warehouse import Warehouse  # noqa: E402


def fingerprint(warehouse: Warehouse) -> dict[str, dict]:
    con = warehouse._connect()
    try:
        tables = [r[0] for r in con.execute(
            "SELECT table_name FROM duckdb_tables() WHERE schema_name = ? ORDER BY 1", [AGENT_SCHEMA]
        ).fetchall()]
        out: dict[str, dict] = {}
        for table in tables:
            rel = con.sql(f'SELECT * FROM {AGENT_SCHEMA}."{table}"')
            rows = sorted(json.dumps(list(r), default=str, ensure_ascii=False) for r in rel.fetchall())
            digest = hashlib.sha256("\n".join(rows).encode("utf-8")).hexdigest()
            out[table] = {"rows": len(rows), "columns": list(rel.columns), "sha256": digest}
        return out
    finally:
        con.close()


if __name__ == "__main__":
    print(json.dumps(fingerprint(Warehouse()), ensure_ascii=False, indent=2))
