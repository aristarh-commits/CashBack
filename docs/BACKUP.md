# Резервные копии Postgres

Журнал начислений — кому, за что и сколько кэшбэка положено — хранится только в Postgres.
Чарт умеет делать копию каждую ночь и проверять её восстановлением.

Если Postgres управляемый и умеет восстанавливаться **на любой момент** (WAL, point-in-time
recovery), включите это у него, а копии чарта не нужны: с ними теряется всё, что случилось
после последней копии.

- [Как включить](#как-включить)
- [Что проверяется](#что-проверяется)
- [Восстановление](#восстановление)
- [Алерт](#алерт)
- [Что не копируется](#что-не-копируется)

## Как включить

Нужен том (`PersistentVolumeClaim`) **не на том же диске и сервере, что база**: копия рядом с
базой пропадёт вместе с ней. Места — на 14 копий, сжатая копия в несколько раз меньше базы.

```yaml
backup:
  enabled: true
  existingClaim: cashback-backups
  # schedule: "0 1 * * *"     # чаще — меньше потеряется при восстановлении
  # retentionDays: 14
```

В копии персональные данные клиентов и хеши паролей сотрудников, сама она не шифруется:
шифрование и доступ — на стороне тома.

Первую копию сделайте сразу, не дожидаясь ночи:

```bash
kubectl -n cashback create job --from=cronjob/cashback-cashback-postgres-backup backup-first
```

```bash
kubectl -n cashback logs -f job/backup-first
```

Последняя строка — `… restored and identical`. Затем пройдите [восстановление](#восстановление) в
соседнюю базу: шаги 2 и 3, рабочую базу они не трогают. Копия, из которой ни разу не
восстанавливались, — это надежда, а не копия.

Без Kubernetes тот же скрипт запускается по расписанию на любой машине с программами Postgres 16:

```bash
POSTGRES_DSN=postgresql://… BACKUP_DIR=/backups sh helm/cashback/files/postgres-backup.sh backup
```

## Что проверяется

Задание `postgres-backup` снимает копию с работающей базы, не останавливая сервисы, поднимает
рядом временный Postgres, восстанавливает копию в него и сравнивает с оригиналом число строк и
контрольную сумму каждой таблицы на момент снятия. Копия остаётся, только если всё совпало;
старые удаляются только после этого.

На томе у каждой копии два файла: `cashback-<время UTC>.dump` и `.contents` — число строк и суммы
таблиц, по ним сверяется восстановление. Время последней удачной копии — в таблице
`postgres_backup`.

Временному Postgres нужно место на диске узла — столько же, сколько занимает база.

## Восстановление

Порядок один и для погибшего сервера, и для испорченных данных: копия разворачивается в **новую
пустую** базу, потом на неё переключаются сервисы. В базу, где что-то есть, задание не пишет.

**1. Остановите сервисы.** Покупки дождутся в Kafka.

```bash
kubectl -n cashback scale deploy --replicas=0 -l app.kubernetes.io/part-of=cashback
```

**2. Создайте пустую базу** на рабочем сервере Postgres (или на новом, с той же ролью и паролем):

```sql
CREATE DATABASE cashback_restored OWNER cashback;
```

**3. Восстановите.** Берётся последняя копия; другую задаёт `RESTORE_FILE=cashback-….dump`, новый
сервер — `RESTORE_HOST=адрес:порт`.

```bash
kubectl -n cashback create job restore-1 --from=cronjob/cashback-cashback-postgres-restore --dry-run=client -o yaml \
  | kubectl set env --local -f - RESTORE_DB=cashback_restored -o yaml \
  | kubectl -n cashback apply -f -
```

```bash
kubectl -n cashback logs -f job/restore-1
```

Последняя строка — `restored and identical …`. Имя файла — время копии: `cashback-20261225T010000Z`
снята 25.12.2026 в 01:00 UTC.

**4. Верните сервис начислений к моменту копии.** Покупки после неё он уже прочитал, а начислений
за них в восстановленной базе нет. Укажите время копии; повторно ни одна покупка не оплатится. Если Kafka с
паролем, добавьте `--command-config admin.properties`, как в [`DEPLOYMENT.md`](DEPLOYMENT.md#2-базы-и-топики).

```bash
kafka-consumer-groups.sh --bootstrap-server <kafka> --group cashback-accrual-group --all-topics --reset-offsets --to-datetime 2026-12-25T01:00:00.000Z --execute
```

**5. Переключите сервисы на новую базу** и запустите их: в `prod-values.yaml` поставьте
`config.postgresDb: cashback_restored` (и `postgresHost`, если сервер новый).

```bash
helm upgrade cashback helm/cashback --namespace cashback -f prod-values.yaml --set image.tag=<тег> --wait --timeout 15m
```

```bash
kubectl -n cashback scale deploy --replicas=2 -l 'app.kubernetes.io/component in (recommendation-api,campaign-manager,mobile-api,transaction-listener,frontend)'
```

```bash
kubectl -n cashback scale deploy --replicas=1 -l 'app.kubernetes.io/component in (etl-scheduler,etl-webserver)'
```

**Проверка:** поды готовы, в админке видны кампании, отставание группы `cashback-accrual-group`
дошло до нуля, `BudgetLedgerMismatch` не горит.

**Что потеряно:**

- **предложения, принятые после копии.** Покупки по ним останутся без кэшбэка: сервис начислений
  не найдёт предложения. Чем чаще копии, тем их меньше;
- показы, отзывы согласий и отказы от категорий, изменения кампаний и действия на странице
  «Операции» после копии. **Отзывы согласий загрузите заново**
  ([`load_customers.sql`](DEPLOYMENT.md#6-клиенты-и-согласия)), иначе клиенту продолжат показывать
  предложения.

Кэшбэк, который за это время стал «выплачено», станет им снова: система меняет только статус. Если
вы переводили по нему деньги сами, сверьтесь со своими переводами.

## Алерт

**`PostgresBackupOverdue`** — проверенной копии нет больше 26 часов.

1. Найдите причину в логе последнего задания:
   `kubectl -n cashback get jobs | grep postgres-backup`, затем `logs job/<имя>`.
   - `No space left on device` — кончился том копий или место на узле;
   - `differ from the original` — копия не совпала с базой; строки со знаком `-` — таблицы
     оригинала, `+` — копии. Повторится — проверяйте диски;
   - `the database is Postgres … the programs here are …` — Postgres обновили, или он другой
     версии: задайте её в `backup.image`. С чужой версией копию не вернуть в саму базу.
2. Запустите копию заново командой из раздела [«Как включить»](#как-включить). Алерт гаснет в
   течение 15 минут после успеха.

Выключили копии совсем — уберите и отметку, иначе алерт не погаснет:
`DELETE FROM postgres_backup;`

## Что не копируется

| Что | Если пропадёт |
|---|---|
| ClickHouse | история покупок, признаки и аналитика. Kafka вернёт только последние дни. Копируйте средствами ClickHouse |
| MLflow: база `mlflow` и корзина S3 | модели. Сработает `ProductionModelMissing`: обучите новую, до неё предложения идут по популярности |
| Redis | счётчики частоты и сессии. Принятые предложения сервисы возьмут из Postgres |
| база Airflow | история запусков. Чарт создаст её заново |
| том ETL | отложенные записи карантина, которые ещё не разобраны |
