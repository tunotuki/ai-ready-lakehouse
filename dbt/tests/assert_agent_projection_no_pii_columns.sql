-- 機微列（customer_name / email）が agent.duckdb のどこにも無いこと（v2 設計 §4.2 の 3）。
-- 列名を固定で持つ。sensitivity のラベルを誤って public にしても、ここで止まる。
-- 機微列を増やしたら、この一覧にも足すこと。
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
        lower(column_name) in ('customer_name', 'email')
     or lower(column_name) like '%email%'
  )
