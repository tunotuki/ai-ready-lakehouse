{#-
  L5: エージェント向け射影の生成（v2 設計 §4.2）

  gold の列に付けた `config.meta.sensitivity`（public / restricted / pii）から、
  `public` の列だけを選ぶ SELECT を機械的に組み立てる。

  - 未指定・不明な値は `restricted` として扱う（安全側。指定漏れで漏れない）
  - YAML に書かれていない列（SQL にだけある列）は選ばない。同じく安全側
  - var('agent_projection_denylist') の列は、ラベルに関わらず選ぼうとした時点で失敗させる。
    dbt build はテストより先に射影を書くので、テストで気づくだけでは機微列が
    agent.duckdb に一度書かれてしまう。生成時に止めれば、射影は前回の版のまま残る
  - ラベルを付けただけで安全と見なさない。強制の実体は「機微列を持たない別ファイル
    （agent.duckdb）だけをエージェントのプロセスに渡す」こと。このマクロはその生成器
-#}

{% macro sensitivity_levels() -%}
    {{ return(['public', 'restricted', 'pii']) }}
{%- endmacro %}


{#- gold モデル名 -> {列名: sensitivity}。YAML に書かれた列だけ。未指定・不明は restricted -#}
{% macro gold_column_sensitivity(model_name) -%}
    {%- set out = {} -%}
    {%- if execute -%}
        {%- for node in graph.nodes.values() -%}
            {%- if node.resource_type == 'model' and node.name == model_name and node.package_name == project_name -%}
                {%- for col in node.columns.values() -%}
                    {%- set meta = col.meta or {} -%}
                    {%- set level = meta.get('sensitivity') -%}
                    {%- if level not in sensitivity_levels() -%}
                        {%- set level = 'restricted' -%}
                    {%- endif -%}
                    {%- do out.update({col.name: level}) -%}
                {%- endfor -%}
            {%- endif -%}
        {%- endfor -%}
    {%- endif -%}
    {{ return(out) }}
{%- endmacro %}


{% macro agent_public_columns(model_name) -%}
    {%- set cols = [] -%}
    {%- for name, level in gold_column_sensitivity(model_name).items() -%}
        {%- if level == 'public' -%}
            {%- do cols.append(name) -%}
        {%- endif -%}
    {%- endfor -%}
    {{ return(cols) }}
{%- endmacro %}


{#- 射影モデルの本体。例: {{ agent_projection('dim_customers') }} -#}
{% macro agent_projection(gold_model) -%}
    {%- set cols = agent_public_columns(gold_model) -%}
    {%- set denied = var('agent_projection_denylist', []) | map('lower') | list -%}
    {%- for col in cols -%}
        {%- if execute and (col | lower in denied or 'email' in col | lower) -%}
            {{ exceptions.raise_compiler_error(
                "agent_projection: '" ~ gold_model ~ "." ~ col ~ "' は射影禁止の列です"
                ~ "（agent_projection_denylist）。sensitivity=public の付け間違いではないか確認してください。") }}
        {%- endif -%}
    {%- endfor -%}
    {%- if execute and cols | length == 0 -%}
        {{ exceptions.raise_compiler_error(
            "agent_projection: '" ~ gold_model ~ "' に sensitivity=public の列がありません"
            ~ "（_gold__models.yml の meta.sensitivity を確認してください）") }}
    {%- endif -%}
select
{%- for col in cols %}
    {{ adapter.quote(col) }}{{ ',' if not loop.last }}
{%- endfor %}
from {{ ref(gold_model) }}
{%- endmacro %}
