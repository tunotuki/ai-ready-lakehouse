-- L5 射影: dim_customers の sensitivity=public の列だけ（agent.duckdb / agent_gold.dim_customers）
-- 列の選択は _gold__models.yml の meta.sensitivity から agent_projection マクロが生成する。手で列を足さない。
{{ config(alias='dim_customers') }}

{{ agent_projection('dim_customers') }}
