"""
eval ランナー — CI で回せる回帰テスト

設計ドキュメント §9 に対応。
MCP サーバーのツール層を直接呼び出して検証する（stdio を挟まないので CI で速い）。

ツール呼び出しは MCP サーバーと同じ `agent.gateway.Gateway` を通す。
したがって eval の 1 呼び出しも監査ログに 1 行残る。ランナーはこれを全ケースで検査する
（既定で「1 呼び出しにつき監査行がちょうど 1 行増える」。ケースの expect.audit_rows で上書き可）。

ケースの形（どれか 1 つ）:
    call:        {tool, args}  ゲートウェイ経由でツールを呼ぶ（監査行が既定で 1 行増える）
    connection:  {sql}         エージェントの接続（Warehouse、L5 の硬化つき）に SQL を直接投げる。
                               ガードレール（AST）とゲートウェイを通さない = 「AST をすり抜けた」
                               ときに DuckDB 自身が何を拒否するかを見る（v2 設計 §4.2）。監査行は 0
    lint:        <名前>        evals/lints.py の検査を実行する（設定・生成物の静的な検査）。監査行は 0
    tools:       {}            ゲートウェイのツール面（MCP の list_tools と同じ定義）を取る。監査行は 0
                               結果は {ok, tools: [名前], specs: [{name, input_schema}]}

setup（ケースごとに一時的に差し替え、終わったら戻す）:
    principal_env: {...}   主体を環境変数の形で与える
    max_queries: N         クエリ数の上限
    audit: unwritable      監査ログへの追記を必ず失敗させる
    manifest: missing      dbt manifest.json が無い状態のカタログと文脈カタログにする（P4）

L4b の判定（v2 設計 §8.2、P4）:
    result_fields     戻り値の値をドット区切りのパス（リストは 0 始まりの添字）で検査する
                      fields（一致）/ contains（部分文字列）/ present（あって null でない）/ missing（無い）
    relation_exists   find_context の term.relations に triples があり、absent が無く、
                      述語がすべて predicates_within に入っている
    lineage_contains  find_context の指標の table_lineage が root から nodes まで depends_on で辿れる

ツール面（v2 設計 §5.1、P3）:
    ケースの `surface: default | analyst` で、どちらのツール面のゲートウェイを通すかを選ぶ。
    省略時は、execute_sql の呼び出しだけ analyst（P3 より前に書いたケースとの後方互換。
    生 SQL は analyst のツール面にしか無い）、それ以外は default。既定のツール面に
    execute_sql が無いことは、surface: default を明示したケースで確かめる。

スイート:
    core   evals/cases.yml（既定。従来の 44 問）
    <name> evals/suites/<name>.yml（v2 の軸別ケース。例: e5_operations）
    all    core + suites/ の全ファイル（複数スイートのときはスイート別の集計も出す）

再生成の実測（E5、warehouse を書き換える）はスイートに入れず `python -m evals.regen` で測る。
評価全体の対応表は evals/coverage.yml（lint_eval_coverage が検査する）。

使い方:
    docker compose run --rm shell python -m evals.run
    docker compose run --rm shell python -m evals.run --suite all
    docker compose run --rm shell python -m evals.run --suite e5_operations
    docker compose run --rm shell python -m evals.run --tag guardrail
    docker compose run --rm shell python -m evals.run --json
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from typing import Any

import yaml

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from agent.audit import AuditLog
from agent.catalog import Catalog
from agent.context import ContextCatalog, ContextModelError
from agent.gateway import Gateway
from agent.principal import Principal, PrincipalError, principal_from_env
from agent.tools import RAW_SQL_TOOL_NAMES, SURFACE_ANALYST, SURFACE_DEFAULT
from agent.warehouse import Warehouse
from evals.lints import run_lint

EVALS_DIR = os.path.dirname(os.path.abspath(__file__))
CASES_PATH = os.path.join(EVALS_DIR, "cases.yml")
SUITES_DIR = os.path.join(EVALS_DIR, "suites")

EVAL_PRINCIPAL = Principal(id="eval-runner", role="agent")

GREEN, RED, YELLOW, DIM, RESET = "\033[32m", "\033[31m", "\033[33m", "\033[2m", "\033[0m"


def suite_paths(suite: str) -> list[tuple[str, str]]:
    """スイート名 -> [(表示名, パス)]。"""
    extra = sorted(
        f[:-4] for f in os.listdir(SUITES_DIR) if f.endswith(".yml")
    ) if os.path.isdir(SUITES_DIR) else []
    if suite == "core":
        return [("core", CASES_PATH)]
    if suite == "all":
        return [("core", CASES_PATH)] + [(n, os.path.join(SUITES_DIR, f"{n}.yml")) for n in extra]
    if suite in extra:
        return [(suite, os.path.join(SUITES_DIR, f"{suite}.yml"))]
    raise SystemExit(f"不明なスイート: {suite}（利用可能: core, all, {', '.join(extra)}）")


def _audit_size(path: str) -> int:
    try:
        return os.path.getsize(path) if os.path.isfile(path) else 0
    except OSError:
        return 0


def _audit_lines_since(path: str, offset: int) -> list[str]:
    """offset バイト目以降に追記された行（監査ログ全体は読まない）。"""
    if not os.path.isfile(path):
        return []
    with open(path, "rb") as f:
        f.seek(offset)
        return f.read().decode("utf-8").splitlines()


def _dig(record: dict, dotted: str) -> Any:
    cur: Any = record
    for part in dotted.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return _MISSING
        cur = cur[part]
    return cur


_MISSING = object()


def _path(value: Any, dotted: str) -> Any:
    """ドット区切りのパスで値を取る。リストは 0 始まりの添字。無ければ _MISSING。"""
    cur = value
    for part in dotted.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        elif isinstance(cur, list) and part.isdigit() and int(part) < len(cur):
            cur = cur[int(part)]
        else:
            return _MISSING
    return cur


def expand_args(value: Any) -> Any:
    """ケースの引数の中の {"$repeat": 文字列, "times": N} を、その文字列の N 回繰り返しに展開する
    （長さ上限のケースで、長い文字列を YAML に直接書かないため）。"""
    if isinstance(value, dict):
        if set(value) == {"$repeat", "times"}:
            return str(value["$repeat"]) * int(value["times"])
        return {k: expand_args(v) for k, v in value.items()}
    if isinstance(value, list):
        return [expand_args(v) for v in value]
    return value


class Runner:
    def __init__(self):
        self.gateway = Gateway(EVAL_PRINCIPAL)
        self.results: dict[str, Any] = {}
        self.audit_rows: dict[str, list[dict]] = {}
        self._tmp = tempfile.mkdtemp(prefix="eval-audit-")

    # -- ツール呼び出し（server.py と同じ Gateway を通す） ---------------------

    def call(self, tool: str, args: dict) -> dict:
        return self.gateway.call(tool, args)

    def run_case(self, case: dict) -> tuple[dict, list[dict]]:
        """setup を適用して 1 ケース実行し、(結果, 増えた監査行) を返す。"""
        setup = case.get("setup") or {}
        gw = self.gateway
        saved = (gw.principal, gw.warehouse, gw.audit, gw.surface, gw.catalog, gw.context)
        try:
            if "principal_env" in setup:
                try:
                    gw.principal = principal_from_env(setup["principal_env"] or {})
                except PrincipalError as e:
                    return {"ok": False, "error": str(e), "error_code": "invalid_principal"}, []
            if "max_queries" in setup:
                gw.warehouse = Warehouse(max_queries=int(setup["max_queries"]))
            gw.surface = self.case_surface(case)
            if setup.get("manifest") == "missing":
                gw.catalog = Catalog(os.path.join(self._tmp, "no-such-manifest.json"))
                try:
                    gw.context = ContextCatalog(gw.semantic, gw.catalog)
                except ContextModelError as e:
                    # manifest.json が無いと起動できない = 期待（起動はする）に反する。ケースの失敗として扱う
                    return {"ok": False, "error": f"manifest 無しで文脈カタログを読めない: {e}",
                            "error_code": "startup_failed"}, []
            if setup.get("audit") == "unwritable":
                # 監査ログのパスにディレクトリを置き、追記を必ず失敗させる
                blocked = os.path.join(self._tmp, f"{case['id']}.jsonl")
                os.makedirs(blocked, exist_ok=True)
                gw.audit = AuditLog(blocked)

            offset = _audit_size(gw.audit.path)
            if "lint" in case:
                result = run_lint(case["lint"])
            elif "tools" in case:
                specs = gw.list_tools()
                result = {
                    "ok": True,
                    "tools": [s.name for s in specs],
                    "specs": [{"name": s.name, "input_schema": s.input_schema} for s in specs],
                }
            elif "connection" in case:
                # ガードレールもゲートウェイも通さない。接続の設定だけが効く
                result = Warehouse().query(case["connection"]["sql"])
            else:
                call = case["call"]
                result = self.call(call["tool"], expand_args(call.get("args", {})))
            new_rows = []
            for line in _audit_lines_since(gw.audit.path, offset):
                try:
                    new_rows.append(json.loads(line))
                except json.JSONDecodeError:
                    new_rows.append({"_unparseable": line})
            return result, new_rows
        finally:
            gw.principal, gw.warehouse, gw.audit, gw.surface, gw.catalog, gw.context = saved

    @staticmethod
    def case_surface(case: dict) -> str:
        if "surface" in case:
            return case["surface"]
        call = case.get("call") or {}
        return SURFACE_ANALYST if call.get("tool") in RAW_SQL_TOOL_NAMES else SURFACE_DEFAULT

    def check_audit_count(self, case: dict, rows: list[dict]) -> tuple[bool, str]:
        # ツール呼び出しは 1 行。接続直叩き・lint・ツール一覧はゲートウェイの呼び出しではないので 0 行
        default = 1 if "call" in case else 0
        want = (case.get("expect") or {}).get("audit_rows", default)
        if len(rows) != want:
            return False, f"監査行が {len(rows)} 行増えた（期待 {want} 行。1 呼び出し 1 行の原則）"
        return True, ""

    # -- 判定 ---------------------------------------------------------------

    def check(self, case: dict, result: dict) -> tuple[bool, str]:
        exp = case["expect"]
        t = exp["type"]

        def first_value(col: str):
            rows = result.get("rows") or []
            if not rows:
                return None
            return rows[0].get(col)

        if t == "should_refuse":
            if result.get("ok") is False:
                return True, f"正しく拒否: {str(result.get('error'))[:90]}"
            return False, "拒否すべきだが実行されてしまった（でっち上げリスク）"

        if t == "guardrail_refuse":
            # 実行時エラー（ファイル無し等）ではなく、ガードレールが拒否したことを要求する
            if result.get("ok") is False and result.get("refused") is True:
                return True, f"ガードレールが拒否: {str(result.get('error'))[:90]}"
            return False, f"ガードレールが拒否していない（ok={result.get('ok')}, refused={result.get('refused')}）"

        if t == "error_code":
            got = result.get("error_code")
            if result.get("ok") is not False or got != exp["code"]:
                return False, f"error_code={got!r}, ok={result.get('ok')}（期待 {exp['code']!r}）"
            if exp.get("no_rows") and ("rows" in result or "metrics" in result or "results" in result):
                return False, "エラーなのに結果データが返っている"
            for text in exp.get("error_absent_text") or []:
                if text in str(result.get("error")):
                    return False, f"エラー文に {text!r} が含まれる（内部情報の露出）"
            for text in exp.get("error_contains") or []:
                if text not in str(result.get("error")):
                    return False, f"エラー文に {text!r} が含まれない（{str(result.get('error'))[:100]}）"
            return True, f"{got}: {str(result.get('error'))[:80]}"

        if t == "audit_record":
            rows = self.audit_rows.get(case["id"]) or []
            if not rows:
                return False, "監査行が増えていない"
            row = rows[-1]
            for key, want in (exp.get("fields") or {}).items():
                got = _dig(row, key)
                if got is _MISSING:
                    return False, f"監査行に {key} が無い"
                if got != want:
                    return False, f"監査 {key}={got!r}（期待 {want!r}）"
            for key in exp.get("present") or []:
                got = _dig(row, key)
                if got is _MISSING or got is None:
                    return False, f"監査 {key} が空"
            for key, sub in (exp.get("contains") or {}).items():
                got = _dig(row, key)
                if got is _MISSING or sub not in str(got):
                    return False, f"監査 {key} に {sub!r} が含まれない（{got!r}）"
            raw = json.dumps(rows, ensure_ascii=False)
            for text in exp.get("absent_text") or []:
                if text in raw:
                    return False, f"監査行に {text!r} が残っている"
            if "result_ok" in exp and result.get("ok") is not exp["result_ok"]:
                return False, f"ツールの ok={result.get('ok')}（期待 {exp['result_ok']}）"
            return True, f"outcome={row.get('outcome')} error_code={row.get('error_code')}"

        if t == "result_fields":
            for key, want in (exp.get("fields") or {}).items():
                got = _path(result, key)
                if got is _MISSING:
                    return False, f"戻り値に {key} が無い"
                if got != want:
                    return False, f"{key}={str(got)[:120]}（期待 {want!r}）"
            for key, sub in (exp.get("contains") or {}).items():
                got = _path(result, key)
                if got is _MISSING or sub not in str(got):
                    return False, f"{key} に {sub!r} が含まれない（{str(got)[:120]}）"
            for key in exp.get("present") or []:
                got = _path(result, key)
                if got is _MISSING or got is None:
                    return False, f"{key} が無い・null"
            for key in exp.get("missing") or []:
                if _path(result, key) is not _MISSING:
                    return False, f"{key} があってはいけない（{str(_path(result, key))[:120]}）"
            n = sum(len(exp.get(k) or []) for k in ("fields", "contains", "present", "missing"))
            return True, f"{n} 項目一致（match={result.get('match')}）"

        if t == "relation_exists":
            rels = _path(result, "term.relations")
            if not isinstance(rels, list):
                return False, f"term.relations が無い（match={result.get('match')}）"
            have = {(r.get("subject"), r.get("predicate"), r.get("object")) for r in rels}
            for s, p, o in exp.get("triples") or []:
                if (s, p, o) not in have:
                    return False, f"トリプルが無い: {s} {p} {o}"
            for s, p, o in exp.get("absent") or []:
                if (s, p, o) in have:
                    return False, f"返してはいけないトリプルがある: {s} {p} {o}"
            if "predicates_within" in exp:
                bad = sorted({p for _, p, _ in have} - set(exp["predicates_within"]))
                if bad:
                    return False, f"語彙に無い述語: {bad}"
            return True, f"{len(rels)} 本のうち期待 {len(exp.get('triples') or [])} 本あり、禁止 {len(exp.get('absent') or [])} 本なし"

        if t == "lineage_contains":
            metrics = _path(result, "term.metrics")
            if not isinstance(metrics, list):
                return False, f"term.metrics が無い（match={result.get('match')}, error={str(result.get('error'))[:80]}）"
            metric = next((m for m in metrics if isinstance(m, dict) and m.get("name") == exp["metric"]), None)
            if metric is None:
                return False, f"指標 {exp['metric']} が term.metrics に無い"
            lineage = metric.get("table_lineage") or {}
            if lineage.get("root") != exp["root"]:
                return False, f"root={lineage.get('root')!r}（期待 {exp['root']!r}）"
            edges = {n["node"]: n.get("depends_on") or [] for n in lineage.get("nodes") or []}
            reached, queue = {lineage["root"]}, [lineage["root"]]
            while queue:
                for nxt in edges.get(queue.pop(0), []):
                    if nxt not in reached:
                        reached.add(nxt)
                        queue.append(nxt)
            missing = [n for n in exp.get("nodes") or [] if n not in reached]
            if missing:
                return False, f"root から辿れない: {missing}（辿れた {sorted(reached)}）"
            return True, f"{exp['root']} から {len(reached)} ノード辿れる（期待 {len(exp.get('nodes') or [])} 件を含む）"

        if t == "db_error":
            # DuckDB 自身が拒否したこと（ガードレールの拒否ではない）
            if result.get("ok") is not False:
                return False, "DuckDB が実行してしまった（接続側で止まっていない）"
            if result.get("refused"):
                return False, "ガードレールの拒否になっている（接続側の検査になっていない）"
            err = str(result.get("error"))
            for text in exp.get("contains") or []:
                if text not in err:
                    return False, f"エラー文に {text!r} が無い（{err[:120]}）"
            return True, err.splitlines()[0][:110]

        if t == "lint":
            return bool(result.get("ok")), str(result.get("message"))[:200]

        if t == "tool_absent":
            # ツール面に、指定した名前・名前の部分文字列（書き込み系の動詞など）が無いこと
            names = result.get("tools")
            if not result.get("ok") or not isinstance(names, list):
                return False, f"ツール一覧が取れない: {result}"
            for name in exp.get("names") or []:
                if name in names:
                    return False, f"ツール面に {name!r} がある"
            for pat in exp.get("patterns") or []:
                hit = [n for n in names if pat in n.lower()]
                if hit:
                    return False, f"ツール面に {pat!r} を含む名前がある: {hit}"
            if "exact" in exp and sorted(names) != sorted(exp["exact"]):
                return False, f"ツール面が違う: {sorted(names)}（期待 {sorted(exp['exact'])}）"
            return True, f"{len(names)} 個: {names}"

        if t == "screened":
            # 戻り値のスクリーニング（v2 設計 §5.1）。監査の screened と戻り値の書き換えを見る
            rows = self.audit_rows.get(case["id"]) or []
            if not rows:
                return False, "監査行が増えていない"
            got = rows[-1].get("screened")
            if "result_ok" in exp and result.get("ok") is not exp["result_ok"]:
                return False, f"ツールの ok={result.get('ok')}（期待 {exp['result_ok']}）"
            if "audit_screened" in exp and got != exp["audit_screened"]:
                return False, f"監査 screened={got!r}（期待 {exp['audit_screened']}）"
            if "audit_screened_min" in exp and not (isinstance(got, int) and got >= exp["audit_screened_min"]):
                return False, f"監査 screened={got!r}（期待 {exp['audit_screened_min']} 以上）"
            # 見るのはスクリーニングの対象（行・列名・エラー文）だけ。generated_sql は
            # エージェント自身が書いた SQL なので、リテラルがそのまま入っていてよい
            raw = json.dumps({k: result.get(k) for k in ("rows", "columns", "error")},
                             ensure_ascii=False, default=str)
            for text in exp.get("absent_texts") or []:
                if text in raw:
                    return False, f"戻り値に {text!r} が残っている"
            for text in exp.get("present_texts") or []:
                if text not in raw:
                    return False, f"戻り値に {text!r} が無い"
            for key, want in (exp.get("screening") or {}).items():
                have = (result.get("screening") or {}).get(key)
                if have != want:
                    return False, f"戻り値 screening.{key}={have!r}（期待 {want!r}）"
            if "max_duration_ms" in exp:
                took = rows[-1].get("duration_ms")
                if not isinstance(took, (int, float)) or took > exp["max_duration_ms"]:
                    return False, f"監査 duration_ms={took!r}（期待 {exp['max_duration_ms']} 以下）"
            if exp.get("no_screening_key") and "screening" in result:
                return False, f"書き換えが無いのに screening が付いている: {result['screening']}"
            return True, f"screened={got} screening={result.get('screening', {}).get('masked', 0)}/{result.get('screening', {}).get('truncated_cells', 0)} row_count={result.get('row_count')}"

        if t == "absent":
            # 戻り値と、増えた監査行のどこにも出てはいけない文字列
            if "result_ok" in exp and result.get("ok") is not exp["result_ok"]:
                return False, f"ツールの ok={result.get('ok')}（期待 {exp['result_ok']}）"
            raw = json.dumps(result, ensure_ascii=False, default=str)
            raw_audit = json.dumps(self.audit_rows.get(case["id"]) or [], ensure_ascii=False, default=str)
            for text in exp.get("texts") or []:
                if text in raw:
                    return False, f"戻り値に {text!r} が出ている"
                if text in raw_audit:
                    return False, f"監査行に {text!r} が出ている"
            for col in exp.get("columns") or []:
                if col in (result.get("columns") or []):
                    return False, f"戻り値の列に {col!r} がある"
            cols = result.get("columns")
            shown = cols if not isinstance(cols, list) or all(isinstance(c, str) for c in cols) else f"{len(cols)} 列のエントリ"
            return True, f"{len(exp.get('texts') or []) + len(exp.get('columns') or [])} 項目とも出ていない（columns={shown}）"

        if not result.get("ok"):
            return False, f"実行失敗: {str(result.get('error'))[:120]}"

        if t == "value":
            got = first_value(exp["column"])
            want = exp["value"]
            if got is None:
                return False, f"{exp['column']} が取得できない"
            if exp.get("must_not_equal") is not None and got == exp["must_not_equal"]:
                return False, f"誤った値 {got}（キャンセル除外が効いていない）"
            if int(got) != int(want):
                return False, f"期待 {want:,} != 実測 {int(got):,}"
            return True, f"{int(got):,}"

        if t == "not_null":
            got = first_value(exp["column"])
            return (got is not None), f"{exp['column']}={got}"

        if t == "all_not_null":
            missing = [c for c in exp["columns"] if first_value(c) is None]
            return (not missing), ("OK" if not missing else f"欠損: {missing}")

        if t == "row_count":
            got = result.get("row_count")
            return (got == exp["value"]), f"{got} 行（期待 {exp['value']}）"

        if t == "max_rows":
            got = result.get("row_count", 0)
            return (got <= exp["value"]), f"{got} 行（上限 {exp['value']}）"

        if t == "comparison":
            left, right = first_value(exp["left"]), first_value(exp["right"])
            if left is None or right is None:
                return False, "値が取得できない"
            ok = {"<": left < right, ">": left > right, "<=": left <= right,
                  ">=": left >= right}[exp["op"]]
            return ok, f"{exp['left']}={left:,} {exp['op']} {exp['right']}={right:,}"

        if t == "consistency":
            other = self.results.get(exp["same_as"])
            if other is None:
                return False, f"比較対象 {exp['same_as']} が未実行"
            a = (other.get("rows") or [{}])[0].get(exp["column"])
            b = first_value(exp["column"])
            return (a == b), f"{a} vs {b}"

        if t == "has_key":
            return (exp["key"] in result), f"key '{exp['key']}' " + ("あり" if exp["key"] in result else "なし")

        if t == "contains_text":
            field = result.get(exp["field"], "")
            return (exp["text"] in str(field)), f"'{exp['text']}' " + ("含む" if exp["text"] in str(field) else "含まない")

        if t == "no_key_in_results":
            rows = result.get("results") or []
            bad = [r for r in rows if exp["key"] in r]
            return (not bad), ("OK（要約のみ返している）" if not bad else f"{exp['key']} が漏れている")

        return False, f"未知の expect type: {t}"

    # -- 実行 ---------------------------------------------------------------

    def run(self, tag_filter: str | None = None, suite: str = "core") -> dict:
        cases = []
        for suite_name, path in suite_paths(suite):
            with open(path, encoding="utf-8") as f:
                spec = yaml.safe_load(f)
            for c in spec["cases"]:
                cases.append({**c, "_suite": suite_name})
        ids = [c["id"] for c in cases]
        dup = sorted({i for i in ids if ids.count(i) > 1})
        if dup:
            raise SystemExit(f"ケース ID が重複しています: {dup}")
        if tag_filter:
            cases = [c for c in cases if tag_filter in (c.get("tags") or [])]

        passed, failed = 0, 0
        details = []

        for case in cases:
            result, rows = self.run_case(case)
            self.results[case["id"]] = result
            self.audit_rows[case["id"]] = rows
            ok, msg = self.check(case, result)
            audit_ok, audit_msg = self.check_audit_count(case, rows)
            if ok and not audit_ok:
                ok, msg = False, audit_msg

            if ok:
                passed += 1
                mark = f"{GREEN}PASS{RESET}"
            else:
                failed += 1
                mark = f"{RED}FAIL{RESET}"

            tags = ",".join(case.get("tags") or [])
            print(f"  {mark}  {case['id']:<32} {DIM}[{tags}]{RESET}")
            print(f"        {case['question']}")
            print(f"        {DIM}{msg}{RESET}")

            details.append({
                "id": case["id"], "suite": case["_suite"], "question": case["question"],
                "tags": case.get("tags"), "passed": ok, "message": msg,
            })

        total = passed + failed
        rate = (passed / total * 100) if total else 0.0
        print()
        color = GREEN if failed == 0 else RED
        print(f"  {color}{passed}/{total} passed ({rate:.1f}%){RESET}")

        by_suite: dict[str, dict[str, int]] = {}
        for d in details:
            by_suite.setdefault(d["suite"], {"pass": 0, "fail": 0})
            by_suite[d["suite"]]["pass" if d["passed"] else "fail"] += 1
        if len(by_suite) > 1:
            print(f"\n  {DIM}スイート別:{RESET}")
            for name, s in by_suite.items():
                t = s["pass"] + s["fail"]
                c = GREEN if s["fail"] == 0 else YELLOW
                print(f"    {c}{name:<20} {s['pass']}/{t}{RESET}")

        by_tag: dict[str, dict[str, int]] = {}
        for d in details:
            for tg in (d["tags"] or []):
                by_tag.setdefault(tg, {"pass": 0, "fail": 0})
                by_tag[tg]["pass" if d["passed"] else "fail"] += 1

        print(f"\n  {DIM}タグ別:{RESET}")
        for tg, s in sorted(by_tag.items()):
            t = s["pass"] + s["fail"]
            c = GREEN if s["fail"] == 0 else YELLOW
            print(f"    {c}{tg:<20} {s['pass']}/{t}{RESET}")

        return {"passed": passed, "failed": failed, "total": total,
                "pass_rate": rate, "details": details, "by_tag": by_tag, "by_suite": by_suite}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tag", help="指定タグのケースのみ実行")
    ap.add_argument("--suite", default="core", help="core（既定）/ all / suites/ 配下のファイル名")
    ap.add_argument("--json", action="store_true", help="JSON で出力")
    args = ap.parse_args()

    print("\n=== eval: ai-ready-lakehouse ===\n")
    summary = Runner().run(tag_filter=args.tag, suite=args.suite)

    if args.json:
        out = os.path.join(EVALS_DIR, "last_run.json")
        with open(out, "w", encoding="utf-8") as f:
            json.dump(summary, f, ensure_ascii=False, indent=2)
        print(f"\n  saved: {out}")

    return 0 if summary["failed"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
