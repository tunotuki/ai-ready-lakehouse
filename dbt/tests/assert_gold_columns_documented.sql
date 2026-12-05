-- gold の全表・全列に description と sensitivity（public / restricted / pii）があること。
-- 実テーブルにあって YAML に無い列も失敗にする（射影には載らないが、指定漏れに気づけるように）。
-- v2 設計 §8 E1「gold の全表・全列に description と sensitivity がある」。
-- 1 行でも返れば失敗。
-- ref は解析時に静的に書いておく必要がある（execute=False の間は graph から列挙できないため）。
-- depends_on: {{ ref('dim_customers') }}
-- depends_on: {{ ref('dim_products') }}
-- depends_on: {{ ref('fct_order_items') }}
-- depends_on: {{ ref('fct_orders') }}
{%- set gold = l5_models_in('gold') %}
{%- set problems = [] %}
{%- set documented = [] %}
{%- for node in gold %}
    {%- if not (node.description or '') | trim %}
        {%- do problems.append([node.name, '', 'table description missing']) %}
    {%- endif %}
    {%- for col in node.columns.values() %}
        {%- do documented.append(node.name ~ '.' ~ col.name) %}
        {%- if not (col.description or '') | trim %}
            {%- do problems.append([node.name, col.name, 'column description missing']) %}
        {%- endif %}
        {%- if (col.meta or {}).get('sensitivity') not in sensitivity_levels() %}
            {%- do problems.append([node.name, col.name, 'sensitivity missing or invalid']) %}
        {%- endif %}
    {%- endfor %}
{%- endfor %}

with yaml_problems as (
    select null::varchar as table_name, null::varchar as column_name, null::varchar as problem
    where false
{%- for p in problems %}
    union all select {{ l5_lit(p[0]) }}, {{ l5_lit(p[1]) }}, {{ l5_lit(p[2]) }}
{%- endfor %}
),

actual_columns as (
{%- if gold | length > 0 %}
    select table_name, column_name
    from information_schema.columns
    where table_catalog = {{ l5_lit(gold[0].database) }}
      and table_schema = {{ l5_lit(gold[0].schema) }}
      and table_name in {{ l5_in_list(gold | map(attribute='alias') | list) }}
{%- else %}
    select null::varchar as table_name, null::varchar as column_name where false
{%- endif %}
)

select table_name, column_name, problem from yaml_problems
union all
select table_name, column_name, 'column exists in table but not in _gold__models.yml'
from actual_columns
where table_name || '.' || column_name not in {{ l5_in_list(documented) }}
