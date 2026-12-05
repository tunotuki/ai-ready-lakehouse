-- L5 射影: fct_orders の sensitivity=public の列だけ（agent.duckdb / agent_gold.fct_orders）
-- 列の選択は _gold__models.yml の meta.sensitivity から agent_projection マクロが生成する。手で列を足さない。
{{ config(alias='fct_orders') }}

{{ agent_projection('fct_orders') }}
