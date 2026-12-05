-- agent.duckdb の中身が「gold の sensitivity=public の列だけ」と一致すること（v2 設計 §4.2 の 3）。
--   - agent_gold 以外のスキーマ、gold に無い表、public でない列があれば失敗
--   - public の列が射影から欠けていても失敗（YAML と射影のずれ）
-- 許可リストは agent_projection マクロと同じ gold_column_sensitivity から作る。
-- 生成器と独立した検査は assert_agent_projection_no_pii_columns.sql（列名の固定リスト）。
-- ref は解析時に静的に書いておく必要がある（execute=False の間は graph から列挙できないため）。
-- depends_on: {{ ref('agent_dim_customers') }}
-- depends_on: {{ ref('agent_dim_products') }}
-- depends_on: {{ ref('agent_fct_order_items') }}
-- depends_on: {{ ref('agent_fct_orders') }}
{%- set gold = l5_models_in('gold') %}
{%- set agent = l5_models_in('agent') %}
{%- set allowed = [] %}
{%- for node in gold %}
    {%- for col in agent_public_columns(node.name) %}
        {%- do allowed.append(node.alias ~ '.' ~ col) %}
    {%- endfor %}
{%- endfor %}
{%- set agent_db = agent[0].database if agent | length > 0 else 'agent' %}

with actual as (
    select table_schema, table_name, column_name
    from information_schema.columns
    where table_catalog = {{ l5_lit(agent_db) }}
),

expected as (
    select null::varchar as qualified where false
{%- for a in allowed %}
    union all select {{ l5_lit(a) }}
{%- endfor %}
)

select table_schema, table_name, column_name, 'not a public gold column' as problem
from actual
where table_schema <> 'agent_gold'
   or table_name || '.' || column_name not in (select qualified from expected)

union all

select 'agent_gold', split_part(qualified, '.', 1), split_part(qualified, '.', 2), 'public column missing from projection'
from expected
where qualified not in (
    select table_name || '.' || column_name from actual where table_schema = 'agent_gold'
)
