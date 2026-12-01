<div align="center">

# Last vs Index Spread Bot

**A Telegram alert bot that watches the gap between Last Price and Index Price on perpetual futures across 10+ exchanges.**

![Python](https://img.shields.io/badge/python-3.9%2B-3776AB?logo=python&logoColor=white)
![Dependencies](https://img.shields.io/badge/deps-requests%20only-success)
![API keys](https://img.shields.io/badge/API%20keys-not%20needed-blue)
![License](https://img.shields.io/badge/license-MIT-green)

[Русская версия](README.ru.md)

</div>

---

When a perp's last trade price drifts far from its index (the spot reference the exchange uses for
mark price and liquidations), something is going on: a squeeze, a thin book, a listing, a broken
oracle. This bot scans **every USDT perpetual** on the supported exchanges every few seconds and
posts an alert when the gap crosses your threshold and **holds** there.

```text
🟢 EULUSDT · Binance
Spread: -9.83% (last below index)
Holding: 16s
Last:  1.1827
Index: 1.31157
[📈 EULUSDT on Binance]
```

🔴 = last above index, 🟢 = last below index.

## Features

- **~5,500 contracts in one pass.** Bulk endpoints, one request or two per exchange, all exchanges
  polled in parallel, so a slow API never delays the others.
- **Confirmation, not noise.** A spread must hold above the threshold for `CONFIRM_SECONDS` before
  an alert fires; a flip of sign restarts the timer. One alert per coin per `COOLDOWN_MINUTES`.
- **Separate thresholds** for "last above index" and "last below index".
- **Telegram forum topics.** One topic per exchange in a forum supergroup, created by the bot itself
  (`setup`), or a plain channel / DM.
- **Trade button** under each alert opens the coin on that exchange.
- **Dead-market filters.** 24h volume filter for Aster and Gate, frozen-contract checks for Apex,
  live-book checks for GRVT and Lighter.
- **Console mode.** No token? Alerts are printed to the terminal: try it in ten seconds.
- **Offline selftest** for the alert logic.
- One file, `requests` only. No exchange API keys: everything is public market data.

## Exchanges

| Exchange | Method | Default |
|---|---|---|
| Binance, Bybit, OKX, Gate, Bitget, MEXC, KuCoin | bulk REST | on |
| Aster | bulk REST + 24h volume filter | on |
| Hyperliquid | bulk REST (`midPx` vs `oraclePx`) | on |
| BingX | bulk REST | off: broken index on some tokens |
| Apex, GRVT | per-symbol REST, own thread | off: slow, unstable |
| Lighter | WebSocket, own thread | off: connection drops |

Turn any of them on or off with the `ENABLE_*` flags at the top of `spread_bot.py`.

## Quick start

```bash
git clone https://github.com/awtrader01/last-index-spread-bot.git
cd last-index-spread-bot
pip install -r requirements.txt

python spread_bot.py selftest   # offline check, prints "selftest ok"
python spread_bot.py            # console mode: alerts are printed
```

Lower the thresholds to see alerts right away: `THRESHOLD_UP=1 THRESHOLD_DOWN=1 python spread_bot.py`.

### Send alerts to Telegram

1. Create a bot with [@BotFather](https://t.me/BotFather) and copy the token.
2. Pick a target:
   - **Channel or DM:** add the bot to the channel as admin and set `TELEGRAM_CHAT_ID=@your_channel`
     (or your numeric user id).
   - **Forum supergroup (one topic per exchange):** create a group, turn on Topics, add the bot as
     admin with "Manage topics", post any message, then:

```bash
export TELEGRAM_TOKEN=123456:ABC...
python spread_bot.py chatid      # prints the group's chat_id
export GROUP_CHAT_ID=-100...
python spread_bot.py setup       # creates a topic per enabled exchange -> topics.json
python spread_bot.py             # run
```

`python spread_bot.py cleanup` deletes the topics of exchanges you have turned off since.

## Configuration

Environment variables (see [`.env.example`](.env.example)):

| Variable | Default | Meaning |
|---|---|---|
| `TELEGRAM_TOKEN` | empty | Bot token. Empty = console mode |
| `GROUP_CHAT_ID` | empty | Forum supergroup id; alerts go to per-exchange topics |
| `TELEGRAM_CHAT_ID` | empty | Channel / chat used when `GROUP_CHAT_ID` is empty |
| `THRESHOLD_UP` | `5` | % at which "last above index" alerts |
| `THRESHOLD_DOWN` | `5` | % at which "last below index" alerts |
| `TOPICS_FILE` | `topics.json` | Where topic ids are stored |
| `AD_CHANNEL_URL`, `AD_CHANNEL_TITLE` | empty | Optional second button under each alert |

Timings, volume filters and exchange switches are constants at the top of the file:
`INTERVAL` (5 s), `CONFIRM_SECONDS` (10 s), `COOLDOWN_MINUTES` (60), `ASTER_MIN_VOLUME_24H_USDT`,
`GATE_MIN_VOLUME_24H_USDT` (100k), `ONLY_USDT_PAIRS`.

## Running as a service

A systemd unit example is in [`deploy/spreadbot.service`](deploy/spreadbot.service):

```bash
sudo cp deploy/spreadbot.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now spreadbot
journalctl -u spreadbot -f
```

## Notes

- Hyperliquid has no plain last price in its bulk endpoint, so the book mid (`midPx`) is compared
  with the oracle price.
- Exchanges rate-limit by IP. The default 5 s interval stays well inside public limits for one
  instance; if you run many bots from one IP, raise `INTERVAL`.
- A failed Telegram delivery rolls the cooldown back, so the alert is retried on the next scan.

## Disclaimer

This is a monitoring tool, not trading advice. A spread alert is a signal to look, not a signal to
trade. Use at your own risk.

## License

[MIT](LICENSE)
