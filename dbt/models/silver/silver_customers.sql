-- silver_customers
-- 顧客マスタのクレンジング。テストアカウントを除外し、論理削除フラグを明示する。
-- grain: 1行 = 1顧客

select
    customer_id,
    customer_name,
    email,
    prefecture,
    signup_date,
    try_cast(deleted_at as timestamp)                   as deleted_at,
    (try_cast(deleted_at as timestamp) is null)         as is_active,
    _loaded_at
from {{ ref('bronze_customers') }}
where is_test_account = 'false'
