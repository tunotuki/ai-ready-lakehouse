{#- L5 の dbt test（dbt/tests/assert_*）で使う補助マクロ -#}

{#- このプロジェクトの、指定した層（fqn の 2 番目 = models/ 直下のディレクトリ）のモデルノード -#}
{% macro l5_models_in(layer) -%}
    {%- set out = [] -%}
    {%- if execute -%}
        {%- for node in graph.nodes.values() -%}
            {%- if node.resource_type == 'model' and node.package_name == project_name and node.fqn | length > 2 and node.fqn[1] == layer -%}
                {%- do out.append(node) -%}
            {%- endif -%}
        {%- endfor -%}
    {%- endif -%}
    {{ return(out | sort(attribute='name')) }}
{%- endmacro %}


{#- SQL の文字列リテラル -#}
{% macro l5_lit(value) -%}
    '{{ (value | string).replace("'", "''") }}'
{%- endmacro %}


{#- 文字列の IN リスト。空なら必ず偽になる値を入れる -#}
{% macro l5_in_list(values) -%}
    {%- if values | length == 0 -%}
        (null)
    {%- else -%}
        ({%- for v in values -%}{{ l5_lit(v) }}{{ ', ' if not loop.last }}{%- endfor -%})
    {%- endif -%}
{%- endmacro %}
