"""
eval ランナー — CI で回せる回帰テスト

設計ドキュメント §9 に対応。
MCP サーバーのツール層を直接呼び出して検証する（stdio を挟まないので CI で速い）。

使い方:
    docker compose run --rm shell python -m evals.run
    docker compose run --rm shell python -m evals.run --tag guardrail
    docker compose run --rm shell python -m evals.run --json
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any

import yaml

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from agent.catalog import Catalog
from agent.guardrails import GuardrailViolation, enforce_limit, validate_sql
from agent.semantic import SemanticError, SemanticLayer
from agent.warehouse import MAX_ROWS, Warehouse

CASES_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cases.yml")

GREEN, RED, YELLOW, DIM, RESET = "\033[32m", "\033[31m", "\033[33m", "\033[2m", "\033[0m"


class Runner:
    def __init__(self):
        self.semantic = SemanticLayer()
        self.catalog = Catalog()
        self.warehouse = Warehouse()
        self.results: dict[str, Any] = {}

    # -- ツール呼び出し（server.py と同じ経路を通す） -----------------------

    def call(self, tool: str, args: dict) -> dict:
        try:
            if tool == "query_metrics":
                limit = min(int(args.get("limit", 100)), MAX_ROWS)
                sql, explain = self.semantic.build_query(
                    metrics=args["metrics"],
                    dimensions=args.get("dimensions"),
                    start_date=args.get("start_date"),
                    end_date=args.get("end_date"),
                    order_by=args.get("order_by"),
                    limit=limit,
                )
                r = self.warehouse.query(
                    sql, tool="query_metrics", semantic_explain=explain, max_rows=limit
                )
                r["generated_sql"] = sql
                return r

            if tool == "execute_sql":
                sql = args["sql"]
                check = validate_sql(sql)
                guarded = enforce_limit(sql, MAX_ROWS)
                r = self.warehouse.query(
                    guarded, tool="execute_sql", semantic_explain=None, max_rows=MAX_ROWS
                )
                r["guardrail"] = check
                return r

            if tool == "list_metrics":
                return {"ok": True, "metrics": self.semantic.list_metrics()}

            if tool == "get_metric_detail":
                return {"ok": True, **self.semantic.metric_detail(args["metric"])}

            if tool == "search_tables":
                return {
                    "ok": True,
                    "results": self.catalog.search_tables(
                        args.get("query", ""), limit=int(args.get("limit", 5))
                    ),
                }

            if tool == "get_table_schema":
                return {"ok": True, **self.catalog.get_table_schema(args["table"])}

            return {"ok": False, "error": f"unknown tool: {tool}"}

        except (SemanticError, GuardrailViolation) as e:
            return {"ok": False, "error": str(e), "refused": True}
        except KeyError as e:
            return {"ok": False, "error": str(e), "refused": True}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": f"{type(e).__name__}: {e}"}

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

    def run(self, tag_filter: str | None = None) -> dict:
        with open(CASES_PATH, encoding="utf-8") as f:
            spec = yaml.safe_load(f)

        cases = spec["cases"]
        if tag_filter:
            cases = [c for c in cases if tag_filter in (c.get("tags") or [])]

        passed, failed = 0, 0
        details = []

        for case in cases:
            result = self.call(case["call"]["tool"], case["call"].get("args", {}))
            self.results[case["id"]] = result
            ok, msg = self.check(case, result)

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
                "id": case["id"], "question": case["question"],
                "tags": case.get("tags"), "passed": ok, "message": msg,
            })

        total = passed + failed
        rate = (passed / total * 100) if total else 0.0
        print()
        color = GREEN if failed == 0 else RED
        print(f"  {color}{passed}/{total} passed ({rate:.1f}%){RESET}")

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
                "pass_rate": rate, "details": details, "by_tag": by_tag}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tag", help="指定タグのケースのみ実行")
    ap.add_argument("--json", action="store_true", help="JSON で出力")
    args = ap.parse_args()

    print("\n=== eval: ai-ready-lakehouse ===\n")
    summary = Runner().run(tag_filter=args.tag)

    if args.json:
        out = os.path.join(os.path.dirname(CASES_PATH), "last_run.json")
        with open(out, "w", encoding="utf-8") as f:
            json.dump(summary, f, ensure_ascii=False, indent=2)
        print(f"\n  saved: {out}")

    return 0 if summary["failed"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
