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

## Быстрый старт на чистом Ubuntu 24.04

```bash
# на ноутбуке: ключ и вход
ssh-copy-id -i ~/.ssh/pokerhubs.pub root@<IP>
ssh -i ~/.ssh/pokerhubs root@<IP>
# на сервере
curl -fsSL https://raw.githubusercontent.com/MansurCyberDev/PokerHubs/main/deploy/bootstrap.sh -o bootstrap.sh
bash bootstrap.sh            # пакеты, пользователи, venv, systemd, ufw, fail2ban, SSH только по ключам
nano /etc/pokerhubs/pokerhubs.env   # POKER_BOT_TOKEN, POKER_ADMIN_IDS
systemctl start pokerhubs && journalctl -u pokerhubs -f
```

`bootstrap.sh` откажется работать, если у root нет SSH-ключа (иначе после отключения паролей вы потеряете доступ).

## Автодеплой из GitHub

После зелёного CI на `main` workflow `Deploy` заходит на сервер пользователем `deploy` и запускает
`deploy/deploy.sh <sha>`: бэкап базы с аудитом фишек, переключение на коммит, `pip install`, перезапуск,
проверка `/health`. Если бот не поднялся за 40 секунд, скрипт сам откатывается на предыдущий коммит.

Настройка один раз:

```bash
# на ноутбуке: отдельный ключ только для деплоя
ssh-keygen -t ed25519 -C github-deploy -f ~/.ssh/pokerhubs_deploy -N ""
# на сервере (root): ключ может только запускать deploy.sh
install -d -o deploy -g deploy -m 700 /home/deploy/.ssh
echo 'command="/opt/pokerhubs/deploy/deploy.sh",no-port-forwarding,no-agent-forwarding,no-X11-forwarding,no-pty <содержимое pokerhubs_deploy.pub>' \
  >> /home/deploy/.ssh/authorized_keys
chown deploy: /home/deploy/.ssh/authorized_keys && chmod 600 /home/deploy/.ssh/authorized_keys
```

В GitHub: Settings → Environments → `production` → Environment secrets. Секреты окружения имеют приоритет над одноимёнными repository secrets.

| Секрет | Значение |
|---|---|
| `DEPLOY_HOST` | IP сервера |
| `DEPLOY_SSH_KEY_B64` | Однострочный base64 приватного ключа, сформированный командой ниже (рекомендуется) |
| `DEPLOY_SSH_KEY` | резервный вариант: полное содержимое приватного ключа с заголовками `BEGIN/END OPENSSH PRIVATE KEY` |
| `DEPLOY_KNOWN_HOSTS` | вывод `ssh-keyscan -t ed25519 <IP>` (сверить отпечаток с `ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub` на сервере) |

```bash
base64 < ~/.ssh/pokerhubs_deploy | tr -d '\n'
```

Задайте секреты в окружении `production`. Workflow нормализует CRLF и буквальные `\\n`, затем безопасно проверяет ключ до SSH-подключения и выводит причину отказа без содержимого ключа. Ключ должен быть отдельным, без passphrase, и соответствовать публичному ключу в `/home/deploy/.ssh/authorized_keys`. После замены секрета запустите Actions → Deploy → Run workflow.

Пока `DEPLOY_HOST` не задан, job пропускается. Ручной запуск: Actions → Deploy → Run workflow.
Ручной деплой на сервере: `sudo -u deploy /opt/pokerhubs/deploy/deploy.sh` (последний `main`).

## Вариант 2: systemd (вручную)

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

**Версия с общими столами меняет схему (v4 → v5).** Миграция только добавляет таблицы и столбцы и
пересоздаёт один индекс, данные не переписываются. Но предыдущий код откажется стартовать на базе v5, поэтому
автоматический откат `deploy.sh` (только смена коммита) после этой миграции не поднимет бота: откатывайтесь
вручную с восстановлением бэкапа, который `deploy.sh` делает перед обновлением. Выключить новую функцию без
отката: `POKER_PUBLIC_TABLES=0` и перезапуск.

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
