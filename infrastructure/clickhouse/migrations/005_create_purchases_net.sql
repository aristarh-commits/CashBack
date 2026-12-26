-- =====================================================================
-- Покупки, по которым считаются признаки клиентов, популярность категорий
-- и эффект кампаний: за вычетом возвращённого (AUDIT §30) и только тех
-- клиентов, у которых есть согласие (AUDIT §53).
--
-- consented_users — копия одноимённого представления Postgres (миграция
-- 031). Её каждую ночь, до всех расчётов, обновляет ETL
-- (services/etl/app/personal_data.py). Пока она пуста, пусты и расчёты.
--
-- Покупка, возвращённая целиком, остаётся с amount = 0: по ней видно, что
-- клиент покупал, но в признаки она не входит.
-- =====================================================================

CREATE TABLE IF NOT EXISTS consented_users
(
    user_id  UUID,
    sync_id  UInt64
)
ENGINE = ReplacingMergeTree(sync_id)
ORDER BY user_id;

CREATE OR REPLACE VIEW purchases_net AS
SELECT
    t.user_id                                                        AS user_id,
    t.transaction_date                                               AS transaction_date,
    t.mcc_code                                                       AS mcc_code,
    CAST(greatest(t.amount - r.refunded, 0) AS Decimal(15, 2))       AS amount
FROM transactions_raw AS t
LEFT JOIN
(
    SELECT user_id, transaction_id, sum(amount) AS refunded
    FROM purchase_refunds FINAL
    GROUP BY user_id, transaction_id
) AS r ON r.user_id = t.user_id AND r.transaction_id = t.transaction_id
WHERE t.user_id IN (SELECT user_id FROM consented_users);
