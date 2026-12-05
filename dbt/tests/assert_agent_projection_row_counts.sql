-- 射影は列を落とすだけで、行は落とさない・増やさないこと。gold と agent_gold の行数を比べる。
-- ref は解析時に静的に書いておく必要がある（execute=False の間は graph から列挙できないため）。
-- depends_on: {{ ref('dim_customers') }}
-- depends_on: {{ ref('dim_products') }}
-- depends_on: {{ ref('fct_order_items') }}
-- depends_on: {{ ref('fct_orders') }}
-- depends_on: {{ ref('agent_dim_customers') }}
-- depends_on: {{ ref('agent_dim_products') }}
-- depends_on: {{ ref('agent_fct_order_items') }}
-- depends_on: {{ ref('agent_fct_orders') }}
{%- set gold = l5_models_in('gold') %}
{%- set agent = l5_models_in('agent') %}
{%- set pairs = [] %}
{%- for a in agent %}
    {%- for g in gold %}
        {%- if g.alias == a.alias %}{% do pairs.append([g.name, a.name]) %}{% endif %}
    {%- endfor %}
{%- endfor %}

select null::varchar as table_name, null::bigint as gold_rows, null::bigint as agent_rows
where false
{%- for g, a in pairs %}
union all
select {{ l5_lit(g) }}, (select count(*) from {{ ref(g) }}), (select count(*) from {{ ref(a) }})
where (select count(*) from {{ ref(g) }}) <> (select count(*) from {{ ref(a) }})
{%- endfor %}
