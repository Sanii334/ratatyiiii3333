# Operational tooling

The ops package contains tools for taking SQLite snapshots, verifying integrity, and checking a service. Run each module with --help for command syntax. Use isolated databases when testing these tools.

### Стенд раздельного учёта LTE

По умолчанию `LTE_MODE=off`. Режим `staging` предназначен для изолированной федерации H1, отдельного бота и явного списка одноразовых тестовых аккаунтов. Используйте отдельную SQLite. Production и её действующие пользователи в этот список не входят. Перед включением сделайте и проверьте снимок. Запускайте один экземпляр с данным токеном и SQLite.

В H1 Panel переключатель «Считать трафик БС отдельно» влияет на федерацию. Перед выставлением `LTE_STAGING_VERIFIED=1` подтвердите на стенде, что польская реплика обслуживает только один учитываемый канал LTE `bs`, а получение статистики и установка лимита оставляют обычные серверы доступными. До применения квоты стенд должен исключать LTE-трафик без проверенного индивидуального лимита. Значение `bs_limit_gb=0` в H1 означает безлимит. Для ограничения измерьте, сколько байтов H1 фактически назначает за единицу `bs_limit_gb`, и внесите это число в `LTE_H1_BYTES_PER_GB`.

Введите точный остаток провайдера в байтах и UTC Unix-время его проверки в `LTE_PROVIDER_AVAILABLE_BYTES` и `LTE_BALANCE_CHECKED_AT`. Укажите `LTE_SAFETY_BUFFER_BYTES` по измеренной максимальной задержке отсечки, скорости и числу одновременных пользователей. Нужен проверенный предел на стороне провайдера либо ограничение скорости и отсечка на стороне сервера. Бюджет SQLite ограничивает сумму выданных квот и сам по себе не перекрывает неучтённый трафик. При повторном вводе остатка система по-прежнему вычитает все прежние брони, что может занижать доступный остаток. Прежние брони сохраняются при истечении подписки, тайм-ауте API и сбое Telegram.

Квоты заданы десятичными байтами. При переходе с пробной подписки на платную текущий расход сохраняется, а общий лимит доводится до платной квоты. При уменьшении серверного счётчика учтённая сумма сохраняется, новые начисления замораживаются. Восстановление требует сверки остатка и фактических лимитов в H1. Смена UUID тестового профиля также требует ручной сверки.

Команда `/lte` доступна в личном чате с ботом для `LTE_ADMIN_CHAT_ID`, в том числе при `LTE_MODE=off`. Отчёт показывает отдельно расход учтённых профилей, зарезервированные квоты, подтверждённые H1 лимиты и снимок остатка провайдера с отметкой времени. Если точного остатка нет, оставьте `LTE_PROVIDER_AVAILABLE_BYTES` и `LTE_BALANCE_CHECKED_AT` пустыми. Поле `vpn_bs_gb` карточки услуги содержит размер пакета, а интерфейс кабинета округляет остаток до целых ГБ.

При наличии только суммарного счётчика LTE можно передать его в HTTP-заголовке `announce`. Для полосы `subscription-userinfo` нужны проверенные `upload` и `download`, сумма которых совпадает с общим расходом. Генератор заголовков допускает оба варианта. Для сохранения ссылок они должны формироваться в существующем ответе подписки. На стенде проверьте HTTPS, отсутствие URL подписок в журналах, отключённое совместное кэширование и сохранение формата тела подписки. Существующей подписке динамические заголовки пока не добавляются.

H1 может подставить `{bs}` в описании подписки на её существующем адресе. Переменная показывает расход и лимит БС по данным панели, которая выдаёт подписку. Сверяйте их с польской репликой. Подтверждение записи лимита только основной панелью недостаточно для запуска начислений.

Если провайдер подтверждает нижнюю границу остатка в байтах, отчёт может показывать её при `LTE_PROVIDER_BALANCE_KIND=lower-bound`. Для округлённого числа из кабинета нужна подтверждённая погрешность и граница потребления за время между сверкой и выдачей. Нижняя граница отображается отдельно от точного остатка и пока не используется для начислений.

Режим `production` читает действующие подписки из SQLite и записывает только индивидуальный `bs_limit_gb` на основной и обслуживающей панелях. Запись подтверждается обеими панелями. Пропущенная запись повторяется с той же квотой после временного сбоя. Заполните `LTE_REPLICA_API_URL` и `LTE_REPLICA_API_TOKEN` в закрытом окружении. `LTE_MAX_OVERSHOOT_BYTES_PER_PROFILE` должен покрывать подтверждённую верхнюю границу перерасхода на клиента, включая параллельные подключения на максимальной скорости. Превышение этой границы приостанавливает новые начисления. Устанавливайте `LTE_PRODUCTION_VERIFIED=1` только после подтверждения бюджета с учётом потребления вне учтённых профилей и разрешения владельца.

До production подтвердите точный остаток и отсечку у провайдера, затем проверьте одноразовый профиль до и после исчерпания LTE. Убедитесь, что пять обычных локаций доступны через ту же ссылку, а в ответах H1 обычный лимит, UUID и срок подписки сохранились. Сделайте свежий снимок рабочей SQLite, проверьте миграцию на его копии и получите согласие владельца на массовое начисление.

## SQLite restore drill

Do not stop the production bot. Take a consistent snapshot using SQLite online
backup and a new destination path on the host, not a raw copy of the live
`vozduh.db` file:

    python -m ops.sqlite_backup path/to/vozduh.db path/to/backups/pre-release.db

Keep a securely stored copy outside the host. On a private machine, run this
against the **snapshot**, not the live database:

    python -m ops.verify_restore path/to/pre-release.db --drill

The command creates a private temporary SQLite restore, checks integrity,
foreign keys, schema and contents, and removes the test copy. It does not start
the bot, call provider APIs, or print rows. Keep backup files out of Git.
Run `python -m ops.cutover_inventory SNAPSHOT --as-of UTC_ISO` against a
separate private copy of the snapshot, or before the restore drill. Inventory
rejects snapshots with SQLite WAL or SHM sidecars. Keep the original snapshot
for rollback.
For a deployment rollback, prefer reverting the code to the last verified
revision while retaining current data, if compatible. Restore data only if
needed and authorised; rehearse with an isolated copy and ensure one writer
before replacing a production database. Never restore an older snapshot over a
running service or discard payments recorded after the snapshot.

On Bothost, preserve the mounted SQLite volume and verify that only one bot
instance uses the token. Keep checkout closed during rollout. After launching
the candidate revision, verify the revision, bot polling, Telegram replies
and the isolated test subscription. On failure, stop the candidate before
restarting the last verified revision on the same database, subject to schema
compatibility.


## One-time enrollment repair

Dry-run `python -m ops.backfill_trial_cohort SNAPSHOT --cutoff UTC_EPOCH --owner-id ADMIN_ID`
on a verified private snapshot. It reports only a count. Never reset the existing
campaign or alter active subscriptions to compensate for a cohort issue.

When using the deploy dashboard, set the approved fixed UTC epoch
`TRIAL_COHORT_RELAUNCH_CUTOFF` and `TRIAL_COHORT_RELAUNCH_EXPECTED` together, with
the existing `LTE_ADMIN_CHAT_ID`, persistent SQLite path and campaign flag.
With the cutoff unset the boot path does nothing. With it set, a matched
positive count triggers a new integrity-checked SQLite snapshot before the
atomic backfill. If the count changes or the snapshot fails, the bot starts
without changing enrollment. Remove the two opt-in variables after verification.
This operation does not alter subscriptions, LTE limits, or advertising consent.
