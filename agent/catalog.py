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

表レベルのリネージ（v2 設計 §3.1、P4）:
  manifest の depends_on から、agent_gold の表を起点に上流（gold → silver → bronze → seed）を辿る。
  ノードは「層.名前」で表す（agent_gold.fct_orders / gold.fct_orders / silver.silver_orders /
  bronze.bronze_orders / seed.raw_orders）。列レベルは manifest からは出ない（手書きの
  derived_from は agent/context.py が別のキーで返す）。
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
        # リネージ: unique_id -> {"node": 表示名, "layer": 層, "depends_on": [unique_id]}
        self._graph: dict[str, dict[str, Any]] = {}
        # agent_gold.<表> -> 射影モデルの unique_id
        self._agent_nodes: dict[str, str] = {}
        self.load()

    def load(self) -> None:
        if not os.path.exists(self.manifest_path):
            self._models = {}
            self._graph = {}
            self._agent_nodes = {}
            return

        with open(self.manifest_path, encoding="utf-8") as f:
            manifest = json.load(f)

        self._load_graph(manifest)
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

    # -- 表レベルのリネージ（manifest の depends_on） --------------------------

    def _load_graph(self, manifest: dict[str, Any]) -> None:
        graph: dict[str, dict[str, Any]] = {}
        agent_nodes: dict[str, str] = {}
        entries = list((manifest.get("nodes") or {}).items()) + list((manifest.get("sources") or {}).items())
        for uid, node in entries:
            rtype = node.get("resource_type")
            if rtype not in ("model", "seed", "source"):
                continue  # テスト・スナップショット等はリネージに載せない
            name = node.get("name") or uid
            schema = node.get("schema") or ""
            if rtype == "model" and schema == AGENT_SCHEMA:
                layer, label = AGENT_SCHEMA, node.get("alias") or name
                agent_nodes[agent_table(label)] = uid
            elif rtype == "model":
                layer, label = (schema.split("_")[-1] if schema else "model"), name
            else:
                layer, label = rtype, name
            deps = [d for d in ((node.get("depends_on") or {}).get("nodes") or [])]
            graph[uid] = {"node": f"{layer}.{label}", "layer": layer, "depends_on": deps}
        self._graph = graph
        self._agent_nodes = agent_nodes

    def table_lineage(self, table: str, max_nodes: int = 50) -> dict[str, Any] | None:
        """agent_gold の表から上流を辿った表レベルのリネージ。表が manifest に無ければ None。

        nodes は起点から幅優先の順。各ノードの depends_on は直接の上流（表示名）。
        """
        root = self._agent_nodes.get(table if "." in table else agent_table(table))
        if root is None:
            return None
        order: list[str] = []
        seen = {root}
        queue = [root]
        truncated = False
        while queue:
            uid = queue.pop(0)
            if len(order) >= max_nodes:
                truncated = True
                break
            order.append(uid)
            for dep in self._graph.get(uid, {}).get("depends_on", []):
                if dep in self._graph and dep not in seen:
                    seen.add(dep)
                    queue.append(dep)
        nodes = [
            {
                "node": self._graph[uid]["node"],
                "layer": self._graph[uid]["layer"],
                "depends_on": [self._graph[d]["node"] for d in self._graph[uid]["depends_on"] if d in self._graph],
            }
            for uid in order
        ]
        return {"root": self._graph[root]["node"], "nodes": nodes, "truncated": truncated}

    def column(self, table: str, column: str) -> dict[str, Any] | None:
        """エージェントに公開している gold の表の列（name / type / sensitivity）。無ければ None。"""
        m = self._models.get(table.split(".")[-1])
        if m is None:
            return None
        return m["columns"].get(column)

    @property
    def is_loaded(self) -> bool:
        return bool(self._models)

    @property
    def table_names(self) -> list[str]:
        return sorted(m["qualified_name"] for m in self._models.values())
