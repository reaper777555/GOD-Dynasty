# Как устроен GOD Dynasty

[К проекту](../README.md) · [Что я понял за полтора года](story.md) · [Внести изменения](../CONTRIBUTING.md)

Сайт и бот можно запускать по отдельности. Они используют общие правила и одну базу на одной машине. Для примера разберём, что происходит, когда игрок выбирает даты отпуска и нажимает «Отправить заявку».

```mermaid
flowchart TB
    A["Календарь на сайте"] --> B["HTTP API"]
    C["Форма Discord"] --> D["Обработчик бота"]
    B --> E["LeaveStore.submit"]
    D --> E
    E --> F[("SQLite · заявка и задача на уведомление")]
    F --> G["Проверка роли и состояния заявки"]
    G --> H["Личное сообщение руководителю"]
    H --> I["Карточка на сайте"]
    I --> J["Решение и ответ игроку"]
    classDef action fill:#ab2446,stroke:#e45d7b,color:#fff
    classDef process fill:#242633,stroke:#74788a,color:#fff
    class A,C,H,I,J action
    class B,D,E,F,G process
```

## Пример маршрута через весь проект

| Шаг | Что происходит | Где смотреть |
| --- | --- | --- |
| 1. Выбор дат | Интерфейс показывает срок, выбранное время возврата или бессрочный отпуск | [FamilyLeavePage.tsx](../frontend/src/pages/FamilyLeavePage.tsx) |
| 2. Проверка запроса | Сайт определяет пользователя и допустимое действие. Диалог бота передаёт данные той же службе | [family_leave_web.py](../backend/god_dynasty/family_leave_web.py) и [family_leave_discord.py](../backend/god_dynasty/family_leave_discord.py) |
| 3. Сохранение | Внутри одной транзакции сохраняются заявка и задание на уведомление проверяющих. Короткий АФК обрабатывается отдельно | [family_leave.py](../backend/god_dynasty/family_leave.py) |
| 4. Доставка | Бот получает список адресатов, исключает автора, перепроверяет роли и актуальность заявки. Для каждого адресата ведётся отдельный результат | [family_leave_discord.py](../backend/god_dynasty/family_leave_discord.py) |
| 5. Решение | Переход из ЛС открывает карточку. Сервер повторно проверяет права, автор получает результат | [проверки API](../backend/tests/test_family_leave_web.py) |
| 6. Сбор | При расчёте явки используются сроки и события, по которым установлено освобождение | [gathering_leave.py](../backend/god_dynasty/gathering_leave.py) |

Уведомления о новых заявках обрабатываются отдельно от решений и напоминаний. Если бот временно выключен, задача остаётся в базе. К моменту возобновления доставки кто-то может уже принять решение. В этом случае отправлять устаревшую просьбу о проверке не нужно. Сценарии с недоступным адресатом и изменившейся ролью находятся в [тестах Discord](../backend/tests/test_family_leave_discord.py).

## Где искать нужный код

| Хочу изменить | Начать здесь |
| --- | --- |
| Установку, проверку окружения, путь к базе | [manage.py](../manage.py), [config.py](../backend/god_dynasty/config.py) |
| Главные маршруты сайта, OAuth, раздачу сборки | [web.py](../backend/god_dynasty/web.py) |
| Подключение Discord, команды и панели | [bot.py](../backend/god_dynasty/bot.py), [community_channels.py](../backend/god_dynasty/community_channels.py) |
| Схему БД и миграции | [db.py](../backend/god_dynasty/db.py) |
| Кабинет и навигацию | [main.tsx](../frontend/src/main.tsx), [AppLayout.tsx](../frontend/src/layouts/AppLayout.tsx), [MemberPages.tsx](../frontend/src/pages/MemberPages.tsx) |
| Контракт API и обработку ошибок | [client.ts](../frontend/src/api/client.ts), [types.ts](../frontend/src/types.ts), [auth.tsx](../frontend/src/auth.tsx) |
| Анкеты, черновики и собеседования | [applications.py](../backend/god_dynasty/applications.py), [application_drafts.py](../backend/god_dynasty/application_drafts.py), [application_interview.py](../backend/god_dynasty/application_interview.py) |
| Сборы и участие в голосовом канале | [gatherings.py](../backend/god_dynasty/gatherings.py), [gathering_voice_attendance.py](../backend/god_dynasty/gathering_voice_attendance.py) |
| Очередь откатов и уведомления | [capture_replays.py](../backend/god_dynasty/capture_replays.py), [capture_replay_notices.py](../backend/god_dynasty/capture_replay_notices.py) |

## Три правила, которые помогают менять код

**Проверяйте действие на сервере.** Скрытие кнопки упрощает навигацию. Право на просмотр приватной карточки и право принять решение проверяйте отдельно, в том числе при прямом запросе.

**Сохраняйте факт до отправки сообщения.** Для важных операций сохраняйте ожидающее действие в БД вместе с основной записью. Прежде чем повторить попытку, убедитесь, что работа ещё нужна. Длительные сетевые вызовы выполняйте за пределами транзакции.

**Проверяйте обновление и чистый запуск.** Новая таблица должна создаваться в пустой базе и в копии предыдущей схемы. Оставляйте существующие номера миграций на месте. Для примеров и тестов достаточно вымышленных аккаунтов и временной базы.

[Запустить тесты](../CONTRIBUTING.md#tests) · [Сделать резервную копию](operations.md)
