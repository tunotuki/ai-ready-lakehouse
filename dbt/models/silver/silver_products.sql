-- silver_products
-- 商品マスタのクレンジング。
-- grain: 1行 = 1商品

select
    product_id,
    product_name,
    category,
    unit_price_jpy,
    (is_discontinued = 'true')  as is_discontinued,
    _loaded_at
from {{ ref('bronze_products') }}
