-- dim_products
-- 商品ディメンション。
-- grain: 1行 = 1商品

select
    product_id,
    product_name,
    category,
    unit_price_jpy,
    is_discontinued
from {{ ref('silver_products') }}
