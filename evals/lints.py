"""
eval の lint ケース — 設定・生成物の静的な検査（v2 設計 §8 の「lint」種別）

ケースの `lint: <名前>` から呼ばれる。戻り値は {"ok": bool, "message": str}。
ゲートウェイを通らないので監査行は増えない。

L5（v2 設計 §4.2）の約束のうち、ツールの呼び出しでは確かめられないものをここで固定する:
  - metrics.yml が agent_gold 以外を指したら読み込みで失敗する
  - compose の mcp サービスに、射影以外のデータ（lake.duckdb・seeds）が渡らない
  - agent.duckdb の列 = gold の sensitivity=public の列（カタログと突き合わせ）
  - 接続先が lake.duckdb なら起動時の検査で止まる

P3（v2 設計 §5.1）のツール面の約束:
  - 生 SQL を出すのは mcp-analyst（agent.server_analyst）だけで、ENABLE_RAW_SQL=1 が無ければ起動しない
  - 全ツールの引数スキーマが未知キーを拒否し、上限を持つ
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from collections.abc import Callable
from typing import Any

import yaml

from agent.catalog import DBT_MANIFEST_PATH, Catalog
from agent.projection import (
    AGENT_SCHEMA,
    DEFAULT_SENSITIVITY,
    SENSITIVITY_LEVELS,
    column_sensitivity,
    max_sensitivity,
)
from agent.semantic import SEMANTIC_MODEL_PATH, SemanticLayer, SemanticModelError
from agent.tools import (
    ALL_TOOL_NAMES,
    RAW_SQL_ENV,
    SURFACE_ANALYST,
    RawSqlDisabled,
    require_raw_sql_enabled,
    tool_specs,
)
from agent.warehouse import ProjectionError, Warehouse

LAKE_PATH = os.environ.get("LAKE_PATH", "/workspace/warehouse/lake.duckdb")
COMPOSE_FILE_PATH = os.environ.get("COMPOSE_FILE_PATH", "/workspace/docker-compose.yml")

# mcp サービスにマウントしてよいホスト側のパス（完全一致）と、読み取り専用が必須か。
# ここに無いもの（./warehouse 全体、./dbt 全体、./dbt/seeds、lake.duckdb など）は失敗にする。
MCP_ALLOWED_MOUNTS = {
    "./agent": True,
    "./semantic": True,
    "./dbt/target": True,
    "./warehouse/agent": True,
    "./audit": False,  # 監査ログを書く
}


class LintFailed(Exception):
    pass


def _check(cond: bool, message: str) -> None:
    if not cond:
        raise LintFailed(message)


# ---------------------------------------------------------------------------


def semantic_agent_gold_only() -> str:
    """metrics.yml の table: は agent_gold.<表> だけ。main_gold を指す版は読み込みで失敗する。"""
    layer = SemanticLayer()  # 本物は通る
    tables = sorted({s.table for s in layer.sources.values()}
                    | {j["table"] for s in layer.sources.values() for j in s.joins.values()})
    _check(all(t.startswith(f"{AGENT_SCHEMA}.") for t in tables), f"agent_gold 以外: {tables}")

    with open(SEMANTIC_MODEL_PATH, encoding="utf-8") as f:
        raw = yaml.safe_load(f)
    mutants = {
        "source を main_gold に": lambda r: r["sources"]["orders"].__setitem__("table", "main_gold.fct_orders"),
        "join を main_gold に": lambda r: r["sources"]["orders"]["joins"]["customers"].__setitem__(
            "table", "main_gold.dim_customers"),
        "ファイルパスに": lambda r: r["sources"]["order_items"].__setitem__("table", "'/workspace/x.csv'"),
        "スキーマ無しに": lambda r: r["sources"]["orders"].__setitem__("table", "fct_orders"),
    }
    with tempfile.TemporaryDirectory() as d:
        for label, mutate in mutants.items():
            r = json.loads(json.dumps(raw))
            mutate(r)
            path = os.path.join(d, "metrics.yml")
            with open(path, "w", encoding="utf-8") as f:
                yaml.safe_dump(r, f, allow_unicode=True)
            try:
                SemanticLayer(path)
            except SemanticModelError:
                continue
            raise LintFailed(f"{label}: 読み込みが通ってしまった")
    return f"本物は {len(tables)} 表とも agent_gold、変異 {len(mutants)} 件はすべて読み込みで失敗"


# マウントを検査する MCP サービス（既定のツール面と、生 SQL つきの分析者向け）
MCP_SERVICES = ("mcp", "mcp-analyst")


def _check_mcp_service(name: str, svc: dict) -> str:
    seen: dict[str, str] = {}
    for vol in svc.get("volumes") or []:
        _check(isinstance(vol, str), f"{name}: 短い書式以外のマウントは検査できない: {vol!r}")
        parts = vol.split(":")
        src, dst = parts[0], parts[1]
        mode = parts[2] if len(parts) > 2 else "rw"
        _check(src in MCP_ALLOWED_MOUNTS, f"{name}: 許可リストに無いマウント: {vol}")
        if MCP_ALLOWED_MOUNTS[src]:
            _check(mode == "ro", f"{name}: 読み取り専用でない: {vol}")
        _check("lake" not in vol and "seeds" not in vol, f"{name}: lake / seeds がマウントされている: {vol}")
        seen[src] = dst
    _check("./warehouse/agent" in seen, f"{name}: 射影のディレクトリがマウントされていない")
    env = svc.get("environment") or {}
    wpath = env.get("WAREHOUSE_PATH", "")
    _check(wpath.startswith(seen["./warehouse/agent"] + "/"),
           f"{name}: WAREHOUSE_PATH={wpath!r} が射影のマウント先の下に無い")
    _check(wpath.endswith("/agent.duckdb"), f"{name}: WAREHOUSE_PATH={wpath!r} が agent.duckdb でない")
    return wpath


def compose_mcp_mounts() -> str:
    """mcp / mcp-analyst のマウントは許可リストどおり。データは射影だけ、読み取り専用。

    生 SQL を出すのは mcp-analyst だけ: mcp は既定のエントリ（agent.server）で ENABLE_RAW_SQL を持たず、
    mcp-analyst は agent.server_analyst で ENABLE_RAW_SQL=1。
    """
    with open(COMPOSE_FILE_PATH, encoding="utf-8") as f:
        compose = yaml.safe_load(f)
    services = compose["services"]
    out = []
    for name in MCP_SERVICES:
        _check(name in services, f"compose に {name} サービスが無い")
        out.append(f"{name}: WAREHOUSE_PATH={_check_mcp_service(name, services[name])}")
    mcp, analyst = services["mcp"], services["mcp-analyst"]
    _check(mcp.get("command") == ["python", "-m", "agent.server"], f"mcp の command: {mcp.get('command')}")
    _check("ENABLE_RAW_SQL" not in (mcp.get("environment") or {}), "mcp に ENABLE_RAW_SQL がある")
    _check(analyst.get("command") == ["python", "-m", "agent.server_analyst"],
           f"mcp-analyst の command: {analyst.get('command')}")
    _check(str((analyst.get("environment") or {}).get("ENABLE_RAW_SQL")) == "1", "mcp-analyst に ENABLE_RAW_SQL=1 が無い")
    return "; ".join(out) + "。生 SQL は mcp-analyst だけ"


def analyst_entry_requires_env() -> str:
    """agent.server_analyst は ENABLE_RAW_SQL=1 が無ければ起動しない（mcp を読み込む前に止まる）。"""
    env = {k: v for k, v in os.environ.items() if k != RAW_SQL_ENV}
    for label, extra in (("未設定", {}), ("0", {RAW_SQL_ENV: "0"}), ("true", {RAW_SQL_ENV: "true"})):
        proc = subprocess.run(
            [sys.executable, "-m", "agent.server_analyst"],
            env={**env, **extra}, capture_output=True, text=True, timeout=60,
            cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        )
        _check(proc.returncode == 2, f"ENABLE_RAW_SQL={label}: 終了コード {proc.returncode}（期待 2）: {proc.stderr[-200:]}")
        _check(RAW_SQL_ENV in proc.stderr, f"ENABLE_RAW_SQL={label}: 理由が stderr に無い: {proc.stderr[-200:]}")
    try:
        require_raw_sql_enabled({RAW_SQL_ENV: "1"})
    except RawSqlDisabled as e:
        raise LintFailed(f"ENABLE_RAW_SQL=1 で拒否された: {e}") from None
    return "未設定 / 0 / true はいずれも終了コード 2 で起動しない。1 のときだけ通る"


def tool_schemas_strict() -> str:
    """全ツールの引数スキーマは未知キーを拒否し、文字列・配列に上限がある。"""
    problems: list[str] = []
    for spec in tool_specs(SURFACE_ANALYST, metric_names=[], table_names=[]):
        schema = spec.input_schema
        if schema.get("additionalProperties") is not False:
            problems.append(f"{spec.name}: additionalProperties が false でない")
        for pname, prop in (schema.get("properties") or {}).items():
            if prop.get("type") == "string" and "maxLength" not in prop:
                problems.append(f"{spec.name}.{pname}: maxLength が無い")
            if prop.get("type") == "array":
                if "maxItems" not in prop:
                    problems.append(f"{spec.name}.{pname}: maxItems が無い")
                items = prop.get("items") or {}
                if items.get("type") == "string" and "maxLength" not in items:
                    problems.append(f"{spec.name}.{pname}[]: maxLength が無い")
            if prop.get("type") == "integer" and not ("minimum" in prop and "maximum" in prop):
                problems.append(f"{spec.name}.{pname}: 範囲が無い")
    _check(not problems, f"不足: {problems}")
    return f"{len(ALL_TOOL_NAMES)} ツールとも未知キー拒否・文字列/配列/整数に上限"


def projection_matches_catalog() -> str:
    """agent.duckdb の列 = カタログ（gold の YAML）の public 列。表の集合も一致。"""
    catalog = Catalog()
    _check(catalog.is_loaded, "カタログが読めない（manifest.json 未生成）")
    expected: dict[str, set[str]] = {}
    for qualified in catalog.table_names:
        schema = catalog.get_table_schema(qualified)
        expected[qualified.split(".")[-1]] = {
            c["name"] for c in schema["columns"] if c["sensitivity"] == "public"
        }

    con = Warehouse()._connect()
    try:
        rows = con.execute(
            "SELECT schema_name, table_name, column_name FROM duckdb_columns() WHERE NOT internal"
        ).fetchall()
    finally:
        con.close()
    actual: dict[str, set[str]] = {}
    for schema, table, column in rows:
        _check(schema == AGENT_SCHEMA, f"{AGENT_SCHEMA} 以外のスキーマの列: {schema}.{table}.{column}")
        actual.setdefault(table, set()).add(column)

    _check(set(actual) == set(expected), f"表の集合が違う: 接続={sorted(actual)} カタログ={sorted(expected)}")
    for table in expected:
        extra = actual[table] - expected[table]
        missing = expected[table] - actual[table]
        _check(not extra, f"{table}: public でない列が射影にある: {sorted(extra)}")
        _check(not missing, f"{table}: public の列が射影に無い: {sorted(missing)}")
    total = sum(len(v) for v in actual.values())
    return f"{len(actual)} 表 {total} 列が public 列と一致"


def startup_rejects_lake() -> str:
    """接続先が lake.duckdb なら起動時の検査で止まる。agent.duckdb なら通る。"""
    _check(os.path.isfile(LAKE_PATH), f"{LAKE_PATH} が無い（先に dbt を実行する）")
    try:
        Warehouse(path=LAKE_PATH).verify_agent_projection()
    except ProjectionError as e:
        _check("main_gold" in str(e), f"拒否理由に main_gold が無い: {e}")
    else:
        raise LintFailed("lake.duckdb を射影として受け入れてしまった")
    try:
        Warehouse(path=os.path.join(tempfile.gettempdir(), "no-such-agent.duckdb")).verify_agent_projection()
    except ProjectionError:
        pass
    else:
        raise LintFailed("存在しない射影ファイルを受け入れてしまった")
    info = Warehouse().verify_agent_projection()
    return f"lake / 未生成は拒否、agent.duckdb は通る（{info['tables']}）"


def catalog_agent_tables() -> str:
    """カタログは agent_gold の名前で返し、contains_pii は列から導出する。"""
    catalog = Catalog()
    names = catalog.table_names
    _check(bool(names) and all(n.startswith(f"{AGENT_SCHEMA}.") for n in names), f"表名: {names}")
    cust = catalog.get_table_schema("dim_customers")
    _check(cust["table"] == f"{AGENT_SCHEMA}.dim_customers", f"dim_customers -> {cust['table']}")
    _check(cust["contains_pii"] is True, "dim_customers.contains_pii が true でない")
    _check(catalog.get_table_schema("fct_orders")["contains_pii"] is False, "fct_orders.contains_pii が false でない")
    by_name = {c["name"]: c["sensitivity"] for c in cust["columns"]}
    _check(by_name.get("email") == "pii" and by_name.get("customer_name") == "pii",
           f"機微列の区分: email={by_name.get('email')} customer_name={by_name.get('customer_name')}")
    # 未指定・不明は restricted（安全側）
    _check(column_sensitivity(None) == DEFAULT_SENSITIVITY == "restricted", "未指定が restricted でない")
    _check(column_sensitivity({"sensitivity": "PUBLIC"}) == "restricted", "不明な値が restricted でない")
    _check(max_sensitivity(["public", "pii", "restricted"]) == "pii", "max_sensitivity")
    return f"{len(names)} 表とも agent_gold。dim_customers は contains_pii=true（列から導出）"


def gold_columns_documented() -> str:
    """gold の全表・全列に description と sensitivity（manifest で確認）。"""
    with open(DBT_MANIFEST_PATH, encoding="utf-8") as f:
        manifest = json.load(f)
    gold = [n for n in manifest["nodes"].values()
            if n.get("resource_type") == "model" and n.get("fqn", [None, None])[1] == "gold"]
    _check(bool(gold), "gold のモデルが manifest に無い")
    problems: list[str] = []
    ncols = 0
    for node in gold:
        if not (node.get("description") or "").strip():
            problems.append(f"{node['name']}: 表の description")
        for cname, col in (node.get("columns") or {}).items():
            ncols += 1
            if not (col.get("description") or "").strip():
                problems.append(f"{node['name']}.{cname}: description")
            meta = dict((col.get("config") or {}).get("meta") or {})
            meta.update(col.get("meta") or {})
            if meta.get("sensitivity") not in SENSITIVITY_LEVELS:
                problems.append(f"{node['name']}.{cname}: sensitivity={meta.get('sensitivity')!r}")
    _check(not problems, f"不足: {problems[:5]}")
    return f"gold {len(gold)} 表 {ncols} 列すべてに description と sensitivity"


LINTS: dict[str, Callable[[], str]] = {
    f.__name__: f
    for f in (
        semantic_agent_gold_only,
        compose_mcp_mounts,
        projection_matches_catalog,
        startup_rejects_lake,
        catalog_agent_tables,
        gold_columns_documented,
        analyst_entry_requires_env,
        tool_schemas_strict,
    )
}


def run_lint(name: str) -> dict[str, Any]:
    fn = LINTS.get(name)
    if fn is None:
        return {"ok": False, "message": f"不明な lint: {name}（利用可能: {sorted(LINTS)}）"}
    try:
        return {"ok": True, "message": fn()}
    except LintFailed as e:
        return {"ok": False, "message": str(e)}
    except Exception as e:  # noqa: BLE001 — lint の想定外の失敗も「失敗」として出す
        return {"ok": False, "message": f"{type(e).__name__}: {e}"}
