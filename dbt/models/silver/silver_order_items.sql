-- silver_order_items
-- 注文明細のクレンジング。テスト注文に属する明細を除外する。
-- grain: 1行 = 1注文の1商品

select
    oi.order_item_id,
    oi.order_id,
    oi.product_id,
    oi.quantity,
    oi.unit_price_jpy,
    oi.line_amount_jpy,
    oi._loaded_at
from {{ ref('bronze_order_items') }} oi
inner join {{ ref('silver_orders') }} o
    on oi.order_id = o.order_id
