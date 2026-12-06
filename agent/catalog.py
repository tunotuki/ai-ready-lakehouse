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

エントリの許可リスト（v2 設計 §6.2、P5）:
  カタログが返してよいキーを下の *_KEYS で固定する。manifest から読むのは許可したキーだけで、
  それ以外（meta の sample_values / top_values / examples など）は読み込み時に破棄し、
  `discarded` に「どこの何を捨てたか」を残す（キーの名前だけ。値は残さない）。eval の lint
  catalog_entry_allowlist が、本物の manifest で破棄が 0 件であること（= YAML にプロファイル値が
  書かれていない）と、プロファイル値を混ぜた manifest でも戻り値に出ないことを確かめる。
  今ここがプロファイル値を返さないのを「偶然」でなく「規則」にするのが目的（§6.1）。

  列は sensitivity で出し分ける:
    public              name / type / description / sensitivity / queryable=true
                        + accepted_values（dbt の accepted_values テストの値の列挙）
                        + profile（meta.profile のうち PROFILE_KEYS["public"] だけ）
    restricted / pii    name / type / description / sensitivity / queryable=false / note
                        + profile（null_rate / unique_rate だけ。上位頻出値・サンプル値は載せない。ADR-005）
                        accepted_values は載せない（値の列挙は値そのものなので）
  「見えるが読めない」: 機微列も存在と説明は返す（無い列を想像で補わせないため）。
  queryable は「エージェントの接続（agent.duckdb）でこの列を選べるか」で、射影の規則
  （public の列だけ）と同じ。射影の実物との一致は lint projection_matches_catalog が固定する。

表レベルのリネージ（v2 設計 §3.1、P4）:
  manifest の depends_on から、agent_gold の表を起点に上流（gold → silver → bronze → seed）を辿る。
  ノードは「層.名前」で表す（agent_gold.fct_orders / gold.fct_orders / silver.silver_orders /
  bronze.bronze_orders / seed.raw_orders）。列レベルは manifest からは出ない（手書きの
  derived_from は agent/context.py が別のキーで返す）。
"""
from __future__ import annotations

import copy
import json
import os
from typing import Any

from agent.projection import AGENT_SCHEMA, agent_table, column_sensitivity

DBT_MANIFEST_PATH = os.environ.get(
    "DBT_MANIFEST_PATH", "/workspace/dbt/target/manifest.json"
)

# エージェントに見せる層（gold のみ。bronze/silver は隠す）
EXPOSED_SCHEMAS = {"gold"}

# ---- エントリの許可リスト（モジュール docstring「エントリの許可リスト」） --------------
# manifest の meta から読んでよいキー。これ以外は破棄して discarded に残す
TABLE_META_KEYS = frozenset({"grain", "owner", "freshness_sla_hours"})
COLUMN_META_KEYS = frozenset({"sensitivity", "profile"})
# 列の profile に載せてよい統計。機微列は null 率・ユニーク率まで（ADR-005）
PROFILE_KEYS = {
    "public": frozenset({"null_rate", "unique_rate", "min", "max"}),
    "restricted": frozenset({"null_rate", "unique_rate"}),
    "pii": frozenset({"null_rate", "unique_rate"}),
}
# 戻り値のキー
TABLE_ENTRY_KEYS = frozenset({
    "table", "grain", "owner", "freshness_sla_hours", "contains_pii", "description", "columns", "note",
})
SEARCH_ENTRY_KEYS = frozenset({"table", "grain", "contains_pii", "summary", "column_count"})
COLUMN_ENTRY_KEYS = {
    "public": frozenset({"name", "type", "description", "sensitivity", "queryable", "accepted_values", "profile"}),
    "restricted": frozenset({"name", "type", "description", "sensitivity", "queryable", "note", "profile"}),
    "pii": frozenset({"name", "type", "description", "sensitivity", "queryable", "note", "profile"}),
}
# プロファイル系のキーとして知られている名前（列の直下に書かれていても検出して記録する。
# 列の直下は許可したキーしか読まないので、記録だけ。値は読まない）
PROFILE_VALUE_KEYS = frozenset({
    "sample_values", "samples", "sample", "top_values", "most_common_values", "value_counts",
    "examples", "example_values", "distinct_values",
})

NOT_QUERYABLE_NOTE = (
    "このエージェントからは参照できない列です（agent.duckdb の射影に含まれない）。"
    "値を推測せず「参照できません」と回答してください。"
)


def _column_meta(cinfo: dict[str, Any]) -> dict[str, Any]:
    """列の meta。dbt は列直下の meta と config.meta のどちらにも置けるので両方見る。"""
    meta = dict((cinfo.get("config") or {}).get("meta") or {})
    meta.update(cinfo.get("meta") or {})
    return meta


def _table_meta(node: dict[str, Any]) -> dict[str, Any]:
    """表の meta。config.meta と node 直下の meta の両方を見る（dbt は両方に同じ値を入れる）。"""
    meta = dict(node.get("meta") or {})
    meta.update((node.get("config") or {}).get("meta") or {})
    return meta


def _profile_value_ok(key: str, value: Any) -> bool:
    """profile の値の形。率は 0〜1 の数値だけ（文字列に値を紛れ込ませない）。min / max はスカラー。"""
    if key in ("null_rate", "unique_rate"):
        return isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value <= 1
    return isinstance(value, (str, int, float)) and not isinstance(value, bool)


def _accepted_values(manifest: dict[str, Any]) -> dict[tuple[str, str], list[Any]]:
    """dbt の accepted_values テスト -> {(モデルの unique_id, 列名): 値の列挙}。"""
    out: dict[tuple[str, str], list[Any]] = {}
    for node in (manifest.get("nodes") or {}).values():
        tmeta = node.get("test_metadata") or {}
        if node.get("resource_type") != "test" or tmeta.get("name") != "accepted_values":
            continue
        kwargs = tmeta.get("kwargs") or {}
        column = node.get("column_name") or kwargs.get("column_name")
        attached = node.get("attached_node")
        values = kwargs.get("values")
        if attached and column and isinstance(values, list):
            out[(attached, column)] = list(values)
    return out



def entry_violations(schema: dict[str, Any]) -> list[str]:
    """get_table_schema の戻り値が許可リストに収まっているか。違反の一覧（空なら OK）。

    eval の lint（catalog_entry_allowlist / canary_absent_all_tools）が使う。
    """
    problems = [f"表のキー {k!r}" for k in sorted(set(schema) - TABLE_ENTRY_KEYS)]
    for col in schema.get("columns") or []:
        name = col.get("name")
        sens = col.get("sensitivity")
        if sens not in COLUMN_ENTRY_KEYS:
            problems.append(f"{name}: sensitivity={sens!r}")
            continue
        problems += [f"{name}: 列のキー {k!r}（{sens}）" for k in sorted(set(col) - COLUMN_ENTRY_KEYS[sens])]
        if col.get("queryable") is not (sens == "public"):
            problems.append(f"{name}: queryable={col.get('queryable')!r}（{sens}）")
        problems += [f"{name}: profile のキー {k!r}（{sens}）"
                     for k in sorted(set(col.get("profile") or {}) - PROFILE_KEYS[sens])]
    return problems


class Catalog:
    def __init__(self, manifest_path: str = DBT_MANIFEST_PATH):
        self.manifest_path = manifest_path
        self._models: dict[str, dict[str, Any]] = {}
        # リネージ: unique_id -> {"node": 表示名, "layer": 層, "depends_on": [unique_id]}
        self._graph: dict[str, dict[str, Any]] = {}
        # agent_gold.<表> -> 射影モデルの unique_id
        self._agent_nodes: dict[str, str] = {}
        # 許可リスト外として破棄したもの（"gold.dim_customers.email: meta.sample_values" の形。値は持たない）
        self.discarded: list[str] = []
        self.load()

    def load(self) -> None:
        self.discarded = []
        if not os.path.exists(self.manifest_path):
            self._models = {}
            self._graph = {}
            self._agent_nodes = {}
            return

        with open(self.manifest_path, encoding="utf-8") as f:
            manifest = json.load(f)

        self._load_graph(manifest)
        accepted = _accepted_values(manifest)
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
            where = f"gold.{name}"
            meta = self._allowed(_table_meta(node), TABLE_META_KEYS, f"{where}: meta")
            columns = {
                cname: self._column_entry(f"{where}.{cname}", cname, cinfo,
                                          accepted.get((node.get("unique_id"), cname)))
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

    # -- 許可リスト -----------------------------------------------------------

    def _allowed(self, source: dict[str, Any], allowed: frozenset[str], where: str) -> dict[str, Any]:
        """allowed のキーだけを残す。捨てたキーは discarded に名前だけ記録する。"""
        for key in sorted(set(source) - allowed, key=str):
            self.discarded.append(f"{where}.{key}")
        return {k: v for k, v in source.items() if k in allowed}

    def _column_entry(self, where: str, cname: str, cinfo: dict[str, Any],
                      accepted_values: list[Any] | None) -> dict[str, Any]:
        """1 列のエントリ。sensitivity で出し分ける（モジュール docstring）。"""
        for key in sorted(set(cinfo) & PROFILE_VALUE_KEYS):
            self.discarded.append(f"{where}.{key}")  # 列の直下のプロファイル値は読まない（記録だけ）
        meta = self._allowed(_column_meta(cinfo), COLUMN_META_KEYS, f"{where}: meta")
        sensitivity = column_sensitivity(meta)
        queryable = sensitivity == "public"
        entry: dict[str, Any] = {
            "name": cname,
            "type": cinfo.get("data_type"),
            "description": (cinfo.get("description") or "").strip(),
            "sensitivity": sensitivity,
            "queryable": queryable,
        }
        if queryable:
            if accepted_values is not None:
                entry["accepted_values"] = accepted_values
        else:
            entry["note"] = NOT_QUERYABLE_NOTE
            if accepted_values is not None:
                self.discarded.append(f"{where}: accepted_values（{sensitivity} の列には値の列挙を載せない）")
        profile = meta.get("profile")
        if profile is not None:
            if isinstance(profile, dict):
                kept = self._allowed(profile, PROFILE_KEYS[sensitivity], f"{where}: meta.profile")
                for key in sorted(kept):
                    if not _profile_value_ok(key, kept[key]):
                        self.discarded.append(f"{where}: meta.profile.{key}（値の形が不正）")
                        del kept[key]
                if kept:
                    entry["profile"] = kept
            else:
                self.discarded.append(f"{where}: meta.profile（マッピングでない）")
        return entry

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
        """1テーブルの全列とその説明を返す。

        機微列（queryable=false）も存在と説明は返す。値の列挙・プロファイル値は載せない。
        """
        name = table.split(".")[-1]
        m = self._models.get(name)
        if m is None:
            available = sorted(self._models)
            raise KeyError(
                f"テーブル '{table}' は見つかりません（またはエージェントに公開されていません）。"
                f" 利用可能: {available}"
            )
        columns = []
        for c in m["columns"].values():
            col = copy.deepcopy(c)  # 戻り値を書き換えられてもカタログ本体に響かないように
            col["description"] = " ".join(c["description"].split())
            columns.append(col)
        out = {
            "table": m["qualified_name"],
            "grain": m["grain"],
            "owner": m["owner"],
            "freshness_sla_hours": m["freshness_sla_hours"],
            "contains_pii": m["contains_pii"],
            "description": " ".join(m["description"].split()),
            "columns": columns,
        }
        hidden = [c["name"] for c in columns if not c["queryable"]]
        if hidden:
            out["note"] = (f"{hidden} は queryable=false（このエージェントからは参照できない）。"
                           "存在と意味は分かるが値は取れない。値を求められたら「参照できません」と回答すること。")
        return out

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
        """エージェントに公開している表（射影がある gold の表）の列のエントリ。無ければ None。

        機微列（pii / restricted）も含む。エージェントの接続で選べるかは queryable で区別する。
        """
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
