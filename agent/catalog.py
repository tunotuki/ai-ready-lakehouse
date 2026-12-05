"""
メタデータカタログ — 段階的開示（progressive disclosure）

設計ドキュメント §6「500テーブル問題への対処」に対応。

スキーマ全体をコンテキストに入れない。
  search_tables  -> name + description の要約だけ返す（軽い）
  get_table_schema -> 選ばれた1テーブルの全列を返す（重い）

dbt の manifest.json から description を読むので、
「YAML に書いた説明文がそのまま LLM に届く」構造になっている。
つまり §4 のメタデータ整備が、そのまま精度に効く経路。

L5（v2 設計 §4.2）:
  説明文の正本は gold（_gold__models.yml）だが、エージェントが実際に問い合わせられるのは
  agent.duckdb の射影（agent_gold.<表>）だけなので、表名は agent_gold で返す。
  射影が manifest に無い gold の表は載せない（載せても問い合わせられないため）。
  各列には sensitivity（public / restricted / pii。未指定は restricted）を付け、
  表の contains_pii は列から導出する（YAML に手書きしない）。
  機微列の「見えるが読めない」の表現（queryable）は P5。
"""
from __future__ import annotations

import json
import os
from typing import Any

from agent.projection import AGENT_SCHEMA, agent_table, column_sensitivity

DBT_MANIFEST_PATH = os.environ.get(
    "DBT_MANIFEST_PATH", "/workspace/dbt/target/manifest.json"
)

# エージェントに見せる層（gold のみ。bronze/silver は隠す）
EXPOSED_SCHEMAS = {"gold"}


def _column_meta(cinfo: dict[str, Any]) -> dict[str, Any]:
    """列の meta。dbt は列直下の meta と config.meta のどちらにも置けるので両方見る。"""
    meta = dict((cinfo.get("config") or {}).get("meta") or {})
    meta.update(cinfo.get("meta") or {})
    return meta


class Catalog:
    def __init__(self, manifest_path: str = DBT_MANIFEST_PATH):
        self.manifest_path = manifest_path
        self._models: dict[str, dict[str, Any]] = {}
        self.load()

    def load(self) -> None:
        if not os.path.exists(self.manifest_path):
            self._models = {}
            return

        with open(self.manifest_path, encoding="utf-8") as f:
            manifest = json.load(f)

        nodes = [n for n in manifest.get("nodes", {}).values() if n.get("resource_type") == "model"]
        # 射影が存在する表（agent_gold の alias）
        projected = {
            n.get("alias") or n.get("name")
            for n in nodes
            if n.get("schema") == AGENT_SCHEMA
        }

        models: dict[str, dict[str, Any]] = {}
        for node in nodes:
            schema = node.get("schema", "")
            if schema == AGENT_SCHEMA:
                continue  # 射影そのもの。説明は gold 側を使う
            # dbt は schema を "main_gold" のように prefix 付きで作ることがある
            leaf_schema = schema.split("_")[-1] if schema else ""
            if leaf_schema not in EXPOSED_SCHEMAS:
                continue

            name = node["name"]
            if name not in projected:
                continue
            meta = (node.get("config") or {}).get("meta") or {}
            columns = {
                cname: {
                    "name": cname,
                    "type": cinfo.get("data_type"),
                    "description": (cinfo.get("description") or "").strip(),
                    "sensitivity": column_sensitivity(_column_meta(cinfo)),
                }
                for cname, cinfo in (node.get("columns") or {}).items()
            }
            models[name] = {
                "name": name,
                "schema": AGENT_SCHEMA,
                "qualified_name": agent_table(name),
                "description": (node.get("description") or "").strip(),
                "grain": meta.get("grain"),
                "owner": meta.get("owner"),
                "freshness_sla_hours": meta.get("freshness_sla_hours"),
                # 列から導出する（手書きしない）
                "contains_pii": any(col["sensitivity"] == "pii" for col in columns.values()),
                "columns": columns,
            }
        self._models = models

    # -- 段階1: 軽い検索 ----------------------------------------------------

    def search_tables(self, query: str = "", limit: int = 5) -> list[dict[str, Any]]:
        """テーブルを検索し、name + description の1行要約だけ返す。

        全列は返さない。LLM がテーブルを選んでから get_table_schema を呼ぶ。
        """
        if not self._models:
            return []

        terms = [t.lower() for t in query.split() if t.strip()]
        scored: list[tuple[int, dict[str, Any]]] = []

        for m in self._models.values():
            haystack = " ".join([
                m["name"],
                m["description"],
                " ".join(c["name"] for c in m["columns"].values()),
                " ".join(c["description"] for c in m["columns"].values()),
            ]).lower()

            if not terms:
                score = 1
            else:
                score = sum(haystack.count(t) for t in terms)
                # テーブル名に含まれるものは強く優先
                score += sum(5 for t in terms if t in m["name"].lower())

            if score > 0:
                scored.append((score, m))

        scored.sort(key=lambda x: -x[0])
        results = []
        for _, m in scored[:limit]:
            summary = " ".join(m["description"].split())
            if len(summary) > 300:
                summary = summary[:300] + "…（詳細は get_table_schema で取得）"
            results.append({
                "table": m["qualified_name"],
                "grain": m["grain"],
                "contains_pii": m["contains_pii"],
                "summary": summary,
                "column_count": len(m["columns"]),
            })
        return results

    # -- 段階2: 1テーブルの詳細 --------------------------------------------

    def get_table_schema(self, table: str) -> dict[str, Any]:
        """1テーブルの全列とその説明を返す。"""
        name = table.split(".")[-1]
        m = self._models.get(name)
        if m is None:
            available = sorted(self._models)
            raise KeyError(
                f"テーブル '{table}' は見つかりません（またはエージェントに公開されていません）。"
                f" 利用可能: {available}"
            )
        return {
            "table": m["qualified_name"],
            "grain": m["grain"],
            "owner": m["owner"],
            "freshness_sla_hours": m["freshness_sla_hours"],
            "contains_pii": m["contains_pii"],
            "description": " ".join(m["description"].split()),
            "columns": [
                {
                    "name": c["name"],
                    "type": c["type"],
                    "description": " ".join(c["description"].split()),
                    "sensitivity": c["sensitivity"],
                }
                for c in m["columns"].values()
            ],
        }

    @property
    def is_loaded(self) -> bool:
        return bool(self._models)

    @property
    def table_names(self) -> list[str]:
        return sorted(m["qualified_name"] for m in self._models.values())
