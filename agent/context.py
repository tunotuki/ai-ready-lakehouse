"""
文脈カタログ（L4b）— 用語集・型付き関係・リネージの読み取り専用ローダー

v2 設計 §3 に対応。

  semantic/metrics.yml   L4a 正本。数字を出す。catalog を参照しない
  catalog/glossary.yml   用語のノード（ラベル・同義語・文脈の文章・指す指標 defines）
  catalog/relations.yml  型付き関係のトリプル（is_a / part_of / derived_from）
  dbt manifest.json      表レベルのリネージ（agent/catalog.py が読む）

依存の向きは catalog → metrics の一方向。このモジュールは SemanticLayer を読むが、
agent/semantic.py はこのモジュールを import しない（eval の lint で固定）。
書き込み API は持たない。

読み込み時の検査（失敗したら ContextModelError。サーバーは起動しない）:
  manifest に依存しない検査（常に実行）
    - スキーマ（未知のキーは拒否）、ID の書式、ID の一意性
    - defines / related / トリプルの参照先が glossary・metrics.yml に実在する
    - 述語は固定の語彙だけ。主語・目的語の種類（term / metric / column）が述語に合う
    - measures は手書き禁止（glossary の defines から生成する）
    - is_a / part_of に循環が無い
    - 正規化した検索キー（label / synonyms / id / 指す指標名）が 2 つの用語にまたがらない
    - definition に計算式を書かない（sum( / count( / select などを拒否）
    - metric を主語にした derived_from は、その指標の expr が参照する列と完全一致
  manifest に依存する検査（manifest.json があるときだけ。無ければ飛ばして起動はする）
    - column: の参照先が、エージェントに公開している表（射影がある gold の表）の列に実在する
      （機微列も含む。列が選べるかは find_context の戻り値の queryable で返す）
    - 指標の source の表が manifest にあり、リネージを辿れる

find_context の戻り値（v2 設計 §3.2。PR #17 の本文に決定事項として記録）:
  match=exact    正規化した完全一致。用語の文脈・指標・関係・リネージを 1 回で返す
  match=partial  完全一致が無く、部分一致がある。候補（id / label / 指す指標）だけ返す
  match=none     どちらも無い。推測で指標を当てはめないよう note を付ける
  リネージは 2 つのキーに分ける:
    table_lineage   manifest の depends_on から自動で出す表レベル（網羅的）
    column_lineage  relations.yml の derived_from（手書き。宣言した指標だけ。declared で区別）
  列は名前・sensitivity・queryable だけを返す（値・サンプル・値の列挙は返さない。P5 の許可リスト
  COLUMN_LINEAGE_KEYS で固定）。queryable=false の列は、由来として存在は示すが
  このエージェントからは参照できない（v2 設計 §6.2 の 3）。

CI 用の lint として単体でも実行できる（MCP サーバーを起動せずに同じ検査をする）:
    docker compose run --rm shell python -m agent.context    # 0 = OK / 2 = 検査失敗
"""
from __future__ import annotations

import os
import re
import sys
import unicodedata
from typing import Any

import sqlglot
import yaml
from sqlglot import exp

from agent.catalog import Catalog
from agent.semantic import SemanticLayer, SemanticModelError

GLOSSARY_PATH = os.environ.get("GLOSSARY_PATH", "/workspace/catalog/glossary.yml")
RELATIONS_PATH = os.environ.get("RELATIONS_PATH", "/workspace/catalog/relations.yml")

# 述語 -> (主語の種類, 目的語の種類)
PREDICATES: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "is_a": (("term",), ("term",)),
    "part_of": (("term",), ("term",)),
    "derived_from": (("metric", "column"), ("column",)),
    "measures": (("term",), ("metric",)),
}
# relations.yml に手書きしてはいけない述語（glossary から生成する）
GENERATED_PREDICATES = {"measures": "glossary.yml の defines"}

TERM_KEYS = {"id", "label", "synonyms", "definition", "defines", "related"}
TRIPLE_KEYS = {"subject", "predicate", "object"}

_IDENT = r"[A-Za-z_][A-Za-z0-9_]*"
ID_PATTERNS = {
    "term": re.compile(r"term:[a-z][a-z0-9_]*"),
    "metric": re.compile(rf"metric:{_IDENT}"),
    "column": re.compile(rf"column:{_IDENT}\.{_IDENT}"),
    "table": re.compile(rf"table:{_IDENT}"),
}
# definition に書いてはいけない計算式の印（計算は metrics.yml だけが持つ）
_FORMULA_RE = re.compile(r"\b(sum|count|avg|min|max|nullif|case)\s*\(|\bselect\b|\bfrom\b\s+\w+\.", re.IGNORECASE)

MAX_CANDIDATES = 5
MAX_RELATIONS = 50
MAX_LINEAGE_NODES = 50

# find_context の column_lineage.columns の 1 件が持ってよいキー（P5 の許可リスト）
COLUMN_LINEAGE_KEYS = frozenset({"id", "table", "column", "sensitivity", "queryable"})

TABLE_LINEAGE_SOURCE = "dbt manifest.json の depends_on（自動・表レベル。上流を網羅）"
COLUMN_LINEAGE_SOURCE = "catalog/relations.yml の derived_from（手書き。宣言した指標だけ）"


class ContextModelError(Exception):
    """glossary.yml / relations.yml の誤り（lint 違反）。読み込み時に失敗させる（起動しない）。"""


def normalize(text: str) -> str:
    """検索キーの正規化: NFKC（全角英数→半角）+ 小文字化 + 空白の除去。"""
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text).casefold())


def id_kind(value: Any) -> str | None:
    """ID の種類（term / metric / column / table）。書式に合わなければ None。"""
    if not isinstance(value, str) or ":" not in value:
        return None
    kind = value.split(":", 1)[0]
    pattern = ID_PATTERNS.get(kind)
    return kind if pattern and pattern.fullmatch(value) else None


def _local(value: str) -> str:
    return value.split(":", 1)[1]


def expr_columns(semantic: SemanticLayer, metric_name: str) -> set[str]:
    """指標の expr が参照する列（column:<表>.<列>）。修飾子は source 名か join 名であること。"""
    metric = semantic.metrics[metric_name]
    source = semantic.sources[metric.source]
    alias_table = {source.name: source.table}
    alias_table.update({j: cfg["table"] for j, cfg in source.joins.items()})
    try:
        tree = sqlglot.parse_one(metric.expr, read="duckdb")
    except sqlglot.errors.ParseError as e:
        raise ContextModelError(f"metric:{metric_name} の expr を解析できない: {e}") from None
    out: set[str] = set()
    for col in tree.find_all(exp.Column):
        if not col.table:
            raise ContextModelError(f"metric:{metric_name} の expr に表の修飾が無い列がある: {col.name}")
        if col.table not in alias_table:
            raise ContextModelError(f"metric:{metric_name} の expr の修飾子 {col.table!r} が source / joins に無い")
        out.add(f"column:{alias_table[col.table].split('.')[-1]}.{col.name}")
    return out


def _load_yaml(path: str, label: str) -> dict[str, Any]:
    try:
        with open(path, encoding="utf-8") as f:
            raw = yaml.safe_load(f)
    except FileNotFoundError:
        raise ContextModelError(f"{label} が無い: {path}") from None
    except yaml.YAMLError as e:
        raise ContextModelError(f"{label} を YAML として読めない: {e}") from None
    if not isinstance(raw, dict) or raw.get("version") != 1:
        raise ContextModelError(f"{label}: 最上位はマッピングで version: 1 が必要")
    return raw


class ContextCatalog:
    def __init__(
        self,
        semantic: SemanticLayer,
        catalog: Catalog,
        glossary_path: str = GLOSSARY_PATH,
        relations_path: str = RELATIONS_PATH,
    ):
        self.semantic = semantic
        self.catalog = catalog
        self.glossary_path = glossary_path
        self.relations_path = relations_path
        self.terms: dict[str, dict[str, Any]] = {}
        self.triples: list[dict[str, str]] = []
        self._keys: dict[str, str] = {}  # 正規化した検索キー -> term id
        self.manifest_checked = False
        self._load()

    # -- 読み込みと検査 ---------------------------------------------------------

    def _load(self) -> None:
        problems: list[str] = []
        glossary = _load_yaml(self.glossary_path, "glossary.yml")
        relations = _load_yaml(self.relations_path, "relations.yml")
        self._load_terms(glossary, problems)
        self._load_triples(relations, problems)
        if not problems:
            self._check_derived_from(problems)
            self._check_cycles(problems)
        if not problems and self.catalog.is_loaded:
            self._check_manifest(problems)
            self.manifest_checked = True
        if problems:
            raise ContextModelError("文脈カタログの検査に失敗: " + " / ".join(problems))

    def _load_terms(self, raw: dict[str, Any], problems: list[str]) -> None:
        unknown_top = set(raw) - {"version", "terms"}
        if unknown_top:
            problems.append(f"glossary.yml: 未知のキー {sorted(unknown_top)}")
        entries = raw.get("terms")
        if not isinstance(entries, list) or not entries:
            problems.append("glossary.yml: terms は 1 件以上のリスト")
            return
        for i, t in enumerate(entries):
            where = f"glossary.yml terms[{i}]"
            if not isinstance(t, dict):
                problems.append(f"{where}: マッピングでない")
                continue
            tid = t.get("id")
            where = f"glossary.yml {tid!r}"
            if id_kind(tid) != "term":
                problems.append(f"{where}: id は term:<英小文字・数字・_>")
                continue
            if tid in self.terms:
                problems.append(f"{where}: id が重複")
                continue
            extra = set(t) - TERM_KEYS
            if extra:
                problems.append(f"{where}: 未知のキー {sorted(extra)}")
            label, definition = t.get("label"), t.get("definition")
            if not isinstance(label, str) or not label.strip():
                problems.append(f"{where}: label が無い")
                label = ""
            if not isinstance(definition, str) or not definition.strip():
                problems.append(f"{where}: definition が無い")
                definition = ""
            elif _FORMULA_RE.search(definition):
                problems.append(f"{where}: definition に計算式を書かない（計算は metrics.yml の expr / filters）")
            lists: dict[str, list[str]] = {}
            for key in ("synonyms", "defines", "related"):
                value = t.get(key, [])
                if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
                    problems.append(f"{where}: {key} は空でない文字列のリスト")
                    value = []
                lists[key] = value
            for m in lists["defines"]:
                if id_kind(m) != "metric":
                    problems.append(f"{where}: defines の {m!r} は metric:<name> でない")
                elif _local(m) not in self.semantic.metrics:
                    problems.append(f"{where}: defines の {m} が metrics.yml に無い")
            self.terms[tid] = {
                "id": tid,
                "label": label.strip(),
                "synonyms": lists["synonyms"],
                "definition": " ".join(definition.split()),
                "defines": [_local(m) for m in lists["defines"] if id_kind(m) == "metric"],
                "related": lists["related"],
            }

        # related の実在と、検索キーの一意性（全用語を読んでから）
        for tid, t in self.terms.items():
            for r in t["related"]:
                if r == tid:
                    problems.append(f"glossary.yml {tid!r}: related に自分自身")
                elif r not in self.terms:
                    problems.append(f"glossary.yml {tid!r}: related の {r!r} が glossary に無い")
            for key in self._search_keys(t):
                owner = self._keys.setdefault(key, tid)
                if owner != tid:
                    problems.append(f"glossary.yml: 検索キー {key!r} が {owner} と {tid} の両方にある（曖昧な語は用語集で解消する）")

    @staticmethod
    def _search_keys(t: dict[str, Any]) -> set[str]:
        raw = [t["label"], t["id"], _local(t["id"]), *t["synonyms"]]
        raw += [*t["defines"], *(f"metric:{m}" for m in t["defines"])]
        return {normalize(k) for k in raw if k and normalize(k)}

    def _load_triples(self, raw: dict[str, Any], problems: list[str]) -> None:
        unknown_top = set(raw) - {"version", "triples"}
        if unknown_top:
            problems.append(f"relations.yml: 未知のキー {sorted(unknown_top)}")
        entries = raw.get("triples")
        if not isinstance(entries, list):
            problems.append("relations.yml: triples はリスト")
            return
        seen: set[tuple[str, str, str]] = set()
        for i, tr in enumerate(entries):
            where = f"relations.yml triples[{i}]"
            if not isinstance(tr, dict) or set(tr) != TRIPLE_KEYS:
                problems.append(f"{where}: キーは subject / predicate / object の 3 つだけ")
                continue
            s, p, o = tr["subject"], tr["predicate"], tr["object"]
            if p in GENERATED_PREDICATES:
                problems.append(f"{where}: {p} は手書きしない（{GENERATED_PREDICATES[p]} から生成する）")
                continue
            if p not in PREDICATES:
                problems.append(f"{where}: 未定義の述語 {p!r}（使えるのは {sorted(set(PREDICATES) - set(GENERATED_PREDICATES))}）")
                continue
            dom, rng = PREDICATES[p]
            sk, ok_ = id_kind(s), id_kind(o)
            if sk not in dom:
                problems.append(f"{where}: {p} の主語は {dom} の ID（{s!r}）")
                continue
            if ok_ not in rng:
                problems.append(f"{where}: {p} の目的語は {rng} の ID（{o!r}）")
                continue
            if s == o:
                problems.append(f"{where}: 主語と目的語が同じ（{s}）")
                continue
            for ref, kind in ((s, sk), (o, ok_)):
                if kind == "term" and ref not in self.terms:
                    problems.append(f"{where}: {ref} が glossary.yml に無い")
                if kind == "metric" and _local(ref) not in self.semantic.metrics:
                    problems.append(f"{where}: {ref} が metrics.yml に無い")
            key = (s, p, o)
            if key in seen:
                problems.append(f"{where}: 重複 {s} {p} {o}")
                continue
            seen.add(key)
            self.triples.append({"subject": s, "predicate": p, "object": o})

    def _check_derived_from(self, problems: list[str]) -> None:
        declared: dict[str, set[str]] = {}
        for tr in self.triples:
            if tr["predicate"] == "derived_from" and id_kind(tr["subject"]) == "metric":
                declared.setdefault(_local(tr["subject"]), set()).add(tr["object"])
        for metric, cols in sorted(declared.items()):
            try:
                want = expr_columns(self.semantic, metric)
            except ContextModelError as e:
                problems.append(str(e))
                continue
            missing, extra = sorted(want - cols), sorted(cols - want)
            if missing or extra:
                problems.append(
                    f"relations.yml: metric:{metric} の derived_from が expr の列と一致しない"
                    f"（足りない: {missing} / expr に無い: {extra}）"
                )

    def _check_cycles(self, problems: list[str]) -> None:
        for pred in ("is_a", "part_of"):
            edges: dict[str, list[str]] = {}
            for tr in self.triples:
                if tr["predicate"] == pred:
                    edges.setdefault(tr["subject"], []).append(tr["object"])
            state: dict[str, int] = {}

            def visit(node: str, path: list[str]) -> None:
                state[node] = 1
                for nxt in edges.get(node, []):
                    if state.get(nxt) == 1:
                        problems.append(f"relations.yml: {pred} が循環している: {' -> '.join(path + [node, nxt])}")
                    elif nxt not in state:
                        visit(nxt, path + [node])
                state[node] = 2

            for node in list(edges):
                if node not in state:
                    visit(node, [])

    def _check_manifest(self, problems: list[str]) -> None:
        for tr in self.triples:
            for ref in (tr["subject"], tr["object"]):
                if id_kind(ref) == "column":
                    table, column = _local(ref).split(".", 1)
                    if self.catalog.column(table, column) is None:
                        problems.append(f"relations.yml: {ref} が manifest.json の公開している表の列に無い")
        for name, metric in self.semantic.metrics.items():
            table = self.semantic.sources[metric.source].table
            if self.catalog.table_lineage(table, max_nodes=1) is None:
                problems.append(f"metric:{name} の source {table} が manifest.json に無い（リネージを辿れない）")

    # -- 参照 ---------------------------------------------------------------

    def find(self, term: str) -> dict[str, Any]:
        """find_context の本体。戻り値はモジュール docstring のとおり。"""
        q = normalize(term)
        tid = self._keys.get(q)
        if tid is not None:
            return {"ok": True, "match": "exact", "term": self._context(self.terms[tid]),
                    **self._lineage_note()}

        scored: list[tuple[int, str]] = []
        if q:
            for key, owner in self._keys.items():
                if q in key or (len(key) >= 2 and key in q):
                    scored.append((len(key) if key in q else len(q), owner))
        best: dict[str, int] = {}
        for score, owner in scored:
            best[owner] = max(best.get(owner, 0), score)
        ranked = sorted(best, key=lambda t: (-best[t], t))
        candidates = [
            {"id": t, "label": self.terms[t]["label"], "metrics": self.terms[t]["defines"]}
            for t in ranked[:MAX_CANDIDATES]
        ]
        if candidates:
            return {
                "ok": True, "match": "partial", "candidates": candidates,
                "truncated": len(ranked) > MAX_CANDIDATES,
                "note": "完全一致する用語はありません。候補の label か id で find_context を呼び直してください。",
            }
        return {
            "ok": True, "match": "none", "candidates": [],
            "note": "用語集にありません。推測で指標を当てはめず、list_metrics で定義済みの指標を確認し、"
                    "無ければ「その指標は定義されていません」と回答してください。",
        }

    def _lineage_note(self) -> dict[str, Any]:
        if self.catalog.is_loaded:
            return {}
        return {
            "lineage_unavailable": "dbt manifest.json が未生成のため、表レベルのリネージと列の sensitivity は返せません。",
            "hint": "先に `docker compose run --rm dbt` を実行してください。",
        }

    def _context(self, t: dict[str, Any]) -> dict[str, Any]:
        metric_ids = {f"metric:{m}" for m in t["defines"]}
        touching = {t["id"]} | metric_ids
        relations = [
            {"subject": t["id"], "predicate": "measures", "object": m} for m in sorted(metric_ids)
        ] + [tr for tr in self.triples if tr["subject"] in touching or tr["object"] in touching]
        out: dict[str, Any] = {
            "id": t["id"],
            "label": t["label"],
            "synonyms": t["synonyms"],
            "definition": t["definition"],
            "related": [{"id": r, "label": self.terms[r]["label"]} for r in t["related"]],
            "metrics": [self._metric(m) for m in t["defines"]],
            "relations": relations[:MAX_RELATIONS],
            "relations_truncated": len(relations) > MAX_RELATIONS,
        }
        if not t["defines"]:
            out["note"] = ("この用語に対応する指標は意味層に定義されていません。"
                           "計算せず「その指標は定義されていません」と回答してください。")
        return out

    def _metric(self, name: str) -> dict[str, Any]:
        m = self.semantic.metrics[name]
        table = self.semantic.sources[m.source].table
        declared = sorted(
            tr["object"] for tr in self.triples
            if tr["predicate"] == "derived_from" and tr["subject"] == f"metric:{name}"
        )
        columns = []
        for ref in declared:
            tname, cname = _local(ref).split(".", 1)
            col = self.catalog.column(tname, cname) if self.catalog.is_loaded else None
            columns.append({"id": ref, "table": tname, "column": cname,
                            "sensitivity": col["sensitivity"] if col else None,
                            "queryable": col["queryable"] if col else None})
        lineage = self.catalog.table_lineage(table, max_nodes=MAX_LINEAGE_NODES) if self.catalog.is_loaded else None
        return {
            "name": m.name,
            "label": m.label,
            "unit": m.unit,
            "description": " ".join(m.description.split()),
            "source_table": table,
            "filters": m.filters,
            "table_lineage": {"source": TABLE_LINEAGE_SOURCE, **lineage} if lineage else None,
            "column_lineage": {
                "source": COLUMN_LINEAGE_SOURCE,
                "declared": bool(declared),
                "columns": columns,
            },
        }


def main() -> int:
    try:
        ctx = ContextCatalog(SemanticLayer(), Catalog())
    except (ContextModelError, SemanticModelError) as e:
        print(f"[context] {e}", file=sys.stderr)
        return 2
    manifest = "実行" if ctx.manifest_checked else "飛ばした（manifest.json が無い）"
    print(f"[context] OK: 用語 {len(ctx.terms)} / トリプル {len(ctx.triples)} / manifest に依存する検査: {manifest}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
