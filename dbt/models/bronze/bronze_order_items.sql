-- bronze: raw_order_items の忠実な写し。型変換と取り込み時刻の付与のみ。
-- ビジネスロジック・フィルタ・結合は silver 以降で行う。
select
    *,
    current_timestamp as _loaded_at
from {{ ref('raw_order_items') }}
