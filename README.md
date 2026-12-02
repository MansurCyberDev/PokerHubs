# PokerHubs

Texas Hold'em No-Limit для групп в Telegram. Только **виртуальные фишки**: их нельзя купить, продать или вывести.

* **Общие столы**: «🌍 Общие столы» в меню (или `/public`) — лобби RU/EN, быстрая посадка, очередь и игра со
  случайными соперниками прямо в личке с ботом. Жалобы проверяет модератор. См. [docs/PUBLIC_TABLES.md](docs/PUBLIC_TABLES.md).
* Стол открывается в группе командой `/game`. Каждый игрок выбирает бай-ин, карты и кнопки приходят в личку.
* Раздачи идут подряд на одном столе: кнопка дилера сдвигается, блайнды списываются, побочные банки и ничьи
  считаются по правилам. При закрытии стола все стеки возвращаются на баланс, в группу пишутся итоги.
* Колода перемешивается `secrets.SystemRandom`. Ни у кого, включая администраторов, нет способа повлиять на карты.
* Ежедневный бонус (500 фишек раз в 24 часа, хранится в БД), профиль, история раздач, топ, косметика за золото
  (золото даётся за выигранные раздачи), RU/EN.
* Админ-панель: статистика, игроки, бан, исправление балансов с журналом, остановка стола, ответы на обращения,
  журнал ошибок, сверка фишек, рассылка с подтверждением.

## Быстрый старт (локально)

```bash
python3.12 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
cp .env.example .env          # впишите НОВЫЙ токен от @BotFather и свой Telegram id
set -a; . ./.env; set +a
python -m pokerhubs
```

Тесты: `pytest -q` (около 40 секунд, включая 10 000 симулированных раздач). Подробнее в [TESTING.md](TESTING.md).

## Документация

| Файл | О чём |
|---|---|
| [ARCHITECTURE.md](ARCHITECTURE.md) | Модули, учёт фишек, жизненный цикл стола |
| [DEPLOYMENT.md](DEPLOYMENT.md) | Docker, systemd, бэкапы, откат, SSH и firewall |
| [SECURITY.md](SECURITY.md) | Утечки, **ротация ключей**, модель угроз |
| [TESTING.md](TESTING.md) | Что и как проверяется |
| [docs/RULES.md](docs/RULES.md) | Правила игры, как они реализованы |
| [docs/PUBLIC_TABLES.md](docs/PUBLIC_TABLES.md) | Общие столы: модель, состояния, жалобы, ограничения, инструкции |
| [docs/PRIVACY.md](docs/PRIVACY.md), [docs/TERMS.md](docs/TERMS.md) | Черновики политики и условий |
| [AUDIT.md](AUDIT.md), [FINAL_REPORT.md](FINAL_REPORT.md) | Исходный аудит и повторный аудит |
| [ROADMAP.md](ROADMAP.md), [PROGRESS.md](PROGRESS.md), [CHANGELOG.md](CHANGELOG.md) | План и история |

## Команды

`/start` `/menu` `/public` `/game` `/leave` `/table` `/endgame` `/profile` `/bonus` `/top` `/history` `/shop`
`/rules` `/help` `/language` `/issue` `/privacy`

Для администраторов (скрыты от игроков): `/admin` `/find` `/user` `/ban` `/unban` `/grant` `/reply`
`/broadcast` `/stoptable` `/restrict` `/unrestrict`.
