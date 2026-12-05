-- L5 射影: dim_products の sensitivity=public の列だけ（agent.duckdb / agent_gold.dim_products）
-- 列の選択は _gold__models.yml の meta.sensitivity から agent_projection マクロが生成する。手で列を足さない。
{{ config(alias='dim_products') }}

{{ agent_projection('dim_products') }}
