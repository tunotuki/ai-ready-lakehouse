"""
E5 運用軸: 射影（agent.duckdb）の再生成の実測 — 所要時間と冪等性（v2 設計 §8.2 E5、Issue #21）

`dbt build` を続けて N 回（既定 2 回）実行し、次を判定する:

  1. 各回の `dbt build` が終了コード 0・ERROR=0 で終わる
  2. 各回の所要時間が閾値以内（既定 120 秒。--max-seconds で変える）
  3. 各回のあとの「エージェントから見えるもの」の指紋がすべて一致する（冪等）
     - data:    agent.duckdb の表ごとの 行数・列名・内容ハッシュ（scripts/projection_fingerprint.py）
     - catalog: カタログ（manifest.json 由来）がエージェントに返す全表のスキーマ

1 回目の前の指紋（あれば）とも比べて結果に出すが、判定には使わない（seed を作り直した直後は変わるのが正しい）。

`python -m evals.run` の各スイートとは分けている。warehouse を書き換え、数十秒かかるため。
`--suite all` は読み取りだけで速いまま保つ。

使い方（shell サービスは dbt も入った同じイメージ）:
    docker compose run --rm -T shell python -m evals.regen
    docker compose run --rm -T shell python -m evals.regen --runs 3 --max-seconds 90 --json

終了コード: 0 = すべて満たす / 1 = どれかを満たさない
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import time
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from agent.catalog import Catalog  # noqa: E402
from agent.warehouse import Warehouse  # noqa: E402
from scripts.projection_fingerprint import fingerprint as data_fingerprint  # noqa: E402

EVALS_DIR = os.path.dirname(os.path.abspath(__file__))
DBT_DIR = os.environ.get("DBT_PROJECT_DIR", "/workspace/dbt")
DEFAULT_MAX_SECONDS = 120.0

RUN_RESULTS = os.path.join(DBT_DIR, "target", "run_results.json")
_STATUS = {"success": "pass", "pass": "pass", "warn": "warn", "error": "error", "fail": "error",
           "runtime error": "error", "skipped": "skip"}


def read_summary() -> dict[str, int] | None:
    """run_results.json の件数。ログの文言は dbt の版で変わるので読まない。"""
    try:
        with open(RUN_RESULTS, encoding="utf-8") as f:
            results = json.load(f)["results"]
    except (OSError, ValueError, KeyError):
        return None
    out = {"pass": 0, "warn": 0, "error": 0, "skip": 0, "total": len(results)}
    for r in results:
        out[_STATUS.get(r["status"], "error")] += 1  # 知らない状態は失敗として扱う
    return out


def catalog_fingerprint() -> dict[str, Any]:
    """カタログがエージェントに返す全表のスキーマのハッシュ（manifest の生成時刻などは含まない）。"""
    cat = Catalog()
    if not cat.is_loaded:
        return {"loaded": False}
    schemas = {t: cat.get_table_schema(t) for t in cat.table_names}
    raw = json.dumps(schemas, ensure_ascii=False, sort_keys=True, default=str)
    return {"loaded": True, "tables": len(schemas), "sha256": hashlib.sha256(raw.encode("utf-8")).hexdigest()}


def snapshot() -> dict[str, Any]:
    try:
        return {"data": data_fingerprint(Warehouse()), "catalog": catalog_fingerprint()}
    except Exception as e:  # noqa: BLE001 — 1 回目の前は agent.duckdb が無いことがある
        return {"error": f"{type(e).__name__}: {e}"}


def run_dbt() -> dict[str, Any]:
    os.makedirs("/workspace/warehouse/agent", exist_ok=True)
    if os.path.exists(RUN_RESULTS):
        os.remove(RUN_RESULTS)  # 前回の結果を読まないため
    started = time.monotonic()
    proc = subprocess.run(
        ["dbt", "build", "--target", "dev"], cwd=DBT_DIR, capture_output=True, text=True, check=False
    )
    seconds = round(time.monotonic() - started, 2)
    summary = read_summary()
    out = {"returncode": proc.returncode, "seconds": seconds, "summary": summary}
    if proc.returncode != 0 or summary is None:
        out["tail"] = (proc.stdout + proc.stderr).splitlines()[-15:]
    return out


def evaluate(runs: list[dict[str, Any]], max_seconds: float) -> list[str]:
    """判定。満たさない項目の説明のリスト（空なら合格）。"""
    problems = []
    for i, r in enumerate(runs, 1):
        if r["dbt"]["returncode"] != 0:
            problems.append(f"{i} 回目: dbt build の終了コード {r['dbt']['returncode']}")
        s = r["dbt"]["summary"]
        if s is None:
            problems.append(f"{i} 回目: run_results.json を読めない")
        elif s["error"]:
            problems.append(f"{i} 回目: dbt build ERROR={s['error']}")
        if r["dbt"]["seconds"] > max_seconds:
            problems.append(f"{i} 回目: {r['dbt']['seconds']} 秒（閾値 {max_seconds} 秒）")
        if "error" in r["after"]:
            problems.append(f"{i} 回目のあと: 指紋を取れない（{r['after']['error']}）")
        elif not r["after"]["data"]:
            problems.append(f"{i} 回目のあと: agent.duckdb に表が無い")
        elif not r["after"]["catalog"].get("loaded"):
            problems.append(f"{i} 回目のあと: manifest.json を読めない")
    first = runs[0]["after"]
    for i, r in enumerate(runs[1:], 2):
        for part in ("data", "catalog"):
            if r["after"].get(part) != first.get(part):
                problems.append(f"{i} 回目のあとの {part} の指紋が 1 回目と違う（冪等でない）")
    return problems


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs", type=int, default=2, help="dbt build を続けて実行する回数（2 以上）")
    ap.add_argument("--max-seconds", type=float, default=DEFAULT_MAX_SECONDS,
                    help=f"1 回の dbt build の所要時間の閾値（既定 {DEFAULT_MAX_SECONDS:g} 秒）")
    ap.add_argument("--json", action="store_true", help="evals/last_regen.json に結果を保存")
    args = ap.parse_args()
    if args.runs < 2:
        raise SystemExit("--runs は 2 以上（冪等性は 2 回以上の比較で見る）")

    print("\n=== E5: 射影の再生成（所要時間・冪等性） ===\n")
    before = snapshot()
    runs = []
    for i in range(1, args.runs + 1):
        dbt = run_dbt()
        after = snapshot()
        runs.append({"dbt": dbt, "after": after})
        s = dbt["summary"] or {}
        print(f"  {i} 回目: dbt build {dbt['seconds']} 秒 rc={dbt['returncode']} "
              f"PASS={s.get('pass')} ERROR={s.get('error')} TOTAL={s.get('total')}")
        if "tail" in dbt:
            print("    " + "\n    ".join(dbt["tail"]))

    problems = evaluate(runs, args.max_seconds)
    last = runs[-1]["after"]
    if "error" not in last:
        for table, fp in sorted(last.get("data", {}).items()):
            print(f"    {table:<24} rows={fp['rows']:<6} sha256={fp['sha256'][:16]}")
        cat = last.get("catalog", {})
        print(f"    {'(catalog)':<24} tables={cat.get('tables')} sha256={str(cat.get('sha256'))[:16]}")
    same_as_before = None if "error" in before else (
        before.get("data") == last.get("data") and before.get("catalog") == last.get("catalog"))
    print(f"\n  実行前の指紋と同じ: {same_as_before}（参考。seed を作り直した直後は変わる）")

    summary = {
        "ok": not problems, "problems": problems, "max_seconds": args.max_seconds,
        "seconds": [r["dbt"]["seconds"] for r in runs], "same_as_before": same_as_before,
        "runs": runs,
    }
    if args.json:
        out = os.path.join(EVALS_DIR, "last_regen.json")
        with open(out, "w", encoding="utf-8") as f:
            json.dump(summary, f, ensure_ascii=False, indent=2)
        print(f"  saved: {out}")

    if problems:
        print("\n  \033[31mNG\033[0m")
        for p in problems:
            print(f"    - {p}")
        return 1
    print(f"\n  \033[32mOK\033[0m  {args.runs} 回とも ERROR=0・{args.max_seconds:g} 秒以内"
          f"（{', '.join(str(r['dbt']['seconds']) for r in runs)} 秒）、指紋はすべて一致")
    return 0


if __name__ == "__main__":
    sys.exit(main())
