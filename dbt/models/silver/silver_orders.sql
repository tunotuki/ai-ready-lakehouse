-- silver_orders
-- 注文のクレンジング。テスト注文を除外し、ステータスを真偽値に展開する。
-- キャンセル注文はここでは除外しない（gold / 意味層のフィルタで扱う）。
-- grain: 1行 = 1注文

select
    order_id,
    customer_id,
    order_date,
    cast(created_at as timestamp)                       as created_at,
    status,
    channel,
    subtotal_amount_jpy,
    discount_amount_jpy,
    shipping_fee_jpy,
    total_amount_jpy,

    -- ステータス派生フラグ（LLMが status 文字列を推測しなくて済むように明示）
    (status = 'cancelled')                              as is_cancelled,
    (status = 'delivered')                              as is_delivered,
    (status in ('confirmed', 'shipped', 'delivered'))   as is_fulfilled,

    -- 既知の落とし穴を列として明示: 旧システム移行分は値引きが記録されていない
    (order_date < date '2024-03-01')                    as is_pre_migration,

    _loaded_at
from {{ ref('bronze_orders') }}
where is_test_order = 'false'
