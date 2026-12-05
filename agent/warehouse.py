"""
ウェアハウス接続層 — L5 の接続（射影ファイル + 接続の硬化）と実行時制限

設計ドキュメント §7 層1・層2、v2 設計 §4.2 に対応。

エージェントの接続が開くのは `agent.duckdb`（agent_gold = sensitivity=public の列だけの
射影）だけ。bronze / silver / gold の全列を持つ `lake.duckdb` は開かない。
接続は次の設定で開く（v2 設計 §1 の実機結果。DuckDB 1.4.1 で確認）:

  read_only=True                  書き込み・CREATE を DuckDB が拒否
  enable_external_access=false    read_csv / 'x.csv' / read_text / glob / ATTACH / COPY TO /
                                  INSTALL / http(s) の読み取りを DuckDB が拒否
  autoload/autoinstall_known_extensions=false  拡張の自動導入をしない
  memory_limit / threads          資源の上限
  lock_configuration=true         上の設定を SQL（SET / RESET）で戻せない

これらは接続を開くときの config で一度に与える（SET を順に流すと、lock より前に
別のステートメントが入る余地が残るため）。AST 検査（guardrails.py）は多層防御で、
境界ではない。

監査ログはここでは書かない。v2 設計 §5.2 のとおり、ツール呼び出しの外側
（`agent.gateway.Gateway.call`）で 1 呼び出し 1 行書く。ここで書くと、
ガードレール違反・SemanticError・クォータ超過・検索系ツールが記録から漏れるため。
"""
from __future__ import annotations

import os
import time
from datetime import datetime, timezone
from typing import Any

import duckdb

from agent.projection import AGENT_SCHEMA

WAREHOUSE_PATH = os.environ.get("WAREHOUSE_PATH", "/workspace/warehouse/agent/agent.duckdb")
MEMORY_LIMIT = os.environ.get("AGENT_DUCKDB_MEMORY_LIMIT", "1GB")
THREADS = int(os.environ.get("AGENT_DUCKDB_THREADS", "2"))
MAX_ROWS = int(os.environ.get("MAX_ROWS", "1000"))
QUERY_TIMEOUT_SECONDS = int(os.environ.get("QUERY_TIMEOUT_SECONDS", "30"))
MAX_QUERIES_PER_SESSION = int(os.environ.get("MAX_QUERIES_PER_SESSION", "100"))


class QuotaExceeded(Exception):
    pass


class ProjectionError(Exception):
    """接続先が L5 の射影ファイルではない（lake.duckdb を指している等）。起動を止める。"""


def connection_config() -> dict[str, object]:
    """エージェントの接続に必ず掛ける設定（モジュール docstring）。"""
    return {
        "enable_external_access": False,
        "autoload_known_extensions": False,
        "autoinstall_known_extensions": False,
        "allow_community_extensions": False,
        "memory_limit": MEMORY_LIMIT,
        "threads": THREADS,
        # config は接続を開く時点でまとめて適用される。以後 SET / RESET では戻せない
        "lock_configuration": True,
    }


class Warehouse:
    """読み取り専用のウェアハウス接続。

    層1: read_only=True で接続（DuckDB レベルで書き込み不可）
    層2: 行数上限・タイムアウト・セッション内クエリ数上限
    """

    def __init__(self, path: str = WAREHOUSE_PATH, max_queries: int = MAX_QUERIES_PER_SESSION):
        self.path = path
        self.max_queries = max_queries
        self._query_count = 0
        self._total_cost_proxy_ms = 0.0

    def _connect(self) -> duckdb.DuckDBPyConnection:
        # 層1 / L5: 読み取り専用 + 外部アクセス無効 + 設定ロック（モジュール docstring）
        return duckdb.connect(self.path, read_only=True, config=connection_config())

    def verify_agent_projection(self) -> dict[str, Any]:
        """接続先が射影ファイルであることを確かめる。違えば ProjectionError。

        - ユーザーの表・ビューが agent_gold スキーマにしか無いこと（lake.duckdb なら
          main_gold / main_bronze などがあるので止まる）
        - agent_gold に表が 1 つ以上あること（未生成・空のファイルを起動時に検出する）
        - 外部アクセスが無効で、設定がロックされていること

        MCP サーバーは起動時にこれを呼び、失敗したら起動しない（fail closed）。
        """
        if not os.path.isfile(self.path):
            raise ProjectionError(
                "エージェント向けの射影ファイルがありません。先に `docker compose run --rm dbt` を実行してください。"
            )
        con = self._connect()
        try:
            schemas = sorted({
                r[0] for r in con.execute(
                    "SELECT schema_name FROM duckdb_tables() WHERE NOT internal "
                    "UNION SELECT schema_name FROM duckdb_views() WHERE NOT internal"
                ).fetchall()
            })
            tables = [r[0] for r in con.execute(
                "SELECT table_name FROM duckdb_tables() WHERE schema_name = ? ORDER BY 1",
                [AGENT_SCHEMA],
            ).fetchall()]
            external, locked = con.execute(
                "SELECT current_setting('enable_external_access'), current_setting('lock_configuration')"
            ).fetchone()
        finally:
            con.close()
        others = [s for s in schemas if s != AGENT_SCHEMA]
        if others:
            raise ProjectionError(
                f"接続先に {AGENT_SCHEMA} 以外のスキーマがあります（{others}）。"
                " WAREHOUSE_PATH が射影ファイル（agent.duckdb）を指しているか確認してください。"
            )
        if not tables:
            raise ProjectionError(f"接続先に {AGENT_SCHEMA} の表がありません。")
        if external or not locked:
            raise ProjectionError("接続の硬化（enable_external_access=false / lock_configuration）が効いていません。")
        return {"schema": AGENT_SCHEMA, "tables": tables}

    def query(
        self,
        sql: str,
        *,
        semantic_explain: dict | None = None,
        max_rows: int = MAX_ROWS,
    ) -> dict[str, Any]:
        """SQL を実行して結果を返す。監査は呼び出し側（ゲートウェイ）の責務。

        成功時も失敗時も `truncated` と `table_snapshot_time` を返す（監査用）。
        """
        # 層2: セッション内クエリ数上限
        if self._query_count >= self.max_queries:
            raise QuotaExceeded(
                f"このセッションのクエリ上限 ({self.max_queries}件) に達しました。"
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
                if rel is None:
                    # 結果を返さない文（CREATE TEMP TABLE など）。DuckDB は実行したうえで None を返す。
                    # read_only なので永続の変更はできず、接続はこの呼び出しで閉じる
                    raise ValueError("結果を返さない文は実行できません（SELECT のみ）。")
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

        snapshot = self.snapshot_time()

        if error:
            return {
                "ok": False,
                "error": error,
                "sql": sql,
                "truncated": False,
                "table_snapshot_time": snapshot,
            }

        result: dict[str, Any] = {
            "ok": True,
            "columns": columns,
            "rows": rows,
            "row_count": len(rows),
            "truncated": truncated,
            "duration_ms": round(duration_ms, 1),
            "table_snapshot_time": snapshot,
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

    def snapshot_time(self) -> str | None:
        try:
            mtime = os.path.getmtime(self.path)
            return datetime.fromtimestamp(mtime, timezone.utc).isoformat()
        except OSError:
            return None

    # -- メタデータ取得 -----------------------------------------------------

    def list_tables(self, schema: str = AGENT_SCHEMA) -> list[dict[str, str]]:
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
