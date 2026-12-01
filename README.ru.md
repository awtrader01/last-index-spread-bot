<div align="center">

# Last vs Index Spread Bot

**Telegram-бот, который следит за разрывом между последней ценой (Last) и индексной ценой (Index) на бессрочных фьючерсах 10+ бирж.**

![Python](https://img.shields.io/badge/python-3.9%2B-3776AB?logo=python&logoColor=white)
![Dependencies](https://img.shields.io/badge/deps-requests%20only-success)
![API keys](https://img.shields.io/badge/API%20keys-не%20нужны-blue)
![License](https://img.shields.io/badge/license-MIT-green)

[English version](README.md)

</div>

---

Когда последняя цена перпа сильно уходит от индекса (спотовой опоры, по которой биржа считает
маркировочную цену и ликвидации), значит, что-то происходит: сквиз, пустой стакан, листинг, сломанный
оракул. Бот каждые несколько секунд проходит **все USDT-перпы** поддерживаемых бирж и присылает
алерт, когда разрыв пересёк порог и **удержался** за ним.

```text
🟢 EULUSDT · Binance
Spread: -9.83% (last below index)
Holding: 16s
Last:  1.1827
Index: 1.31157
[📈 EULUSDT on Binance]
```

🔴 — last выше индекса, 🟢 — last ниже индекса.

## Возможности

- **~5 500 контрактов за проход.** Массовые эндпоинты, один-два запроса на биржу, все биржи
  опрашиваются параллельно — медленный API не задерживает остальные.
- **Подтверждение вместо шума.** Разрыв должен продержаться за порогом `CONFIRM_SECONDS`, смена знака
  перезапускает таймер. Не чаще одного алерта по монете за `COOLDOWN_MINUTES`.
- **Раздельные пороги** для «last выше индекса» и «last ниже индекса».
- **Ветки Telegram-форума.** По ветке на биржу в форум-группе, бот создаёт их сам (`setup`). Или
  обычный канал / личка.
- **Кнопка торговли** под алертом открывает монету на этой бирже.
- **Фильтры мёртвых рынков.** Фильтр 24h-объёма для Aster и Gate, проверка замороженных контрактов
  Apex, живого стакана GRVT и Lighter.
- **Консольный режим.** Без токена алерты печатаются в терминал — попробовать можно за десять секунд.
- **Офлайн-самотест** логики алертов.
- Один файл, только `requests`. Ключи бирж не нужны: всё — публичные рыночные данные.

## Биржи

| Биржа | Как опрашивается | По умолчанию |
|---|---|---|
| Binance, Bybit, OKX, Gate, Bitget, MEXC, KuCoin | массовый REST | вкл |
| Aster | массовый REST + фильтр 24h-объёма | вкл |
| Hyperliquid | массовый REST (`midPx` против `oraclePx`) | вкл |
| BingX | массовый REST | выкл: у части токенов битый индекс |
| Apex, GRVT | REST по одной монете, свой поток | выкл: медленно, нестабильно |
| Lighter | WebSocket, свой поток | выкл: обрывы соединения |

Включаются и выключаются флагами `ENABLE_*` в начале `spread_bot.py`.

## Быстрый старт

```bash
git clone https://github.com/awtrader01/last-index-spread-bot.git
cd last-index-spread-bot
pip install -r requirements.txt

python spread_bot.py selftest   # офлайн-проверка, печатает "selftest ok"
python spread_bot.py            # консольный режим: алерты печатаются
```

Чтобы сразу увидеть алерты, снизьте пороги: `THRESHOLD_UP=1 THRESHOLD_DOWN=1 python spread_bot.py`.

### Алерты в Telegram

1. Создайте бота у [@BotFather](https://t.me/BotFather) и скопируйте токен.
2. Выберите, куда слать:
   - **Канал или личка:** добавьте бота админом в канал и задайте `TELEGRAM_CHAT_ID=@your_channel`
     (или свой числовой id).
   - **Форум-группа (ветка на биржу):** создайте группу, включите Темы, добавьте бота админом с
     правом «Управление темами», напишите в группу любое сообщение, затем:

```bash
export TELEGRAM_TOKEN=123456:ABC...
python spread_bot.py chatid      # печатает chat_id группы
export GROUP_CHAT_ID=-100...
python spread_bot.py setup       # создаёт ветку на каждую включённую биржу -> topics.json
python spread_bot.py             # запуск
```

`python spread_bot.py cleanup` удаляет ветки бирж, которые вы с тех пор выключили.

## Настройки

Переменные окружения (пример — [`.env.example`](.env.example)):

| Переменная | По умолчанию | Смысл |
|---|---|---|
| `TELEGRAM_TOKEN` | пусто | Токен бота. Пусто — консольный режим |
| `GROUP_CHAT_ID` | пусто | id форум-группы; алерты идут по веткам бирж |
| `TELEGRAM_CHAT_ID` | пусто | Канал / чат, если `GROUP_CHAT_ID` пуст |
| `THRESHOLD_UP` | `5` | Порог в % для «last выше индекса» |
| `THRESHOLD_DOWN` | `5` | Порог в % для «last ниже индекса» |
| `TOPICS_FILE` | `topics.json` | Где хранятся id веток |
| `AD_CHANNEL_URL`, `AD_CHANNEL_TITLE` | пусто | Необязательная вторая кнопка под алертом |

Тайминги, фильтры объёма и переключатели бирж — константы в начале файла: `INTERVAL` (5 с),
`CONFIRM_SECONDS` (10 с), `COOLDOWN_MINUTES` (60), `ASTER_MIN_VOLUME_24H_USDT`,
`GATE_MIN_VOLUME_24H_USDT` (100k), `ONLY_USDT_PAIRS`.

## Запуск как сервис

Пример юнита systemd — [`deploy/spreadbot.service`](deploy/spreadbot.service):

```bash
sudo cp deploy/spreadbot.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now spreadbot
journalctl -u spreadbot -f
```

## Заметки

- В массовом эндпоинте Hyperliquid нет обычной последней цены, поэтому с ценой оракула сравнивается
  середина стакана (`midPx`).
- Биржи ограничивают запросы по IP. Интервала 5 с одному экземпляру хватает с запасом; если с одного
  IP работает много ботов, увеличьте `INTERVAL`.
- Если Telegram не принял сообщение, кулдаун откатывается, и алерт повторится на следующем проходе.

## Отказ от ответственности

Это инструмент мониторинга, а не торговый совет. Алерт о разрыве — повод посмотреть, а не повод
торговать. Используйте на свой риск.

## Лицензия

[MIT](LICENSE)
