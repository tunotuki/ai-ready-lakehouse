"""
ゲートウェイ — ツール呼び出しの唯一の入口（L3）

v2 設計 §5.1〜5.2 に対応。

MCP サーバー（`agent/server.py`）と eval ランナー（`evals/run.py`）は、どちらも
`Gateway.call()` を通す。ツールの実処理・拒否の判定・監査ログの書き込みはここに集約し、
経路ごとに実装がずれないようにする。

監査（audit.jsonl）:
  - 1 呼び出し 1 行。成功（ok）・拒否（denied）・失敗（error）すべて。検索系ツールも。
  - 追記に失敗したら、ツール呼び出しは失敗させる（fail closed）。結果は返さない。

outcome の分類:
  denied  呼び出し側の誤り・方針による拒否。ガードレール違反、SemanticError、
          クォータ超過、引数の欠落・型違い、存在しないテーブル、不明なツール
  error   システム側の失敗。SQL 実行エラー、カタログ未生成、想定外の例外
"""
from __future__ import annotations

import sys
import time
from datetime import datetime, timezone
from typing import Any

from agent.audit import AuditLog, AuditWriteError, args_hash, mask_text
from agent.catalog import Catalog
from agent.guardrails import GuardrailViolation, enforce_limit, validate_sql
from agent.principal import Principal
from agent.semantic import SemanticError, SemanticLayer
from agent.warehouse import MAX_ROWS, QuotaExceeded, Warehouse

# v2 P1 時点のツール面。execute_sql を既定から外すのは P3。
TOOL_NAMES = (
    "list_metrics",
    "get_metric_detail",
    "query_metrics",
    "search_tables",
    "get_table_schema",
    "execute_sql",
)

HINTS = {
    "semantic_error": "list_metrics で利用可能な指標を確認してください。",
    "guardrail_violation": "読み取り専用の SELECT 文のみ実行できます。",
    "quota_exceeded": "クエリ数の上限に達しました。",
    "catalog_unavailable": "先に `docker compose run --rm dbt` を実行してください。",
}


class ToolDenied(Exception):
    """引数の誤りなど、呼び出し側に原因がある拒否。"""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class _Trace:
    """1 回の呼び出しで監査に残す値を集める。"""

    def __init__(self) -> None:
        self.generated_sql: str | None = None
        self.semantic_explain: dict | None = None
        self.metric_names: list[str] | None = None
        self.dimensions: list[str] | None = None
        self.lookup: str | None = None
        self.row_count: int | None = None
        self.truncated: bool = False
        self.screened: int = 0
        self.table_snapshot_time: str | None = None


def _require(args: dict, key: str) -> Any:
    if key not in args or args[key] is None:
        raise ToolDenied("missing_argument", f"引数 '{key}' は必須です。")
    return args[key]


def _int_arg(args: dict, key: str, default: int) -> int:
    value = args.get(key, default)
    if isinstance(value, bool):
        raise ToolDenied("invalid_argument", f"引数 '{key}' は整数で指定してください。")
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ToolDenied("invalid_argument", f"引数 '{key}' は整数で指定してください。") from None


def _str_list(value: Any) -> list[str] | None:
    """監査用。文字列の配列だけを残す（それ以外は記録しない）。"""
    if isinstance(value, list) and all(isinstance(v, str) for v in value):
        return list(value)
    return None


class Gateway:
    def __init__(
        self,
        principal: Principal,
        *,
        semantic: SemanticLayer | None = None,
        catalog: Catalog | None = None,
        warehouse: Warehouse | None = None,
        audit: AuditLog | None = None,
    ):
        self.principal = principal
        self.semantic = semantic or SemanticLayer()
        self.catalog = catalog or Catalog()
        self.warehouse = warehouse or Warehouse()
        self.audit = audit or AuditLog()

    # -- 入口 ---------------------------------------------------------------

    def call(self, tool: str, args: dict | None) -> dict[str, Any]:
        started = time.time()
        trace = _Trace()
        raw_args = {} if args is None else args

        result: dict[str, Any] = {}
        error_code: str | None = None
        error: str | None = None
        try:
            if not isinstance(raw_args, dict):
                raise ToolDenied("invalid_argument", "引数はオブジェクトで指定してください。")
            result = self._dispatch(tool, raw_args, trace)
            if result.get("ok"):
                outcome = "ok"
            else:
                outcome = "error"
                error_code = result.get("error_code") or "query_failed"
                error = str(result.get("error"))
                result["error_code"] = error_code
        except ToolDenied as e:
            outcome, error_code, error = "denied", e.code, str(e)
        except SemanticError as e:
            outcome, error_code, error = "denied", "semantic_error", str(e)
        except GuardrailViolation as e:
            outcome, error_code, error = "denied", "guardrail_violation", f"ガードレール違反: {e}"
        except QuotaExceeded as e:
            outcome, error_code, error = "denied", "quota_exceeded", str(e)
        except Exception as e:  # noqa: BLE001
            outcome, error_code, error = "error", "internal_error", f"{type(e).__name__}: {e}"

        if outcome == "denied":
            result = {"ok": False, "error": error, "error_code": error_code, "refused": True}
            if error_code in HINTS:
                result["hint"] = HINTS[error_code]
        elif outcome == "error" and error_code == "internal_error":
            result = {"ok": False, "error": error, "error_code": error_code}

        record = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "principal": self.principal.to_dict(),
            # ツール名はクライアントが任意に送れるので、ツール面に無い名前はマスク + 上限をかける
            "tool_used": tool if tool in TOOL_NAMES else mask_text(str(tool)),
            "outcome": outcome,
            "error_code": error_code,
            "error": mask_text(error),
            "question": mask_text(raw_args.get("question")) if isinstance(raw_args, dict) else None,
            "lookup": mask_text(trace.lookup),
            "args_hash": args_hash(raw_args),
            "metric_names": trace.metric_names,
            "dimensions": trace.dimensions,
            "generated_sql": trace.generated_sql,
            "semantic_explain": trace.semantic_explain,
            "row_count": trace.row_count,
            "truncated": trace.truncated,
            "screened": trace.screened,
            "duration_ms": round((time.time() - started) * 1000, 2),
            "warehouse_path": self.warehouse.path,
            "table_snapshot_time": trace.table_snapshot_time,
        }
        try:
            self.audit.write(record)
        except AuditWriteError as e:
            # fail closed: 監査に残らない回答は出さない。
            # 原因（パス等）はエージェントに返さず、運用者向けに stderr へ出す
            # （stdio の MCP では stdout がプロトコル用なので stderr を使う）。
            print(f"[audit] write failed: {e}", file=sys.stderr)
            return {
                "ok": False,
                "error": "監査ログに記録できないため、結果を返しません。",
                "error_code": "audit_unavailable",
            }
        return result

    # -- ツール本体 -----------------------------------------------------------

    def _dispatch(self, tool: str, args: dict, trace: _Trace) -> dict[str, Any]:
        if tool == "list_metrics":
            metrics = self.semantic.list_metrics()
            trace.row_count = len(metrics)
            return {
                "ok": True,
                "metrics": metrics,
                "note": (
                    "ここに無い指標については、勝手に計算せず"
                    "「その指標は定義されていません」と回答してください。"
                    "どうしても必要なら search_tables から生SQLを検討しますが、"
                    "その場合は数値の信頼度が下がることを明示してください。"
                ),
            }

        if tool == "get_metric_detail":
            metric = _require(args, "metric")
            trace.lookup = str(metric)
            if isinstance(metric, str):
                trace.metric_names = [metric]
            return {"ok": True, **self.semantic.metric_detail(metric)}

        if tool == "query_metrics":
            metrics = _require(args, "metrics")
            trace.metric_names = _str_list(metrics)
            trace.dimensions = _str_list(args.get("dimensions"))
            limit = min(_int_arg(args, "limit", 100), MAX_ROWS)
            sql, explain = self.semantic.build_query(
                metrics=metrics,
                dimensions=args.get("dimensions"),
                start_date=args.get("start_date"),
                end_date=args.get("end_date"),
                order_by=args.get("order_by"),
                limit=limit,
            )
            trace.generated_sql = sql
            trace.semantic_explain = explain
            result = self.warehouse.query(sql, semantic_explain=explain, max_rows=limit)
            self._trace_query(trace, result)
            result["generated_sql"] = sql
            return result

        if tool == "search_tables":
            if not self.catalog.is_loaded:
                return {
                    "ok": False,
                    "error": "カタログが読み込まれていません（dbt manifest.json が未生成）。",
                    "error_code": "catalog_unavailable",
                    "hint": HINTS["catalog_unavailable"],
                }
            query = args.get("query", "")
            trace.lookup = str(query)
            results = self.catalog.search_tables(str(query), limit=_int_arg(args, "limit", 5))
            trace.row_count = len(results)
            return {
                "ok": True,
                "results": results,
                "note": "詳細が必要なテーブルについて get_table_schema を呼んでください。",
            }

        if tool == "get_table_schema":
            table = _require(args, "table")
            trace.lookup = str(table)
            try:
                schema = self.catalog.get_table_schema(table)
            except KeyError as e:
                # Catalog は存在しないテーブルで KeyError を投げる。それ以外の KeyError は
                # 内部エラーとして扱うため、ここだけで拒否に変換する。
                raise ToolDenied("invalid_argument", str(e).strip("'\"")) from None
            return {"ok": True, **schema}

        if tool == "execute_sql":
            sql = _require(args, "sql")
            if not isinstance(sql, str):
                raise ToolDenied("invalid_argument", "引数 'sql' は文字列で指定してください。")
            check = validate_sql(sql)              # 層3: AST 検査（多層防御）
            guarded = enforce_limit(sql, MAX_ROWS)  # 層2: 行数強制
            # 引数の全文は監査に載せない方針（§5.2）。ガードレールを通過して
            # 実際に実行した SQL だけを generated_sql として残す。
            trace.generated_sql = guarded
            result = self.warehouse.query(guarded, semantic_explain=None, max_rows=MAX_ROWS)
            self._trace_query(trace, result)
            result["guardrail"] = check
            result["generated_sql"] = guarded
            return result

        raise ToolDenied("unknown_tool", f"不明なツール: {tool}")

    @staticmethod
    def _trace_query(trace: _Trace, result: dict[str, Any]) -> None:
        trace.row_count = result.get("row_count", 0)
        trace.truncated = bool(result.get("truncated"))
        trace.table_snapshot_time = result.get("table_snapshot_time")
