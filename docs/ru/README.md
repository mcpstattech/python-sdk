# MCPStat Python SDK

Минимальный синхронный клиент для ручного наблюдения вызовов MCP-инструментов.
Установка: `pip install mcpstat-sdk`, импорт: `from mcpstat_sdk import Client`.
Требуется Python 3.10+. Зависимостей для работы пакета нет.

## Настройка

```python
import os

from mcpstat_sdk import Client

client = Client(
    os.environ["MCPSTAT_COUNTER_KEY"],
    environment="production",
    server_version="1.0.0",
)
```

Адрес по умолчанию — `https://metrix.mcpstat.com/v1/events`. Счётчик определяется ключом;
`server_id` и `counter_id` не передаются. Metrix должен поддерживать `schema_version = 2`.
Неправильная конфигурация вызывает `ValueError` при создании Client. Не журналируйте ключи и настройки.
HTTPS проверяет сертификат и имя сервера. Для локальных тестов HTTP разрешается явно через `allow_http=True`.
Реквизиты доступа, query и fragment в endpoint запрещены. Прокси из окружения не используются.

## Наблюдение вызовов

```python
with client.tool_call("search", transport="streamable_http") as call:
    results = search(query)
    call.success(result_count=len(results), content_count=1)

result = client.flush()
```

`search` и `query` реализует приложение. Нормальный выход из контекстного менеджера завершает вызов
с исходом `success`, если он ещё не завершён вручную. Исключение приложения записывается как
`execution_error` и продолжает распространяться; его содержимое не собирается. Повторное завершение ничего не делает.
Можно завершать наблюдение вручную:

```python
call = client.tool_call("search")
call.success(result_count=0)
# Либо: call.error("tool_error")
# Либо: call.error("jsonrpc_error", jsonrpc_error_code=-32602)
# Либо: call.unknown("cancelled")
```

Исходы: `success`, `error`, `unknown`. Длительность измеряется монотонными часами, время — UTC с миллисекундами.
У `unknown` нет длительности. `result_count` и `content_count` — необязательные неотрицательные целые
для успешного вызова; ноль отличается от отсутствующего значения. Числа передаёт приложение.
Категории ошибок: `tool_error`, `execution_error`, `jsonrpc_error`, `other`.
Причины неизвестного исхода: `observation_timeout`, `connection_lost`, `cancelled`, `shutdown`, `other`.

Необязательные метаданные: `transport` (`stdio`, `streamable_http`, `sse`, `other`), `client_name`, `client_version`,
`server_version`, `server_build`, `environment`, `mcp_protocol_version`, `session_id`, `mcp_user_id`.
Настройки environment/server_version имеют приоритет над метаданными вызова. Неверные значения отбрасывают событие.
Передавайте хеш идентификатора сессии и непрозрачный ID пользователя или HMAC после авторизации.
Токены, исходные секреты сессии, IP, email и имена для идентификаторов не подходят.
Аргументы, содержимое результатов, заголовки и тексты ошибок эта версия не принимает и не собирает.
Адаптеров к фреймворкам и автоматического наблюдения событий MCP, клиентов и сессий нет.

## Отправка и ограничения

`flush()` блокирует вызывающий поток. Вызывайте его в выбранной приложением точке после ответа клиенту
или выполняйте через существующую инфраструктуру фоновых задач. Сам SDK фоновые задачи не создаёт.
Используйте отдельный Client для запроса или контекста выполнения, без совместного доступа из разных потоков.

По умолчанию: 100 событий и 256 КиБ на сериализованный пакет с envelope.
`max_events` можно задать от 1 до 500, `max_buffer_bytes` — от 1024 до 1048576.
При переполнении отбрасываются новые события. Буфер очищается перед сетью; повторный flush не повторяет пакет.
Повторов, переходов по redirects, дисковой очереди, автоматической отправки при завершении процесса
и восстановления после сбоя нет.

`timeout` по умолчанию — 5 секунд; можно уменьшить (больше 0, максимум 5).
Это тайм-аут отдельной операции сокета, а не строгий общий предел с учётом DNS и медленной передачи ответа.
Ответ ограничен 16 КиБ. Подтверждение требует HTTP 202, непустого `batch_id` и точного `accepted`.
Сетевые ошибки возвращаются через `FlushResult` с полями `accepted`, `dropped`, `reason`.
Причины: `accepted`, `empty`, `unauthorized`, `forbidden`, `rate_limited`, `unavailable`, `redirect_rejected`,
`rejected`, `network_error`, `response_too_large`, `invalid_acknowledgement`, `reentrant_flush`.
Отброшенное событие не подтверждено; при потере подтверждения приёмник всё же мог его принять.
`client.stats()` возвращает размер очереди, количество принятых событий и счётчики потерь без содержимого и ключей.

## Разработка

```sh
python -m pip install -e . build twine ruff
python -m unittest discover -s tests -v
ruff check .
ruff format --check .
python -m build
python -m twine check dist/*
```

Тесты используют локальный имитатор приёмника и синтетические ключи. Рабочая телеметрия не отправляется.
Публикация выполняется только ручным запуском GitHub Actions `publish.yml` из `main`
через PyPI Trusted Publisher для
`mcpstattech/python-sdk` с окружением `pypi`. Постоянный токен PyPI в репозитории не хранится.
Версия в метаданных пакета и SDK должна совпадать; отправка тега не публикует релиз. Лицензия — [MIT](../../LICENSE).
