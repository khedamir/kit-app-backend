# Деплой KIT на kitsom.ru

На Linux VPS работают Caddy, React/Nginx, Flask/Gunicorn и PostgreSQL. Оба
репозитория собирают образы в GitHub Actions и публикуют их в GHCR. VPS
запускает точную версию образа по digest. GitHub Actions собирает образы
для Linux VPS с архитектурой `x86_64`.

## Первый запуск

1. Проверьте публичный IPv4 и архитектуру VPS (`uname -m`). Установите
   [Docker Engine и Compose plugin](https://docs.docker.com/engine/install/).
   Для блокировки параллельных выкладок скрипт использует `flock` из `util-linux`.
   Для Caddy нужны свободные TCP-порты 80 и 443. В DNS для `kitsom.ru`
   укажите A-запись `@` с IPv4 VPS. Запись AAAA нужна только при рабочем
   публичном IPv6, который указывает на этот же сервер.
2. Создайте на VPS пользователя `kit-deploy` с доступом к Docker, а
   каталог `/opt/kit-app` передайте ему в управление. Скопируйте в каталог
   `compose.yaml`, `Caddyfile`, `deploy.sh`, `.env.example` и
   `backend.env.example` из этой папки. Пример подготовки на чистом VPS
   Ubuntu/Debian от администратора:

   ~~~bash
   sudo adduser --disabled-password --gecos "" kit-deploy
   sudo usermod -aG docker kit-deploy
   sudo install -d -m 0750 -o kit-deploy -g kit-deploy /opt/kit-app
   ~~~

3. Под пользователем `kit-deploy` создайте конфигурацию. Команды рассчитаны
   на первый запуск с пустой базой. Для действующей установки сохраните
   имеющиеся файлы и пароли.

   ~~~bash
   cd /opt/kit-app
   umask 077
   postgres_password=$(openssl rand -hex 32)
   jwt_secret=$(openssl rand -hex 32)
   sed "s/replace_with_openssl_rand_hex_32/$postgres_password/" .env.example > .env
   sed -e "s/replace_with_same_postgres_password/$postgres_password/" \
       -e "s/replace_with_a_different_openssl_rand_hex_32/$jwt_secret/" \
       backend.env.example > backend.env
   unset postgres_password jwt_secret
   docker compose config --quiet
   docker compose up -d caddy
   ~~~

   Для регистрации и синхронизации заполните SMTP и параметры журнала в
   `backend.env`. Если на VPS будет недоступен SQL Server колледжа, для
   задач начисления баллов потребуется доступный внутренний HTTP-сервис
   журнала, указанный в `JOURNAL_API_BASE_URL`.

4. Workflow скачивает свой образ из GHCR с временным `GITHUB_TOKEN`.
   Разрешение `packages: read` действует на этапе выкладки. Скрипт хранит
   Docker-конфигурацию с этим токеном во временном каталоге до конца релиза.
5. Создайте по отдельному ключу Ed25519 для каждого workflow. В
   `~kit-deploy/.ssh/authorized_keys` запишите публичные ключи с ограничением
   команды, по одной строке на ключ. Права на каталог `.ssh` — `700`,
   на `authorized_keys` — `600`, владелец — `kit-deploy`.

   ~~~text
   restrict,command="/bin/bash /opt/kit-app/deploy.sh frontend" ssh-ed25519 FRONTEND_PUBLIC_KEY
   restrict,command="/bin/bash /opt/kit-app/deploy.sh backend" ssh-ed25519 BACKEND_PUBLIC_KEY
   ~~~

6. В обоих репозиториях откройте **Settings → Secrets and variables →
   Actions** и задайте:

   | Тип | Имя | Значение |
   | --- | --- | --- |
   | Variable | `VPS_HOST` | Публичный IPv4 VPS |
   | Variable | `VPS_PORT` | Нужен при порте SSH, отличном от 22 |
   | Variable | `VPS_USER` | По умолчанию `kit-deploy` |
   | Secret | `VPS_SSH_KEY` | Приватный ключ соответствующего workflow |
   | Secret | `VPS_KNOWN_HOSTS` | Строка с публичным SSH-ключом самого VPS |

   Строку для `VPS_KNOWN_HOSTS` получите из доверенной консоли VPS:

   ~~~bash
   awk '{print "kit-app-vps", $1, $2}' /etc/ssh/ssh_host_ed25519_key.pub
   ~~~

7. Влейте workflow в `main` сначала в backend, затем во frontend.
   На чистой базе backend применит все миграции. Для повторного запуска
   выберите **Actions → Deploy backend/frontend → Run workflow → main**.
   Параметр `publish_only` позволяет проверить сборку и публикацию без SSH.

   ~~~bash
   curl -fsS https://kitsom.ru/
   curl -fsS https://kitsom.ru/login
   curl -fsS https://kitsom.ru/api/v1/ready
   ~~~

   Для заполнения справочников чистой базы используйте существующие
   скрипты из репозитория backend:

   ~~~bash
   docker compose exec -T -e SCHEDULER_ENABLED=false backend flask --app wsgi shell <<'PY'
   from pathlib import Path
   exec(Path("/app/seed_data.py").read_text(encoding="utf-8"))
   exec(Path("/app/seed_point_categories.py").read_text(encoding="utf-8"))
   PY
   ~~~

## Обновления и откат

После каждого push в `main` соответствующий workflow проверяет контейнер,
публикует образ и обновляет свой сервис. Состояние релизов хранится в
`/opt/kit-app/.state`. При смене схемы PostgreSQL скрипт создаёт копию базы
в `/opt/kit-app/backups` перед миграцией. Совместимые со старой версией
миграции позволяют оставить текущий backend работающим до старта нового.
Храните отдельные копии базы и тома `uploads` вне VPS.

На сервере от пользователя `kit-deploy` можно вернуть предшествующий образ:

~~~bash
cd /opt/kit-app
bash deploy.sh frontend rollback
bash deploy.sh backend rollback
docker compose ps
~~~

Backend можно автоматически вернуть, когда запущенная база соответствует
миграциям предыдущего образа. Если схема уже изменилась и новый контейнер
не прошёл проверку, скрипт останавливает его и оставляет копию базы.
В этом случае используйте исправляющий релиз либо согласованное
восстановление схемы и данных. Восстановление из копии возвращает базу к
моменту её создания.

Если образ для ручного отката был удалён с VPS, войдите в GHCR от имени
`kit-deploy` с токеном, у которого есть доступ на чтение пакета.

Изменения `compose.yaml`, `Caddyfile` и `deploy.sh` обновляются на VPS
отдельно. После изменения Caddyfile примените конфигурацию командой
`docker compose exec caddy caddy reload --config /etc/caddy/Caddyfile --adapter caddyfile`.
