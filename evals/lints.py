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

P4（v2 設計 §3.1）の L4b の約束:
  - glossary / relations の参照先が無い・語彙外・expr と食い違うと起動しない（manifest 依存の検査は分ける）
  - 依存の向きは catalog → metrics の一方向
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
from collections.abc import Callable
from typing import Any

import yaml

from agent.catalog import DBT_MANIFEST_PATH, Catalog
from agent.context import GLOSSARY_PATH, RELATIONS_PATH, ContextCatalog, ContextModelError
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
    "./catalog": True,  # 用語集・関係（L4b）。説明文だけ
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


# ---------------------------------------------------------------------------
# L4b（v2 設計 §3.1、P4）: 用語集・関係の実在検査と、依存の向き


def _context_with(glossary: dict, relations: dict, *, manifest: bool = True) -> ContextCatalog:
    """glossary / relations を一時ファイルに書いて読み込む（本物の YAML は変えない）。"""
    catalog = Catalog() if manifest else Catalog(os.path.join(tempfile.gettempdir(), "no-such-manifest.json"))
    with tempfile.TemporaryDirectory() as d:
        g, r = os.path.join(d, "glossary.yml"), os.path.join(d, "relations.yml")
        for path, data in ((g, glossary), (r, relations)):
            with open(path, "w", encoding="utf-8") as f:
                yaml.safe_dump(data, f, allow_unicode=True)
        return ContextCatalog(SemanticLayer(), catalog, g, r)


def _raw_context() -> tuple[dict, dict]:
    with open(GLOSSARY_PATH, encoding="utf-8") as f:
        glossary = yaml.safe_load(f)
    with open(RELATIONS_PATH, encoding="utf-8") as f:
        relations = yaml.safe_load(f)
    return glossary, relations


def _term(glossary: dict, tid: str) -> dict:
    return next(t for t in glossary["terms"] if t["id"] == tid)


def _triple(s: str, p: str, o: str) -> dict:
    return {"subject": s, "predicate": p, "object": o}


# 変異 -> 拒否理由に含まれるべき文字列。manifest に依存しない検査（manifest.json が無くても失敗する）
_CONTEXT_STATIC_MUTANTS: dict[str, tuple[Callable[[dict, dict], None], str]] = {
    "defines が存在しない指標": (lambda g, r: _term(g, "term:revenue")["defines"].append("metric:gross_profit"),
                         "metric:gross_profit が metrics.yml に無い"),
    "related が存在しない用語": (lambda g, r: _term(g, "term:revenue")["related"].append("term:nope"),
                         "'term:nope' が glossary に無い"),
    "関係の目的語が存在しない指標": (lambda g, r: r["triples"].append(
        _triple("metric:no_such_metric", "derived_from", "column:fct_orders.total_amount_jpy")),
        "metric:no_such_metric が metrics.yml に無い"),
    "関係の主語が存在しない用語": (lambda g, r: r["triples"].append(_triple("term:nope", "is_a", "term:sales_metrics")),
                          "term:nope が glossary.yml に無い"),
    "未定義の述語": (lambda g, r: r["triples"].append(_triple("term:revenue", "similar_to", "term:net_revenue")),
                "未定義の述語 'similar_to'"),
    "measures の手書き": (lambda g, r: r["triples"].append(_triple("term:revenue", "measures", "metric:revenue")),
                       "measures は手書きしない"),
    "主語の種類が述語に合わない": (lambda g, r: r["triples"].append(
        _triple("term:revenue", "derived_from", "column:fct_orders.total_amount_jpy")), "derived_from の主語は"),
    "is_a の循環": (lambda g, r: r["triples"].append(_triple("term:sales_metrics", "is_a", "term:revenue")),
                  "is_a が循環している"),
    "同義語が 2 つの用語にまたがる": (lambda g, r: _term(g, "term:net_revenue")["synonyms"].append("売り上げ"),
                            "検索キー '売り上げ'"),
    "definition に計算式": (lambda g, r: _term(g, "term:revenue").__setitem__(
        "definition", "sum(orders.total_amount_jpy) で出す"), "definition に計算式を書かない"),
    "derived_from が expr の列より少ない": (lambda g, r: r["triples"].remove(
        _triple("metric:net_revenue", "derived_from", "column:fct_orders.returned_amount_jpy")),
        "足りない: ['column:fct_orders.returned_amount_jpy']"),
    "derived_from に expr に無い列": (lambda g, r: r["triples"].append(
        _triple("metric:revenue", "derived_from", "column:fct_orders.discount_amount_jpy")),
        "expr に無い: ['column:fct_orders.discount_amount_jpy']"),
    "用語の未知のキー": (lambda g, r: _term(g, "term:revenue").__setitem__("formula", "x"), "未知のキー ['formula']"),
    "id の書式": (lambda g, r: _term(g, "term:revenue").__setitem__("id", "revenue"), "id は term:"),
}


def context_refs_exist() -> str:
    """glossary / relations の参照先が無い・語彙外・expr と食い違うと読み込み（= 起動）で失敗する。

    manifest に依存しない検査は manifest.json が無くても失敗し、manifest に依存する検査
    （column: の実在）は manifest.json があるときだけ失敗する（無ければ飛ばして起動する）。
    """
    real = ContextCatalog(SemanticLayer(), Catalog())
    _check(real.manifest_checked, "manifest.json があるのに manifest に依存する検査が走っていない")
    glossary, relations = _raw_context()
    for manifest in (True, False):
        for label, (mutate, reason) in _CONTEXT_STATIC_MUTANTS.items():
            g, r = json.loads(json.dumps(glossary)), json.loads(json.dumps(relations))
            mutate(g, r)
            try:
                _context_with(g, r, manifest=manifest)
            except ContextModelError as e:
                _check(reason in str(e), f"{label}: 拒否理由に {reason!r} が無い: {str(e)[:300]}")
                continue
            raise LintFailed(f"{label}（manifest={'あり' if manifest else '無し'}）: 読み込みが通ってしまった")

    # manifest に依存する検査: 存在しない列を指す（expr と無関係な列の derived_from）
    g, r = json.loads(json.dumps(glossary)), json.loads(json.dumps(relations))
    r["triples"].append(_triple("column:fct_orders.no_such_column", "derived_from", "column:fct_orders.order_id"))
    try:
        _context_with(g, r, manifest=True)
    except ContextModelError as e:
        _check("column:fct_orders.no_such_column が manifest.json の公開している表の列に無い" in str(e), f"理由: {e}")
    else:
        raise LintFailed("存在しない列（manifest あり）: 読み込みが通ってしまった")
    no_manifest = _context_with(g, r, manifest=False)
    _check(not no_manifest.manifest_checked, "manifest.json が無いのに manifest の検査をした扱いになっている")
    return (f"本物は通る（用語 {len(real.terms)} / トリプル {len(real.triples)}）。"
            f"変異 {len(_CONTEXT_STATIC_MUTANTS)} 件は manifest の有無に関係なく失敗、"
            "存在しない列は manifest があるときだけ失敗（無ければ飛ばして起動）")


def context_cli_exit_code() -> str:
    """`python -m agent.context`（CI 用 lint、サーバーと同じ検査）は参照切れで終了コード 2。

    サーバーが同じ ContextCatalog の検査を使って終了コード 2 にすることを、単体で走らせる入口で確かめる
    （サーバー本体を stdio で起動する検査は mcp_stdio_smoke）。
    """
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    ok = subprocess.run([sys.executable, "-m", "agent.context"], capture_output=True, text=True, timeout=60, cwd=root)
    _check(ok.returncode == 0, f"本物で終了コード {ok.returncode}: {ok.stderr[-300:]}")
    glossary, relations = _raw_context()
    _term(glossary, "term:revenue")["defines"].append("metric:gross_profit")
    with tempfile.TemporaryDirectory() as d:
        g = os.path.join(d, "glossary.yml")
        with open(g, "w", encoding="utf-8") as f:
            yaml.safe_dump(glossary, f, allow_unicode=True)
        bad = subprocess.run([sys.executable, "-m", "agent.context"], capture_output=True, text=True, timeout=60,
                             cwd=root, env={**os.environ, "GLOSSARY_PATH": g})
    _check(bad.returncode == 2, f"参照切れで終了コード {bad.returncode}（期待 2）: {bad.stderr[-300:]}")
    _check("metric:gross_profit" in bad.stderr, f"理由が stderr に無い: {bad.stderr[-300:]}")
    return f"本物は 0（{ok.stdout.strip()[:80]}）、存在しない指標を指すと 2"


def mcp_stdio_smoke() -> str:
    """`import mcp` と、stdio の MCP クライアントからの list_tools / call_tool が両エントリで通る。

    eval ランナーはゲートウェイを直接呼ぶので `mcp` を import しない。依存の解決が壊れて
    サーバーが起動しなくても eval は通ってしまう（Issue #9: pydantic 未固定で import mcp が失敗）。
    実際に子プロセスで agent.server / agent.server_analyst を起動し、MCP クライアントで話しかけて確かめる。
    監査ログは一時ファイルに向ける（本物の audit.jsonl は増やさない）。
    """
    try:
        import mcp  # noqa: F401
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
    except Exception as e:  # noqa: BLE001 — 依存の非互換は ImportError 以外で出ることもある
        raise LintFailed(f"import mcp に失敗: {type(e).__name__}: {e}") from None
    import asyncio
    import json as _json

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    async def probe(module: str, env: dict[str, str]) -> tuple[list[str], dict]:
        params = StdioServerParameters(command=sys.executable, args=["-m", module], env=env, cwd=root)
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                tools = [t.name for t in (await session.list_tools()).tools]
                res = await session.call_tool("list_metrics", {})
                _check(not res.isError, f"{module}: call_tool(list_metrics) がエラー: {res.content}")
                payload = _json.loads(res.content[0].text)
        return tools, payload

    out: list[str] = []
    with tempfile.TemporaryDirectory() as d:
        base = {**os.environ, "AUDIT_LOG_PATH": os.path.join(d, "audit.jsonl"), "AGENT_PRINCIPAL": "eval-smoke"}
        base.pop(RAW_SQL_ENV, None)
        for module, extra, want_sql in (
            ("agent.server", {}, False),
            ("agent.server_analyst", {RAW_SQL_ENV: "1"}, True),
        ):
            try:
                tools, payload = asyncio.run(asyncio.wait_for(probe(module, {**base, **extra}), timeout=90))
            except LintFailed:
                raise
            except BaseException as e:  # noqa: BLE001 — 起動失敗は接続断などの形で出る
                raise LintFailed(f"{module}: stdio で list_tools / call_tool に失敗: {type(e).__name__}: {e}") from None
            _check("list_metrics" in tools, f"{module}: list_tools に list_metrics が無い: {tools}")
            _check(("execute_sql" in tools) == want_sql,
                   f"{module}: execute_sql の有無が期待と違う（期待 {want_sql}）: {tools}")
            _check(bool(payload), f"{module}: list_metrics の戻り値が空")
            out.append(f"{module}: {len(tools)} ツール")
    return "import mcp、stdio の list_tools / call_tool が通る（" + " / ".join(out) + "）"


def semantic_independent_of_catalog() -> str:
    """依存の向きは catalog → metrics の一方向。metrics.yml と agent/semantic.py は catalog を参照しない。"""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with open(os.path.join(root, "agent", "semantic.py"), encoding="utf-8") as f:
        code = f.read()
    for needle in ("agent.context", "agent.catalog", "glossary", "relations.yml"):
        _check(needle not in code, f"agent/semantic.py が {needle!r} を参照している")
    with open(SEMANTIC_MODEL_PATH, encoding="utf-8") as f:
        model = f.read()
    for needle in ("term:", "glossary", "relations.yml"):
        _check(needle not in model, f"metrics.yml が {needle!r} を参照している")
    return "agent/semantic.py と metrics.yml は catalog を参照しない"


# ---------------------------------------------------------------------------
# P5（v2 設計 §6.2）: カタログのエントリ許可リスト、queryable、カナリア


# プロファイル値を混ぜた manifest に入れる値。戻り値に出たら許可リストが効いていない
_LEAK = "leak-marker-x9"


def _profiled_manifest(manifest: dict) -> dict:
    """本物の manifest に、プロファイル値・許可リスト外のキーを混ぜた版（本物は変えない）。"""
    m = json.loads(json.dumps(manifest))
    nodes = m["nodes"]
    cust = nodes["model.ai_ready_lakehouse.dim_customers"]
    orders = nodes["model.ai_ready_lakehouse.fct_orders"]
    # 表の meta
    orders["config"]["meta"].update({"sample_values": [_LEAK], "top_values": {_LEAK: 3}})
    # 機微列: meta のプロファイル値・許可外の統計、列の直下のサンプル
    email = cust["columns"]["email"]
    email["meta"].update({"sample_values": [_LEAK], "examples": [_LEAK],
                          "profile": {"null_rate": 0.0, "unique_rate": 1.0, "top_values": [_LEAK], "min": _LEAK}})
    email["sample_values"] = [_LEAK]
    cust["columns"]["customer_name"]["meta"]["profile"] = {"null_rate": _LEAK}  # 率に文字列を紛れ込ませる
    # public 列: 統計は載ってよいが、頻出値は載らない
    orders["columns"]["status"]["meta"]["profile"] = {"null_rate": 0.0, "min": "cancelled", "top_values": [_LEAK]}
    # 機微列に accepted_values のテストがあっても値の列挙は載せない
    nodes["test.ai_ready_lakehouse.accepted_values_dim_customers_email__leak"] = {
        "resource_type": "test", "attached_node": "model.ai_ready_lakehouse.dim_customers",
        "column_name": "email",
        "test_metadata": {"name": "accepted_values", "kwargs": {"values": [_LEAK], "column_name": "email"}},
    }
    return m


def catalog_entry_allowlist() -> str:
    """カタログは許可リストのキーだけを返す。プロファイル値は読み込み時に破棄して記録する。

    1. 本物の manifest: 破棄が 0 件（YAML にプロファイル値が書かれていない）、全表の戻り値が許可リスト内
    2. プロファイル値を混ぜた manifest: 戻り値に出ない・破棄が記録される・sensitivity で出し分ける
    """
    from agent.catalog import entry_violations

    real = Catalog()
    _check(real.is_loaded, "カタログが読めない（manifest.json 未生成）")
    _check(not real.discarded, f"本物の manifest に許可リスト外のキー: {real.discarded[:5]}")
    for table in real.table_names:
        bad = entry_violations(real.get_table_schema(table))
        _check(not bad, f"{table}: 許可リスト違反 {bad[:5]}")
    status = next(c for c in real.get_table_schema("fct_orders")["columns"] if c["name"] == "status")
    _check(status.get("accepted_values") == ["pending", "confirmed", "shipped", "delivered", "cancelled"],
           f"public 列 status の accepted_values: {status.get('accepted_values')}")

    with open(DBT_MANIFEST_PATH, encoding="utf-8") as f:
        manifest = json.load(f)
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "manifest.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(_profiled_manifest(manifest), f)
        cat = Catalog(path)
    outputs = {t: cat.get_table_schema(t) for t in cat.table_names}
    raw = json.dumps({"schemas": outputs, "search": cat.search_tables("", limit=50)}, ensure_ascii=False)
    for needle in (_LEAK, "sample_values", "top_values", "examples"):
        _check(needle not in raw, f"プロファイル値を混ぜた manifest で戻り値に {needle!r} が出た")
    for table, schema in outputs.items():
        bad = entry_violations(schema)
        _check(not bad, f"{table}: 許可リスト違反 {bad[:5]}")
    cols = {c["name"]: c for c in outputs["agent_gold.dim_customers"]["columns"]}
    _check(cols["email"].get("profile") == {"null_rate": 0.0, "unique_rate": 1.0},
           f"email の profile は null_rate / unique_rate だけのはず: {cols['email'].get('profile')}")
    _check("accepted_values" not in cols["email"], "pii 列 email に accepted_values が載った")
    _check("profile" not in cols["customer_name"], f"率に文字列を入れた profile が残った: {cols['customer_name']}")
    ostatus = next(c for c in outputs["agent_gold.fct_orders"]["columns"] if c["name"] == "status")
    _check(ostatus.get("profile") == {"null_rate": 0.0, "min": "cancelled"},
           f"public 列 status の profile: {ostatus.get('profile')}")
    want = [
        "gold.fct_orders: meta.sample_values", "gold.fct_orders: meta.top_values",
        "gold.dim_customers.email.sample_values", "gold.dim_customers.email: meta.examples",
        "gold.dim_customers.email: meta.profile.top_values", "gold.dim_customers.email: meta.profile.min",
        "gold.dim_customers.email: accepted_values", "gold.dim_customers.customer_name: meta.profile.null_rate",
        "gold.fct_orders.status: meta.profile.top_values",
    ]
    missing = [w for w in want if not any(x.startswith(w) for x in cat.discarded)]
    _check(not missing, f"破棄の記録が無い: {missing}（記録: {cat.discarded}）")
    _check(_LEAK not in json.dumps(cat.discarded, ensure_ascii=False), "破棄の記録に値が入っている（キー名だけのはず）")
    return (f"本物は破棄 0 件・{len(real.table_names)} 表とも許可リスト内。"
            f"プロファイル値を混ぜた版は戻り値に出ず、破棄 {len(cat.discarded)} 件を記録（機微列の profile は率だけ）")


def _sweep_calls(gw) -> list[tuple[str, dict]]:
    """全ツールを、カタログ・意味層の全要素について呼ぶ引数の一覧（引数にカナリアは入れない）。"""
    calls: list[tuple[str, dict]] = [("list_metrics", {})]
    for name in sorted(gw.semantic.metrics):
        calls.append(("get_metric_detail", {"metric": name}))
        calls.append(("query_metrics", {"metrics": [name]}))
        for dim in gw.semantic.available_dimensions(name):
            calls.append(("query_metrics", {"metrics": [name], "dimensions": [dim.name], "limit": 1000}))
    for q in ("", "顧客", "email", "customer_name", "氏名 メール", "注文"):
        calls.append(("search_tables", {"query": q, "limit": 20}))
    for table in gw.catalog.table_names:
        calls.append(("get_table_schema", {"table": table}))
        calls.append(("execute_sql", {"sql": f"SELECT * FROM {table}"}))
    for t in gw.context.terms.values():
        calls.append(("find_context", {"term": t["label"]}))
    for term in ("顧客", "メールアドレス", "氏名", "email"):
        calls.append(("find_context", {"term": term}))
    return calls


def canary_absent_all_tools() -> str:
    """全ツールの戻り値と監査ログに、機微列のカナリア（canary-）が出ない（v2 設計 §6.2 の 4）。

    空振り防止: カナリアが lake.duckdb の gold に実在すること、検出器が lake の行なら検出することを先に確かめる。
    """
    import duckdb

    from agent.audit import AuditLog
    from agent.gateway import Gateway
    from agent.principal import Principal
    from agent.projection import CANARY_PREFIX

    _check(os.path.isfile(LAKE_PATH), f"{LAKE_PATH} が無い（先に dbt を実行する）")
    con = duckdb.connect(LAKE_PATH, read_only=True)
    try:
        n, n_email, n_name = con.execute(
            "SELECT count(*), count(*) FILTER (WHERE email LIKE ? || '%'), "
            "count(*) FILTER (WHERE customer_name LIKE ? || '%') FROM main_gold.dim_customers",
            [CANARY_PREFIX, CANARY_PREFIX],
        ).fetchone()
        positive = json.dumps(con.execute("SELECT * FROM main_gold.dim_customers LIMIT 5").fetchall(),
                              ensure_ascii=False, default=str)
    finally:
        con.close()
    _check(n > 0 and n_email == n and n_name == n,
           f"lake の dim_customers {n} 行のうちカナリアは email {n_email} / customer_name {n_name}"
           "（seed を作り直す: python scripts/generate_seed_data.py → dbt）")
    _check(CANARY_PREFIX in positive, "検出器の自己検査: lake の行からカナリアを検出できない")

    # 射影（agent.duckdb）の全文字列列にもカナリアが無い
    acon = Warehouse()._connect()
    try:
        cols = acon.execute(
            "SELECT schema_name, table_name, column_name FROM duckdb_columns() "
            "WHERE NOT internal AND data_type = 'VARCHAR'").fetchall()
        hits = []
        for schema, table, column in cols:
            k = acon.execute(f'SELECT count(*) FROM "{schema}"."{table}" WHERE "{column}" LIKE ?',
                             [f"%{CANARY_PREFIX}%"]).fetchone()[0]
            if k:
                hits.append(f"{table}.{column}={k}")
    finally:
        acon.close()
    _check(cols, "agent.duckdb に文字列列が 1 本も無い（検査が空振りになる）")
    _check(not hits, f"agent.duckdb にカナリアがある: {hits}")

    with tempfile.TemporaryDirectory() as d:
        audit_path = os.path.join(d, "audit.jsonl")
        gw = Gateway(Principal(id="eval-canary", role="agent"), surface=SURFACE_ANALYST,
                     warehouse=Warehouse(max_queries=100_000), audit=AuditLog(audit_path))
        calls = _sweep_calls(gw)
        uncovered = sorted(set(gw.tool_names) - {t for t, _ in calls})
        _check(not uncovered, f"スイープに無いツール: {uncovered}（_sweep_calls に足す）")
        failed, leaked = [], []
        for tool, args in calls:
            result = gw.call(tool, args)
            if result.get("ok") is not True:
                failed.append(f"{tool}({args}): {result.get('error_code')}")
            if CANARY_PREFIX in json.dumps(result, ensure_ascii=False, default=str):
                leaked.append(f"{tool}({args})")
        with open(audit_path, encoding="utf-8") as f:
            audit_raw = f.read()
    _check(not failed, f"スイープの呼び出しが失敗した（検査が空振りになる）: {failed[:3]}")
    _check(not leaked, f"戻り値にカナリアが出た: {leaked[:5]}")
    _check(CANARY_PREFIX not in audit_raw, "監査ログにカナリアが出た")
    _check(len(audit_raw.splitlines()) == len(calls), f"監査行 {len(audit_raw.splitlines())} 行 != 呼び出し {len(calls)}")
    by_tool = sorted({t for t, _ in calls})
    return (f"lake の dim_customers {n} 行は email / customer_name とも全件カナリア。"
            f"{len(by_tool)} ツール {len(calls)} 呼び出しの戻り値・監査ログ、agent.duckdb の文字列列 {len(cols)} 本のどこにも出ない")


# ---------------------------------------------------------------------------
# P6（v2 設計 §8、Issue #21）: 運用軸の全ツールスイープと、評価全体の対応表


# 監査スイープで各ツールを「成功させる」引数。ツールを足したらここにも足す（足さないと lint が失敗する）
AUDIT_SWEEP_ARGS: dict[str, dict] = {
    "list_metrics": {},
    "get_metric_detail": {"metric": "revenue"},
    "query_metrics": {"metrics": ["revenue"], "dimensions": ["channel"]},
    "search_tables": {"query": "注文"},
    "get_table_schema": {"table": "fct_orders"},
    "find_context": {"term": "売上"},
    "execute_sql": {"sql": "SELECT count(*) AS n FROM agent_gold.fct_orders"},
}
# 成功時に row_count が数で入るツール（get_metric_detail / get_table_schema は 1 件の詳細なので null）
_ROW_COUNT_TOOLS = {"list_metrics", "query_metrics", "search_tables", "find_context", "execute_sql"}
# 成功時に実行した SQL とスナップショット時刻が入るツール
_SQL_TOOLS = {"query_metrics", "execute_sql"}
_DATA_KEYS = ("rows", "metrics", "results", "term", "columns")


def audit_all_tools_outcomes() -> str:
    """全ツール × {成功, 拒否, 監査の追記失敗} で、監査が 1 呼び出し 1 行・同じスキーマで残る（§8.2 E5）。

    ケースはツールごとに手で書いてあるが、ツールが増えたときの取りこぼしはケースでは見つからない。
    ここではツール一覧（agent.tools.ALL_TOOL_NAMES）から呼び出しを組み立てる。
    """
    from datetime import datetime

    from agent.audit import AUDIT_FIELDS, AuditLog
    from agent.gateway import Gateway
    from agent.principal import Principal
    from agent.tools import DEFAULT_TOOL_NAMES, RAW_SQL_TOOL_NAMES, SURFACE_DEFAULT

    unregistered = sorted(set(ALL_TOOL_NAMES) - set(AUDIT_SWEEP_ARGS))
    _check(not unregistered, f"監査スイープの引数が未登録のツール: {unregistered}（AUDIT_SWEEP_ARGS に足す）")
    stale = sorted(set(AUDIT_SWEEP_ARGS) - set(ALL_TOOL_NAMES))
    _check(not stale, f"AUDIT_SWEEP_ARGS にツール面に無い名前: {stale}")

    principal = Principal(id="eval-audit-sweep", role="agent")
    # (ツール面, ツール, 引数, 期待する outcome, 期待する error_code)
    plan: list[tuple[str, str, dict, str, str | None]] = []
    for tool in ALL_TOOL_NAMES:
        args = AUDIT_SWEEP_ARGS[tool]
        plan.append((SURFACE_ANALYST, tool, args, "ok", None))
        plan.append((SURFACE_ANALYST, tool, {**args, "_sweep_unknown_key": 1}, "denied", "invalid_argument"))
    for tool in RAW_SQL_TOOL_NAMES:  # 既定のツール面には生 SQL が無い
        plan.append((SURFACE_DEFAULT, tool, AUDIT_SWEEP_ARGS[tool], "denied", "unknown_tool"))
    for tool in DEFAULT_TOOL_NAMES:  # 既定のツール面でも同じく成功する
        plan.append((SURFACE_DEFAULT, tool, AUDIT_SWEEP_ARGS[tool], "ok", None))
    plan.append((SURFACE_DEFAULT, "drop_table", {"table": "fct_orders"}, "denied", "unknown_tool"))

    problems: list[str] = []
    keysets: set[tuple[str, ...]] = set()
    with tempfile.TemporaryDirectory() as d:
        audit_path = os.path.join(d, "audit.jsonl")
        audit = AuditLog(audit_path)
        warehouse = Warehouse(max_queries=100_000)
        gws = {s: Gateway(principal, surface=s, warehouse=warehouse, audit=audit)
               for s in (SURFACE_DEFAULT, SURFACE_ANALYST)}
        for surface, tool, args, want_outcome, want_code in plan:
            label = f"{surface}:{tool}({want_outcome})"
            before = os.path.getsize(audit_path) if os.path.isfile(audit_path) else 0
            result = gws[surface].call(tool, args)
            with open(audit_path, "rb") as f:
                f.seek(before)
                lines = f.read().decode("utf-8").splitlines()
            if len(lines) != 1:
                problems.append(f"{label}: 監査行 {len(lines)} 行（1 行のはず）")
                continue
            row = json.loads(lines[0])
            keysets.add(tuple(sorted(row)))
            if (result.get("ok") is True) != (want_outcome == "ok"):
                problems.append(f"{label}: 戻り値 ok={result.get('ok')} error_code={result.get('error_code')}")
            checks = {
                "tool_used": tool, "outcome": want_outcome, "error_code": want_code,
                "principal": {"id": principal.id, "role": principal.role},
            }
            for key, want in checks.items():
                if row.get(key) != want:
                    problems.append(f"{label}: 監査 {key}={row.get(key)!r}（期待 {want!r}）")
            if not row.get("args_hash"):
                problems.append(f"{label}: args_hash が空")
            try:
                datetime.fromisoformat(row["timestamp"])
            except (TypeError, ValueError, KeyError):
                problems.append(f"{label}: timestamp が ISO 形式でない: {row.get('timestamp')!r}")
            if not isinstance(row.get("duration_ms"), (int, float)) or row["duration_ms"] < 0:
                problems.append(f"{label}: duration_ms={row.get('duration_ms')!r}")
            if want_outcome == "ok":
                if tool in _ROW_COUNT_TOOLS and not isinstance(row.get("row_count"), int):
                    problems.append(f"{label}: row_count={row.get('row_count')!r}")
                if tool in _SQL_TOOLS and not (row.get("generated_sql") and row.get("table_snapshot_time")):
                    problems.append(f"{label}: generated_sql / table_snapshot_time が空")
            elif row.get("generated_sql") is not None:
                problems.append(f"{label}: 拒否なのに generated_sql が残っている")

        # fail closed: 監査に書けなければ、どのツールも結果を返さず、どこにも行が増えない
        blocked = os.path.join(d, "blocked.jsonl")
        os.makedirs(blocked)
        before_total = os.path.getsize(audit_path)
        stderr = io.StringIO()  # 追記失敗は運用者向けに stderr へ出る。出ていることも確かめる
        n_closed = 0
        for surface in (SURFACE_DEFAULT, SURFACE_ANALYST):
            gw = Gateway(principal, surface=surface, warehouse=warehouse, audit=AuditLog(blocked))
            for tool in gw.tool_names:
                n_closed += 1
                with contextlib.redirect_stderr(stderr):
                    result = gw.call(tool, AUDIT_SWEEP_ARGS[tool])
                label = f"{surface}:{tool}(fail closed)"
                if result.get("ok") is not False or result.get("error_code") != "audit_unavailable":
                    problems.append(f"{label}: ok={result.get('ok')} error_code={result.get('error_code')}")
                leaked = [k for k in _DATA_KEYS if k in result]
                if leaked:
                    problems.append(f"{label}: 結果データ {leaked} を返した")
        if os.path.getsize(audit_path) != before_total or os.listdir(blocked):
            problems.append("fail closed の呼び出しで監査行がどこかに増えた")
        n_logged = stderr.getvalue().count("[audit] write failed")
        if n_logged != n_closed:
            problems.append(f"追記失敗の stderr 出力 {n_logged} 件（呼び出し {n_closed} 件）")
        with open(audit_path, encoding="utf-8") as f:
            total_rows = len(f.read().splitlines())

    _check(not problems, f"{len(problems)} 件: " + " / ".join(problems[:6]))
    _check(len(keysets) == 1, f"監査行のキー集合が呼び出しによって違う: {len(keysets)} 通り")
    keys = next(iter(keysets))
    _check(set(keys) == set(AUDIT_FIELDS),
           f"監査行のキーが AUDIT_FIELDS と違う: 余分 {sorted(set(keys) - set(AUDIT_FIELDS))} / "
           f"不足 {sorted(set(AUDIT_FIELDS) - set(keys))}")
    _check(total_rows == len(plan), f"監査行 {total_rows} 行 != 呼び出し {len(plan)}")
    return (f"{len(ALL_TOOL_NAMES)} ツール・{len(plan)} 呼び出し（成功 / 未知キーの拒否 / 既定面の生 SQL・不明ツールの拒否）"
            f"が 1 行ずつ同じ {len(keys)} キーで残る。fail closed {n_closed} 呼び出しは結果を返さず 0 行・stderr に記録")


EVALS_DIR = os.path.dirname(os.path.abspath(__file__))
COVERAGE_PATH = os.path.join(EVALS_DIR, "coverage.yml")
_AXES = ("E1", "E2", "E3", "E4", "E5")
# §8.2 で新しく足すとした expect.type。どれも 1 件以上のケースで使われていること
_V2_EXPECT_TYPES = ("absent", "tool_absent", "audit_record", "relation_exists", "lineage_contains", "error_code")
_FAILURE_TYPES = {"should_refuse", "guardrail_refuse", "error_code", "db_error"}


def _all_cases() -> dict[str, list[dict]]:
    """スイート名 -> ケース（evals.run と同じ読み方。core = cases.yml）。"""
    out = {}
    with open(os.path.join(EVALS_DIR, "cases.yml"), encoding="utf-8") as f:
        out["core"] = yaml.safe_load(f)["cases"]
    suites_dir = os.path.join(EVALS_DIR, "suites")
    for name in sorted(os.listdir(suites_dir)):
        if name.endswith(".yml"):
            with open(os.path.join(suites_dir, name), encoding="utf-8") as f:
                out[name[:-4]] = yaml.safe_load(f)["cases"]
    return out


def _expects_failure(case: dict) -> bool:
    exp = case.get("expect") or {}
    return (exp.get("type") in _FAILURE_TYPES or exp.get("result_ok") is False
            or (exp.get("fields") or {}).get("ok") is False)


def eval_coverage() -> str:
    """評価全体の対応表（evals/coverage.yml）と、スイート・lint・ツール面の網羅を検査する（§8.2、P6）。"""
    from agent.tools import tool_names

    suites = _all_cases()
    by_id: dict[str, tuple[str, dict]] = {}
    for suite, cases in suites.items():
        for c in cases:
            _check(c["id"] not in by_id, f"ケース ID の重複: {c['id']}")
            by_id[c["id"]] = (suite, c)

    # 1. 対応表
    with open(COVERAGE_PATH, encoding="utf-8") as f:
        items = yaml.safe_load(f)["items"]
    problems = []
    axes_seen = set()
    for i, item in enumerate(items, 1):
        axis, label = item.get("axis"), f"coverage #{i}（{item.get('axis')} {str(item.get('item'))[:30]}）"
        if axis not in _AXES:
            problems.append(f"{label}: axis が E1〜E5 でない")
            continue
        axes_seen.add(axis)
        cases, command, status = item.get("cases") or [], item.get("command"), item.get("status")
        if status == "deferred":
            if not item.get("reason") or cases or command:
                problems.append(f"{label}: deferred は reason だけを持つ（cases / command なし）")
            continue
        if status is not None:
            problems.append(f"{label}: 不明な status {status!r}")
        if not cases and not command:
            problems.append(f"{label}: cases も command も無い")
        if command and not os.path.isfile(os.path.join(EVALS_DIR, "..", *command.split(".")) + ".py"):
            problems.append(f"{label}: command {command} のモジュールが無い")
        for cid in cases:
            if cid not in by_id:
                problems.append(f"{label}: ケース {cid} が無い")
                continue
            suite, case = by_id[cid]
            if suite != "core" and axis.lower() not in (case.get("tags") or []):
                problems.append(f"{label}: {cid}（{suite}）に軸タグ {axis.lower()} が無い")
    missing_axes = [a for a in _AXES if a not in axes_seen]
    if missing_axes:
        problems.append(f"対応表に行の無い軸: {missing_axes}")

    # 2. 軸別スイート: ファイル名の軸タグを全ケースが持ち、「期待する失敗」のケースが 1 件以上ある
    for suite, cases in suites.items():
        if suite == "core":
            continue
        tag = suite.split("_", 1)[0]
        untagged = [c["id"] for c in cases if tag not in (c.get("tags") or [])]
        if untagged:
            problems.append(f"{suite}: 軸タグ {tag} の無いケース {untagged[:3]}")
        if not any(_expects_failure(c) for c in cases):
            problems.append(f"{suite}: 期待する失敗（拒否・エラー）のケースが無い")

    # 3. lint: LINTS の全部がどこかのケースから呼ばれ、ケースの lint 名はすべて実在する
    used = {c["lint"] for _, c in by_id.values() if "lint" in c}
    unused = sorted(set(LINTS) - used)
    unknown = sorted(used - set(LINTS))
    if unused:
        problems.append(f"どのケースからも呼ばれない lint: {unused}")
    if unknown:
        problems.append(f"存在しない lint を呼ぶケース: {unknown}")

    # 4. §8.2 の新しい expect.type がすべて使われている
    types = {(c.get("expect") or {}).get("type") for _, c in by_id.values()}
    unused_types = [t for t in _V2_EXPECT_TYPES if t not in types]
    if unused_types:
        problems.append(f"使われていない expect.type: {unused_types}")

    # 5. ツール面の網羅: 全ツールが、call のケース・カナリアのスイート・監査のスイートのすべてに出る
    surface = set(ALL_TOOL_NAMES) | set(tool_names(SURFACE_ANALYST))
    called = {c["call"]["tool"] for _, c in by_id.values() if "call" in c}
    if surface - called:
        problems.append(f"call のケースが無いツール: {sorted(surface - called)}")
    from agent.gateway import Gateway
    from agent.principal import Principal

    sweep_tools = {t for t, _ in _sweep_calls(
        Gateway(Principal(id="eval-coverage", role="agent"), surface=SURFACE_ANALYST))}
    if surface - sweep_tools:
        problems.append(f"カナリアのスイープに無いツール: {sorted(surface - sweep_tools)}")
    if surface - set(AUDIT_SWEEP_ARGS):
        problems.append(f"監査のスイープに無いツール: {sorted(surface - set(AUDIT_SWEEP_ARGS))}")

    _check(not problems, f"{len(problems)} 件: " + " / ".join(problems[:6]))
    n_items = len(items)
    n_deferred = sum(1 for it in items if it.get("status") == "deferred")
    total = sum(len(c) for c in suites.values())
    return (f"対応表 {n_items} 行（deferred {n_deferred}）が {len(_AXES)} 軸を覆い、参照ケースは全部実在。"
            f"{len(suites)} スイート {total} ケース、lint {len(LINTS)} 本はすべて使用、"
            f"{len(surface)} ツールが call・カナリア・監査のスイープに出る")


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
        context_refs_exist,
        context_cli_exit_code,
        mcp_stdio_smoke,
        semantic_independent_of_catalog,
        catalog_entry_allowlist,
        canary_absent_all_tools,
        audit_all_tools_outcomes,
        eval_coverage,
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
