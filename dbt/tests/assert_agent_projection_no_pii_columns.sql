-- 機微列（customer_name / email）が agent.duckdb のどこにも無いこと（v2 設計 §4.2 の 3）。
-- 列名の一覧は var('agent_projection_denylist')（dbt_project.yml）。sensitivity のラベルとは
-- 独立に持つので、ラベルを誤って public にしても止まる（生成時は agent_projection マクロが止め、
-- ここは出来上がった agent.duckdb を検査する）。
-- ref は解析時に静的に書いておく必要がある（execute=False の間は graph から列挙できないため）。
-- depends_on: {{ ref('agent_dim_customers') }}
-- depends_on: {{ ref('agent_dim_products') }}
-- depends_on: {{ ref('agent_fct_order_items') }}
-- depends_on: {{ ref('agent_fct_orders') }}
{%- set agent = l5_models_in('agent') %}
{%- set agent_db = agent[0].database if agent | length > 0 else 'agent' %}

select table_schema, table_name, column_name
from information_schema.columns
where table_catalog = {{ l5_lit(agent_db) }}
  and (
        lower(column_name) in {{ l5_in_list(var('agent_projection_denylist') | map('lower') | list) }}
     or lower(column_name) like '%email%'
  )
