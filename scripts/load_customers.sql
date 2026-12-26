-- =====================================================================
-- Клиенты банка и их согласия на персональный кэшбэк: CSV → Postgres.
--
--   psql "$POSTGRES_URL" -f scripts/load_customers.sql < customers.csv
--
-- Первая строка файла — заголовок, ровно эти столбцы в этом порядке:
--
--   user_id,external_id,segment_id,consent,consent_document
--   6f1c…-…,A-100245,7,GRANTED,2026-01
--
--   user_id           UUID клиента: он же sub в его токене и user_id в
--                     событиях покупок
--   external_id       номер клиента в банке; его видят сотрудники в админке,
--                     поэтому не имя и не телефон
--   segment_id        1…10 или пусто; группы сегментов —
--                     services/campaign_manager/app/segments.py
--   consent           GRANTED, REVOKED или пусто (не менять)
--   consent_document  версия документа, на которую дано согласие
--
-- Без согласия GRANTED клиент не получает ни предложений, ни кэшбэка.
-- Файл можно загружать сколько угодно раз: меняются только отличия, а
-- отзыв согласия — это новая загрузка с REVOKED. Клиентов, которых в файле
-- нет, загрузка не трогает. Ошибка в любой строке отменяет её целиком.
--
-- Пока клиент ждёт обезличивания, его согласие из файла не возвращается.
-- После обезличивания система его уже не узнает: уберите клиента из выгрузки,
-- иначе загрузка заведёт его заново, с пустой историей.
-- =====================================================================
\set ON_ERROR_STOP on
BEGIN;

CREATE TEMP TABLE incoming (
    user_id          UUID PRIMARY KEY,
    external_id      TEXT NOT NULL,
    segment_id       INTEGER CHECK (segment_id BETWEEN 1 AND 10),
    consent          consent_status,
    consent_document TEXT,
    CONSTRAINT consent_needs_a_document CHECK (consent IS NULL OR consent_document IS NOT NULL)
) ON COMMIT DROP;

\copy incoming FROM pstdin WITH (FORMAT csv, HEADER match)

INSERT INTO users AS u (user_id, external_id, segment_id)
SELECT user_id, external_id, segment_id FROM incoming
ON CONFLICT (user_id) DO UPDATE
   SET external_id = EXCLUDED.external_id, segment_id = EXCLUDED.segment_id, updated_at = now()
 WHERE (u.external_id, u.segment_id) IS DISTINCT FROM (EXCLUDED.external_id, EXCLUDED.segment_id);

-- Действует последняя строка (eligible_campaigns), прежние остаются историей.
INSERT INTO user_consents (user_id, consent_type, status, document_version)
SELECT i.user_id, 'personalised_cashback', i.consent, i.consent_document
  FROM incoming i
  LEFT JOIN LATERAL (
        SELECT c.status, c.document_version
          FROM user_consents c
         WHERE c.user_id = i.user_id AND c.consent_type = 'personalised_cashback'
         ORDER BY c.created_at DESC, c.consent_id DESC
         LIMIT 1
  ) latest ON true
 WHERE i.consent IS NOT NULL
   AND NOT (i.consent = 'GRANTED' AND EXISTS (
            SELECT 1 FROM erasure_requests e
             WHERE e.user_id = i.user_id AND e.status = 'WAITING'))
   AND (latest.status, latest.document_version) IS DISTINCT FROM (i.consent, i.consent_document);

SELECT count(*) AS "клиентов в файле",
       count(*) FILTER (WHERE consent = 'GRANTED') AS "с согласием",
       count(*) FILTER (WHERE EXISTS (SELECT 1 FROM erasure_requests e
                                       WHERE e.user_id = incoming.user_id
                                         AND e.status = 'WAITING')) AS "ждут обезличивания"
  FROM incoming;

COMMIT;
