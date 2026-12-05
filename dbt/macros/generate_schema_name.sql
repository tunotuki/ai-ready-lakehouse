{#-
  スキーマ名の決め方（dbt 既定の上書き）

  既定（dbt-core の default__generate_schema_name）は `<target.schema>_<custom>` を返すので、
  gold は `main_gold` になる。既存の名前は変えない。

  `agent_` で始まるカスタムスキーマだけは接頭辞を付けずにそのまま使う。
  エージェント向けの射影は `agent.duckdb` の `agent_gold` スキーマに置く（v2 設計 §4.2）。
-#}
{% macro generate_schema_name(custom_schema_name, node) -%}
    {%- if custom_schema_name is not none and (custom_schema_name | trim).startswith('agent_') -%}
        {{ custom_schema_name | trim }}
    {%- else -%}
        {{ default__generate_schema_name(custom_schema_name, node) }}
    {%- endif -%}
{%- endmacro %}
