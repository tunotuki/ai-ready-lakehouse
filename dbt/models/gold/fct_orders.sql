-- fct_orders
-- 注文ファクト。分析の主軸となるテーブル。
-- grain: 1行 = 1注文
--
-- 注意: キャンセル注文も含まれる。売上集計時は is_cancelled = false でフィルタすること
--       （意味層の revenue メトリクスはこのフィルタを内包している）。

select
    o.order_id,
    o.customer_id,
    o.order_date,
    o.created_at,
    o.status,
    o.channel,

    o.subtotal_amount_jpy,
    o.discount_amount_jpy,
    o.shipping_fee_jpy,
    o.total_amount_jpy,

    o.is_cancelled,
    o.is_delivered,
    o.is_fulfilled,
    o.is_pre_migration,

    -- 返品額（返品がなければ 0）
    coalesce(r.return_amount_jpy, 0)                        as returned_amount_jpy,
    (r.return_id is not null)                               as is_returned,

    -- 明細から導出
    coalesce(i.item_count, 0)                               as item_count,
    coalesce(i.distinct_product_count, 0)                   as distinct_product_count

from {{ ref('silver_orders') }} o

left join {{ ref('silver_returns') }} r
    on o.order_id = r.order_id

left join (
    select
        order_id,
        sum(quantity)               as item_count,
        count(distinct product_id)  as distinct_product_count
    from {{ ref('silver_order_items') }}
    group by order_id
) i on o.order_id = i.order_id
