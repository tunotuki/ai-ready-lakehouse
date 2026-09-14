-- dim_customers
-- 顧客ディメンション。注文実績のサマリを含む。
-- grain: 1行 = 1顧客

select
    c.customer_id,
    c.customer_name,
    c.email,
    c.prefecture,
    c.signup_date,
    c.is_active,
    c.deleted_at,

    -- 注文実績（キャンセル除く）
    coalesce(o.order_count, 0)          as lifetime_order_count,
    coalesce(o.total_spent_jpy, 0)      as lifetime_spent_jpy,
    o.first_order_date,
    o.last_order_date

from {{ ref('silver_customers') }} c
left join (
    select
        customer_id,
        count(*)                    as order_count,
        sum(total_amount_jpy)       as total_spent_jpy,
        min(order_date)             as first_order_date,
        max(order_date)             as last_order_date
    from {{ ref('silver_orders') }}
    where is_cancelled = false
    group by customer_id
) o on c.customer_id = o.customer_id
