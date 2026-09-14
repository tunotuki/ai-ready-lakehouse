-- silver_returns
-- 返品のクレンジング。テスト注文に属する返品を除外する。
-- grain: 1行 = 1返品

select
    r.return_id,
    r.order_id,
    r.return_date,
    r.return_amount_jpy,
    r.reason,
    r._loaded_at
from {{ ref('bronze_returns') }} r
inner join {{ ref('silver_orders') }} o
    on r.order_id = o.order_id
