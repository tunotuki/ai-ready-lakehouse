"""
ウェアハウス接続層 — 実行時制限と監査ログ

設計ドキュメント §7 層1・層2、および §8 監査ログに対応。
"""
from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from typing import Any

import duckdb

WAREHOUSE_PATH = os.environ.get("WAREHOUSE_PATH", "/workspace/warehouse/dev.duckdb")
AUDIT_LOG_PATH = os.environ.get("AUDIT_LOG_PATH", "/workspace/warehouse/audit.jsonl")
MAX_ROWS = int(os.environ.get("MAX_ROWS", "1000"))
QUERY_TIMEOUT_SECONDS = int(os.environ.get("QUERY_TIMEOUT_SECONDS", "30"))
MAX_QUERIES_PER_SESSION = int(os.environ.get("MAX_QUERIES_PER_SESSION", "100"))


class QuotaExceeded(Exception):
    pass


class Warehouse:
    """読み取り専用のウェアハウス接続。

    層1: read_only=True で接続（DuckDB レベルで書き込み不可）
    層2: 行数上限・タイムアウト・セッション内クエリ数上限
    """

    def __init__(self, path: str = WAREHOUSE_PATH):
        self.path = path
        self._query_count = 0
        self._total_cost_proxy_ms = 0.0

    def _connect(self) -> duckdb.DuckDBPyConnection:
        # 層1: 読み取り専用接続。書き込みは DuckDB 側で拒否される。
        con = duckdb.connect(self.path, read_only=True)
        con.execute(f"SET threads TO 2")
        return con

    def query(
        self,
        sql: str,
        *,
        user_id: str = "agent",
        question: str | None = None,
        tool: str = "execute_sql",
        semantic_explain: dict | None = None,
        max_rows: int = MAX_ROWS,
    ) -> dict[str, Any]:
        # 層2: セッション内クエリ数上限
        if self._query_count >= MAX_QUERIES_PER_SESSION:
            raise QuotaExceeded(
                f"このセッションのクエリ上限 ({MAX_QUERIES_PER_SESSION}件) に達しました。"
            )
        self._query_count += 1

        started = time.time()
        error = None
        rows: list[dict[str, Any]] = []
        columns: list[str] = []
        truncated = False

        try:
            con = self._connect()
            try:
                # DuckDB はステートメント単位のタイムアウトを直接持たないため、
                # 実行後に閾値超過を検出して警告する（本番では別プロセス+kill が必要）。
                rel = con.sql(sql)
                columns = list(rel.columns)
                fetched = rel.fetchmany(max_rows + 1)
                if len(fetched) > max_rows:
                    truncated = True
                    fetched = fetched[:max_rows]
                rows = [dict(zip(columns, r)) for r in fetched]
            finally:
                con.close()
        except Exception as e:
            error = f"{type(e).__name__}: {e}"

        duration_ms = (time.time() - started) * 1000
        self._total_cost_proxy_ms += duration_ms

        record = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "user_id": user_id,
            "question": question,
            "tool_used": tool,
            "generated_sql": sql,
            "semantic_explain": semantic_explain,
            "row_count": len(rows),
            "truncated": truncated,
            "duration_ms": round(duration_ms, 2),
            "error": error,
            "warehouse_path": self.path,
            "table_snapshot_time": self._snapshot_time(),
        }
        self._audit(record)

        if error:
            return {"ok": False, "error": error, "sql": sql}

        result: dict[str, Any] = {
            "ok": True,
            "columns": columns,
            "rows": rows,
            "row_count": len(rows),
            "duration_ms": round(duration_ms, 1),
        }
        if truncated:
            result["warning"] = (
                f"結果が {max_rows} 行で打ち切られました。"
                f" 集計やフィルタで絞り込んでください。"
            )
        if duration_ms > QUERY_TIMEOUT_SECONDS * 1000:
            result["warning_slow"] = (
                f"クエリに {duration_ms/1000:.1f} 秒かかりました"
                f"（想定上限 {QUERY_TIMEOUT_SECONDS} 秒）。"
            )
        if semantic_explain:
            result["semantic_explain"] = semantic_explain
        else:
            result["trust_warning"] = (
                "⚠️ このクエリは意味層を経由していません（生SQL）。"
                "集計ロジックは保証されていないため、数値を外部に出す前に SQL を確認してください。"
            )
        return result

    def _snapshot_time(self) -> str | None:
        try:
            mtime = os.path.getmtime(self.path)
            return datetime.fromtimestamp(mtime, timezone.utc).isoformat()
        except OSError:
            return None

    def _audit(self, record: dict[str, Any]) -> None:
        os.makedirs(os.path.dirname(AUDIT_LOG_PATH), exist_ok=True)
        with open(AUDIT_LOG_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")

    # -- メタデータ取得 -----------------------------------------------------

    def list_tables(self, schema: str = "gold") -> list[dict[str, str]]:
        con = self._connect()
        try:
            rows = con.execute(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = ? ORDER BY table_name",
                [schema],
            ).fetchall()
            return [{"table": f"{schema}.{r[0]}"} for r in rows]
        finally:
            con.close()

    def table_columns(self, schema: str, table: str) -> list[dict[str, str]]:
        con = self._connect()
        try:
            rows = con.execute(
                "SELECT column_name, data_type FROM information_schema.columns "
                "WHERE table_schema = ? AND table_name = ? ORDER BY ordinal_position",
                [schema, table],
            ).fetchall()
            return [{"name": r[0], "type": r[1]} for r in rows]
        finally:
            con.close()
