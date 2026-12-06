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

ツール面（agent/tools.py）:
  default  既定。生 SQL（execute_sql）が無い。MCP サーバー `agent.server` が使う
  analyst  default + execute_sql。別エントリ `agent.server_analyst`（ENABLE_RAW_SQL=1）だけが使う
  ツール面に無いツールは unknown_tool で拒否する。execute_sql は既知の名前なので監査の
  tool_used にそのまま残る（既定のツール面での生 SQL の需要 = 意味層のカバレッジ不足の KPI）。

1 呼び出しの流れ:
  1. ツール面にあるか（無ければ denied / unknown_tool）
  2. 引数を JSON Schema で検証（agent/tools.py。違反は denied / invalid_argument か missing_argument）
  3. ツール本体
  4. 戻り値のスクリーニング（agent/screening.py。メール・電話のマスク、セル長・行数の上限）。
     書き換えた数を監査の screened に残す。多層防御であって強制ではない（強制は L5）
  5. 監査に 1 行

監査の error 欄:
  denied  error_code ごとの定型文だけ（ガードレール違反は種別つき）。エージェントへ返す
          エラー文はクライアントの入力（SQL の断片、未定義の指標名など）を含みうるので
          監査には書かない。何を指定したかは metric_names / dimensions / lookup に、
          マスクと上限をかけて残る。
  error   query_failed はマスク + 上限をかけた DB のエラー文（実行した SQL は
          generated_sql に残っているので、それ以上の情報は増えない）。
          internal_error は例外の型名だけ。詳細は stderr に出す。
"""
from __future__ import annotations

import sys
import time
from datetime import datetime, timezone
from typing import Any

from agent.audit import AuditLog, AuditWriteError, args_hash, audit_names, mask_text
from agent.catalog import Catalog
from agent.context import ContextCatalog
from agent.guardrails import GuardrailViolation, enforce_limit, validate_sql
from agent.principal import Principal
from agent.screening import mask_patterns, screen_result
from agent.semantic import SemanticError, SemanticLayer
from agent.tools import (
    ALL_TOOL_NAMES,
    SURFACE_DEFAULT,
    ArgumentError,
    ToolSpec,
    tool_names as surface_tool_names,
    tool_specs,
    validate_args,
)
from agent.warehouse import MAX_ROWS, QuotaExceeded, Warehouse

HINTS = {
    "semantic_error": "list_metrics で利用可能な指標を確認してください。",
    "guardrail_violation": "読み取り専用の SELECT 文のみ実行できます。",
    "quota_exceeded": "クエリ数の上限に達しました。",
    "catalog_unavailable": "先に `docker compose run --rm dbt` を実行してください。",
}

# 既定のツール面で execute_sql を呼ばれたときのヒント
RAW_SQL_HINT = (
    "このツール面に生 SQL はありません。list_metrics の指標で答えられない質問には"
    "「その指標は定義されていません」と回答してください。"
)


# 監査の error 欄に書く定型文（denied のとき）。クライアント由来の文字列を含めない。
AUDIT_DENIED_TEXT = {
    "semantic_error": "意味層の定義外の指定（指標・軸・組み合わせ・order_by）",
    "guardrail_violation": "ガードレール違反",  # 種別を後ろに付ける
    "quota_exceeded": "クエリ数の上限超過",
    "missing_argument": "必須引数の欠落",
    "invalid_argument": "引数の型・値が不正",
    "unknown_tool": "ツール面に無いツール名",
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


class Gateway:
    def __init__(
        self,
        principal: Principal,
        *,
        semantic: SemanticLayer | None = None,
        catalog: Catalog | None = None,
        warehouse: Warehouse | None = None,
        audit: AuditLog | None = None,
        context: ContextCatalog | None = None,
        surface: str = SURFACE_DEFAULT,
    ):
        surface_tool_names(surface)  # 不明なツール面ならここで ValueError
        self.surface = surface
        self.principal = principal
        self.semantic = semantic or SemanticLayer()
        self.catalog = catalog or Catalog()
        self.warehouse = warehouse or Warehouse()
        self.audit = audit or AuditLog()
        # L4b（用語集・関係・リネージ）。glossary / relations の参照先が無ければここで
        # ContextModelError になり、サーバーは起動しない（v2 設計 §3.1）
        self.context = context or ContextCatalog(self.semantic, self.catalog)

    # -- ツール面 -------------------------------------------------------------

    @property
    def tool_names(self) -> tuple[str, ...]:
        return surface_tool_names(self.surface)

    def list_tools(self) -> list[ToolSpec]:
        """このゲートウェイのツール面（MCP の list_tools はこれをそのまま返す）。"""
        return tool_specs(
            self.surface,
            metric_names=sorted(self.semantic.metrics),
            table_names=self.catalog.table_names if self.catalog.is_loaded else [],
        )

    # -- 入口 ---------------------------------------------------------------

    def call(self, tool: str, args: dict | None) -> dict[str, Any]:
        started = time.time()
        trace = _Trace()
        raw_args = {} if args is None else args

        result: dict[str, Any] = {}
        error_code: str | None = None
        error: str | None = None
        guardrail_kind: str | None = None
        internal_type: str | None = None
        try:
            if not isinstance(raw_args, dict):
                raise ToolDenied("invalid_argument", "引数はオブジェクトで指定してください。")
            result = self._dispatch(tool, raw_args, trace)
            trace.screened = screen_result(result, max_rows=MAX_ROWS).screened
            if "rows" in result:  # スクリーニングで行を落としたら、監査もそれに合わせる
                trace.row_count = result["row_count"]
                trace.truncated = bool(result.get("truncated"))
            if result.get("ok"):
                outcome = "ok"
            else:
                outcome = "error"
                error_code = result.get("error_code") or "query_failed"
                error = str(result.get("error"))
                result["error_code"] = error_code
        except ToolDenied as e:
            outcome, error_code, error = "denied", e.code, str(e)
        except ArgumentError as e:
            outcome, error_code, error = "denied", e.code, str(e)
        except SemanticError as e:
            outcome, error_code, error = "denied", "semantic_error", str(e)
        except GuardrailViolation as e:
            outcome, error_code, error = "denied", "guardrail_violation", f"ガードレール違反: {e}"
            guardrail_kind = e.kind
        except QuotaExceeded as e:
            outcome, error_code, error = "denied", "quota_exceeded", str(e)
        except Exception as e:  # noqa: BLE001
            outcome, error_code, error = "error", "internal_error", f"{type(e).__name__}: {e}"
            internal_type = type(e).__name__
            print(f"[gateway] internal_error in {tool!r}: {error}", file=sys.stderr)

        if outcome == "denied":
            result = {"ok": False, "error": error, "error_code": error_code, "refused": True}
            if error_code in HINTS:
                result["hint"] = HINTS[error_code]
            if error_code == "unknown_tool" and tool in ALL_TOOL_NAMES:
                result["hint"] = RAW_SQL_HINT
        elif outcome == "error" and error_code == "internal_error":
            result = {"ok": False, "error": error, "error_code": error_code}
        if outcome == "denied" or error_code == "internal_error":
            # 理由文にはクライアントの入力（SQL の断片など）や例外の文面が入りうる。返す前にマスクする
            trace.screened = screen_result(result, max_rows=MAX_ROWS).screened

        # 監査の error 欄（モジュール docstring「監査の error 欄」）
        if outcome == "denied":
            audit_error = AUDIT_DENIED_TEXT.get(error_code, "拒否")
            if guardrail_kind:
                audit_error += f": {guardrail_kind}"
        elif error_code == "internal_error":
            audit_error = internal_type
        else:
            audit_error = mask_text(error)

        record = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "principal": self.principal.to_dict(),
            # ツール名はクライアントが任意に送れるので、ツール面に無い名前はマスク + 上限をかける
            "tool_used": tool if tool in ALL_TOOL_NAMES else mask_text(str(tool)),
            "outcome": outcome,
            "error_code": error_code,
            "error": audit_error,
            "question": mask_text(raw_args.get("question")) if isinstance(raw_args, dict) else None,
            "lookup": mask_text(trace.lookup),
            "args_hash": args_hash(raw_args),
            "metric_names": trace.metric_names,
            "dimensions": trace.dimensions,
            # 実行した SQL は全文を残す（長さ上限なし）が、リテラルに入ったメール・電話番号はマスクする
            "generated_sql": mask_patterns(trace.generated_sql)[0] if trace.generated_sql else None,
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

    def _dispatch(self, tool: str, raw_args: dict, trace: _Trace) -> dict[str, Any]:
        if tool not in self.tool_names:
            raise ToolDenied("unknown_tool", f"不明なツール: {tool}")

        # 検証の前に、何を指定されたかを（マスク + 上限つきで）控えておく。
        # 型違い・過長で拒否された呼び出しでも、監査で何が試されたかが分かるようにする
        if tool == "get_metric_detail":
            metric = raw_args.get("metric")
            trace.lookup = metric if isinstance(metric, str) else None
            if "metric" in raw_args:
                trace.metric_names = audit_names([metric], self.semantic.metrics)
        elif tool == "query_metrics":
            trace.metric_names = audit_names(raw_args.get("metrics"), self.semantic.metrics)
            trace.dimensions = audit_names(raw_args.get("dimensions"), self.semantic.dimensions)
        elif tool in ("search_tables", "get_table_schema", "find_context"):
            key = {"search_tables": "query", "get_table_schema": "table", "find_context": "term"}[tool]
            value = raw_args.get(key)
            trace.lookup = value if isinstance(value, str) else None

        args = validate_args(tool, raw_args)

        if tool == "list_metrics":
            metrics = self.semantic.list_metrics()
            trace.row_count = len(metrics)
            note = (
                "ここに無い指標については、勝手に計算せず"
                "「その指標は定義されていません」と回答してください。"
            )
            if "execute_sql" in self.tool_names:
                note += (
                    "どうしても必要なら search_tables から生SQLを検討しますが、"
                    "その場合は数値の信頼度が下がることを明示してください。"
                )
            return {"ok": True, "metrics": metrics, "note": note}

        if tool == "get_metric_detail":
            return {"ok": True, **self.semantic.metric_detail(args["metric"])}

        if tool == "query_metrics":
            limit = args.get("limit", 100)
            sql, explain = self.semantic.build_query(
                metrics=args["metrics"],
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
            results = self.catalog.search_tables(args["query"], limit=args.get("limit", 5))
            trace.row_count = len(results)
            return {
                "ok": True,
                "results": results,
                "note": "詳細が必要なテーブルについて get_table_schema を呼んでください。",
            }

        if tool == "get_table_schema":
            try:
                schema = self.catalog.get_table_schema(args["table"])
            except KeyError as e:
                # Catalog は存在しないテーブルで KeyError を投げる。それ以外の KeyError は
                # 内部エラーとして扱うため、ここだけで拒否に変換する。
                raise ToolDenied("invalid_argument", str(e).strip("'\"")) from None
            return {"ok": True, **schema}

        if tool == "find_context":
            # manifest.json が無くても用語・指標・関係は返す（リネージだけ返せないと明示する）
            found = self.context.find(args["term"])
            trace.row_count = 1 if found["match"] == "exact" else len(found.get("candidates") or [])
            return found

        if tool == "execute_sql":
            sql = args["sql"]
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

        # tool_names() と上の分岐がずれたときだけ来る
        raise ToolDenied("unknown_tool", f"不明なツール: {tool}")

    @staticmethod
    def _trace_query(trace: _Trace, result: dict[str, Any]) -> None:
        trace.row_count = result.get("row_count", 0)
        trace.truncated = bool(result.get("truncated"))
        trace.table_snapshot_time = result.get("table_snapshot_time")
