-- =====================================================================
-- Возвраты покупок (AUDIT §30). Вычитает их представление purchases_net (005).
--
-- purchase_refunds — копия одноимённой таблицы Postgres (миграция 021), её
-- каждую ночь дополняет ETL (services/etl/app/refunds.py). Повторно
-- загруженный возврат схлопывает ReplacingMergeTree.
-- =====================================================================

CREATE TABLE IF NOT EXISTS purchase_refunds
(
    refund_id       String,
    transaction_id  String,
    user_id         UUID,
    amount          Decimal(15, 2),
    recorded_at     DateTime64(6, 'UTC')
)
ENGINE = ReplacingMergeTree
ORDER BY (user_id, transaction_id, refund_id)
-- Возврат записан позже покупки: сама она к этому сроку уже удалена.
TTL toDateTime(recorded_at) + INTERVAL 36 MONTH;
