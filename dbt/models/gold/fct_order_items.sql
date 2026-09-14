-- fct_order_items
-- 注文明細ファクト。商品単位の分析に使う。
-- grain: 1行 = 1注文の1商品
--
-- 注意: fct_orders と結合して集計すると金額が重複する。
--       注文単位の金額は fct_orders、商品単位は fct_order_items を使い分けること。

select
    i.order_item_id,
    i.order_id,
    i.product_id,
    o.customer_id,
    o.order_date,
    o.is_cancelled,
    i.quantity,
    i.unit_price_jpy,
    i.line_amount_jpy
from {{ ref('silver_order_items') }} i
inner join {{ ref('silver_orders') }} o
    on i.order_id = o.order_id
