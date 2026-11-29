# Развёртывание

> Перед первым запуском выполните ротацию токена и пароля VPS из [SECURITY.md](SECURITY.md).
> Работайте с копией базы: сначала бэкап, потом обновление.

## Вариант 1: Docker Compose

```bash
git clone https://github.com/MansurCyberDev/PokerHubs.git /opt/pokerhubs && cd /opt/pokerhubs
cp .env.example .env && chmod 600 .env    # POKER_BOT_TOKEN, POKER_ADMIN_IDS
mkdir -p data backups && sudo chown 10001:10001 data backups
docker compose up -d --build
docker compose logs -f bot                 # "bot @... ready"
docker compose ps                          # STATUS: healthy
```

Перенос старой базы: остановить старого бота, скопировать файл в `data/pokerhubs.db`. Миграции v1–v3
выполнятся при старте сами (старые балансы и золото сохраняются, `luck_multiplier` удаляется, платежи Kaspi
остаются архивом).

Бэкап: `docker compose run --rm backup` (повесьте на cron, например каждые 6 часов).

## Вариант 2: systemd

```bash
sudo useradd --system --home /var/lib/pokerhubs --shell /usr/sbin/nologin pokerhubs
sudo mkdir -p /var/lib/pokerhubs/{data,backups,logs} /etc/pokerhubs
sudo chown -R pokerhubs: /var/lib/pokerhubs
sudo git clone https://github.com/MansurCyberDev/PokerHubs.git /opt/pokerhubs
cd /opt/pokerhubs && sudo python3.12 -m venv .venv && sudo .venv/bin/pip install -r requirements.txt
sudo apt install fonts-dejavu-core
sudo cp deploy/pokerhubs.env.example /etc/pokerhubs/pokerhubs.env   # заполнить
sudo chown root:pokerhubs /etc/pokerhubs/pokerhubs.env && sudo chmod 640 /etc/pokerhubs/pokerhubs.env
sudo cp deploy/pokerhubs*.service deploy/pokerhubs-backup.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now pokerhubs pokerhubs-backup.timer
journalctl -u pokerhubs -f
curl -s 127.0.0.1:8080/health
```

## Обновление и откат

```bash
python -m pokerhubs.tools backup                    # 1. бэкап (systemd: sudo -u pokerhubs ...)
git fetch && git checkout <tag-or-commit>           # 2. новая версия
sudo systemctl restart pokerhubs                    # 3. перезапуск (столы закроются с возвратом фишек)
```

Откат: остановить бота, вернуть предыдущий коммит, восстановить бэкап, если новая версия меняла схему
(`python -m pokerhubs.tools restore backups/pokerhubs-YYYYmmdd-HHMMSS.db`), запустить. Код откажется
стартовать на базе новее себя — это защита от тихой порчи данных.

## Проверки после запуска

* `python -m pokerhubs.tools audit` → `"ok": true`.
* В Telegram: `/start` в личке, `/game` в тестовой группе, два аккаунта садятся, сыграть 2–3 раздачи,
  `/endgame` — итоги и возврат фишек. Чек-лист в [TESTING.md](TESTING.md#ручная-проверка-в-telegram).

## Сеть и SSH

Боту не нужны входящие соединения. Firewall: открыт только SSH (лучше по ключу, без root и паролей).
Health-check слушает 127.0.0.1:8080; наружу его не публикуйте.
