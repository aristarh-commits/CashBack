-- =====================================================================
-- Покупки за вычетом возвращённого (AUDIT §30): по ним считаются признаки
-- клиентов. Покупка, возвращённая целиком, остаётся с amount = 0: по ней
-- видно, что клиент покупал, но в признаки она не входит.
-- =====================================================================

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
) AS r ON r.user_id = t.user_id AND r.transaction_id = t.transaction_id;
