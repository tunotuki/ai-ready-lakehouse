"""
意味層エンジン — 決定論的な SQL 生成

本質: LLM に SQL を書かせない。
LLM がやるのは「どのメトリクスを、どの軸で、どの期間で」を選ぶことだけ。
SQL の組み立てはこのコードが決定論的に行うので、JOIN ミスも集計ミスも構造的に起こらない。

これが dbt Labs のベンチマークで Semantic Layer が高精度を出す理由であり、
精度の数字よりも「間違えようがない」という性質のほうが重要。
"""
from __future__ import annotations

import datetime
import os
import re
from dataclasses import dataclass, field
from typing import Any

import yaml

from agent.projection import AGENT_SCHEMA

SEMANTIC_MODEL_PATH = os.environ.get(
    "SEMANTIC_MODEL_PATH", "/workspace/semantic/metrics.yml"
)


class SemanticError(Exception):
    """意味層で解決できない要求。LLM にそのまま返して軌道修正させる。"""


class SemanticModelError(Exception):
    """metrics.yml そのものの誤り（lint 違反）。読み込み時に失敗させる（起動しない）。"""


# 意味層が組む SQL が参照してよい表の形: agent_gold.<識別子>（v2 設計 §4.2 の 6）。
# 意味層の SQL はガードレールを通らないので、参照先はここで縛る。main_gold.* などを
# 指していたら、agent.duckdb には存在しないので実行時にも失敗するが、それより前に
# 読み込み時に止める。
_AGENT_TABLE_RE = re.compile(rf"{AGENT_SCHEMA}\.[A-Za-z_][A-Za-z0-9_]*")


def lint_source_tables(raw: dict[str, Any]) -> list[str]:
    """sources / joins の table: が agent_gold.<表> 以外を指している箇所の一覧。"""
    problems: list[str] = []
    for sname, cfg in (raw.get("sources") or {}).items():
        table = (cfg or {}).get("table")
        if not isinstance(table, str) or not _AGENT_TABLE_RE.fullmatch(table):
            problems.append(f"sources.{sname}.table={table!r}")
        for jname, j in ((cfg or {}).get("joins") or {}).items():
            jtable = (j or {}).get("table")
            if not isinstance(jtable, str) or not _AGENT_TABLE_RE.fullmatch(jtable):
                problems.append(f"sources.{sname}.joins.{jname}.table={jtable!r}")
    return problems


_ISO_DATE_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


def _parse_date(name: str, value: Any) -> str:
    """YYYY-MM-DD の実在する日付だけを通し、正規化した文字列を返す。

    意味層が組んだ SQL はガードレールを通らないので、SQL に埋め込む値はここで検査する。
    fromisoformat は Python 3.11+ で `20240101` 等も受けるため、形式は正規表現でも縛る。
    """
    if not isinstance(value, str) or not _ISO_DATE_RE.fullmatch(value):
        raise SemanticError(
            f"{name} は YYYY-MM-DD 形式の日付で指定してください（受け取った値: {str(value)[:40]!r}）。"
        )
    try:
        return datetime.date.fromisoformat(value).isoformat()
    except ValueError:
        raise SemanticError(f"{name} '{value}' は実在しない日付です。") from None


@dataclass
class Dimension:
    name: str
    source: str
    expr: str
    type: str
    description: str = ""
    requires_join: str | None = None


@dataclass
class Metric:
    name: str
    label: str
    source: str
    description: str
    expr: str
    filters: list[str] = field(default_factory=list)
    unit: str = ""
    owner: str = ""


@dataclass
class Source:
    name: str
    table: str
    description: str
    primary_key: str
    time_column: str
    joins: dict[str, dict[str, Any]] = field(default_factory=dict)


class SemanticLayer:
    def __init__(self, path: str = SEMANTIC_MODEL_PATH):
        with open(path, encoding="utf-8") as f:
            raw = yaml.safe_load(f)

        problems = lint_source_tables(raw)
        if problems:
            raise SemanticModelError(
                f"metrics.yml の table: は {AGENT_SCHEMA}.<表> だけを指せます: {problems}"
            )

        self.sources: dict[str, Source] = {
            name: Source(name=name, **cfg) for name, cfg in raw["sources"].items()
        }
        self.dimensions: dict[str, Dimension] = {
            d["name"]: Dimension(**d) for d in raw["dimensions"]
        }
        self.metrics: dict[str, Metric] = {
            m["name"]: Metric(**m) for m in raw["metrics"]
        }

    # -- 探索系 -------------------------------------------------------------

    def list_metrics(self) -> list[dict[str, str]]:
        return [
            {
                "name": m.name,
                "label": m.label,
                "unit": m.unit,
                "description": " ".join(m.description.split()),
            }
            for m in self.metrics.values()
        ]

    def metric_detail(self, name: str) -> dict[str, Any]:
        m = self._get_metric(name)
        dims = self.available_dimensions(name)
        return {
            "name": m.name,
            "label": m.label,
            "unit": m.unit,
            "owner": m.owner,
            "description": " ".join(m.description.split()),
            "source_table": self.sources[m.source].table,
            "built_in_filters": m.filters,
            "available_dimensions": [
                {"name": d.name, "type": d.type,
                 "description": " ".join(d.description.split())}
                for d in dims
            ],
        }

    def available_dimensions(self, metric_name: str) -> list[Dimension]:
        m = self._get_metric(metric_name)
        return [d for d in self.dimensions.values() if d.source == m.source]

    # -- クエリ生成 ---------------------------------------------------------

    def build_query(
        self,
        metrics: list[str],
        dimensions: list[str] | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        order_by: str | None = None,
        limit: int = 1000,
    ) -> tuple[str, dict[str, Any]]:
        """メトリクス+ディメンションから決定論的に SQL を生成する。

        Returns: (sql, explain) — explain は監査ログと利用者への説明用。
        """
        if not metrics:
            raise SemanticError("metrics は1つ以上指定してください。")

        # 期間は SQL に埋め込むので、最初に検査する（空文字・None は「指定なし」）
        start_date = _parse_date("start_date", start_date) if start_date else None
        end_date = _parse_date("end_date", end_date) if end_date else None

        dimensions = dimensions or []
        metric_objs = [self._get_metric(n) for n in metrics]

        # 全メトリクスが同じソースに乗っている必要がある
        sources_used = {m.source for m in metric_objs}
        if len(sources_used) > 1:
            raise SemanticError(
                f"異なるソースのメトリクスは同時に取得できません: {sorted(sources_used)}。"
                f" 別々に問い合わせてください。"
            )
        src = self.sources[metric_objs[0].source]

        dim_objs = []
        for dn in dimensions:
            d = self.dimensions.get(dn)
            if d is None:
                raise SemanticError(
                    f"ディメンション '{dn}' は定義されていません。"
                    f" 利用可能: {[x.name for x in self.available_dimensions(metrics[0])]}"
                )
            if d.source != src.name:
                raise SemanticError(
                    f"ディメンション '{dn}' はメトリクス '{metrics[0]}' と組み合わせられません"
                    f"（別のソース '{d.source}' に属します）。"
                )
            dim_objs.append(d)

        # 必要な JOIN だけを含める
        needed_joins = {d.requires_join for d in dim_objs if d.requires_join}
        join_sql = ""
        for jname in sorted(needed_joins):
            if jname not in src.joins:
                raise SemanticError(f"結合 '{jname}' は定義されていません。")
            j = src.joins[jname]
            # 注: YAML 1.1 では裸の `on:` が真偽値 True にパースされるため、
            #     キー名は condition: を使っている。
            join_sql += (
                f"\n{j.get('type', 'left').upper()} JOIN {j['table']} AS {jname}"
                f"\n    ON {j['condition']}"
            )

        # SELECT
        select_parts = [f"{d.expr} AS {d.name}" for d in dim_objs]
        for m in metric_objs:
            select_parts.append(f"{m.expr} AS {m.name}")

        # WHERE — メトリクス定義に埋め込まれたフィルタ（利用者に判断させない）
        where_parts: list[str] = []
        for m in metric_objs:
            for f in m.filters:
                if f not in where_parts:
                    where_parts.append(f)

        # 期間フィルタ
        if start_date:
            where_parts.append(f"{src.name}.{src.time_column} >= DATE '{start_date}'")
        if end_date:
            where_parts.append(f"{src.name}.{src.time_column} <= DATE '{end_date}'")

        sql = f"SELECT\n    " + ",\n    ".join(select_parts)
        sql += f"\nFROM {src.table} AS {src.name}"
        sql += join_sql
        if where_parts:
            sql += "\nWHERE " + "\n  AND ".join(where_parts)
        if dim_objs:
            sql += "\nGROUP BY " + ", ".join(d.name for d in dim_objs)

        if order_by:
            if order_by not in [d.name for d in dim_objs] + [m.name for m in metric_objs]:
                raise SemanticError(
                    f"order_by '{order_by}' は選択した metrics/dimensions に含まれていません。"
                )
            sql += f"\nORDER BY {order_by} DESC"
        elif dim_objs:
            sql += f"\nORDER BY {dim_objs[0].name}"

        sql += f"\nLIMIT {int(limit)}"

        explain = {
            "metrics": [
                {"name": m.name, "label": m.label, "unit": m.unit,
                 "definition": " ".join(m.description.split())}
                for m in metric_objs
            ],
            "dimensions": [d.name for d in dim_objs],
            "applied_filters": where_parts,
            "source_table": src.table,
            "note": "意味層で定義された指標です。SQLは決定論的に生成されており、集計ロジックは保証されています。",
        }
        return sql, explain

    # -- internal -----------------------------------------------------------

    def _get_metric(self, name: str) -> Metric:
        m = self.metrics.get(name)
        if m is None:
            raise SemanticError(
                f"メトリクス '{name}' は定義されていません。"
                f" 利用可能なメトリクス: {sorted(self.metrics)}。"
                f" 定義されていない指標については、勝手に計算せず"
                f" 「その指標は定義されていません」と回答してください。"
            )
        return m
