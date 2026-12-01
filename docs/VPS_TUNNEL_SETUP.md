# Задание для агента на VPS: точка выхода в сеть для «Чувства AI»

> Вставь этот файл агенту на VPS целиком. Секретов здесь нет. Между ПК и VPS передаётся только
> **публичный** ключ туннеля.

## Цель

Сделать этот VPS точкой выхода в интернет для тестового проекта. Сам проект целиком работает на ПК владельца
под Windows 11 в Docker Desktop.

```
Telegram ──HTTPS──▶ VPS: Caddy, сертификат Let's Encrypt на IP
                     │  reverse_proxy → 127.0.0.1:18080
                     ◀══ обратный SSH-туннель, его открывает ПК ══ ПК владельца
```

- ПК сам подключается к VPS по SSH и открывает обратный порт `127.0.0.1:18080`.
- VPS принимает HTTPS на внешнем IP и пересылает запросы в этот порт.
- На VPS **нет** данных проекта, базы, токенов и ключей.

## Правила

- Существующие сервисы, сайты и настройки не трогай. Если что-то мешает (заняты порты, конфликт
  конфигураций), остановись и сообщи владельцу.
- Порт 18080 наружу **не открывать** ни в файрволе, ни в панели хостера.
- Перед каждым `reload` проверяй конфиг. Подключение по SSH не обрывай: сам sshd не перезапускай,
  только `reload` после успешного `sshd -t`.

## Фиксированные параметры

| Параметр | Значение |
| --- | --- |
| Пользователь туннеля | `feelings-tunnel`, без входа в консоль (`/usr/sbin/nologin`) |
| Порт туннеля на VPS | `127.0.0.1:18080`, только локальный интерфейс |
| Внешние порты | 80 и 443: нужны для выпуска сертификата и для HTTPS |
| Веб-сервер | Caddy версии 2.10 или новее (поддержка сертификатов на IP и профиля `shortlived`) |
| Сертификат | Let's Encrypt на IP, профиль `shortlived`, около 6 дней; Caddy продлевает сам |

## Шаг 1. Разведка, ничего не меняя

Собери и отправь владельцу:

```bash
cat /etc/os-release | head -3
ssh -V
sudo ss -ltnp | grep -E ':(80|443)\b' || echo "80/443 свободны"
sudo ss -lunp | grep -E ':443\b' || echo "443/udp свободен"
sudo ss -ltnp | grep ':18080\b' || echo "18080 свободен"
ip -4 -br addr
sudo ufw status 2>/dev/null; sudo firewall-cmd --list-all 2>/dev/null; sudo nft list ruleset 2>/dev/null | head -50
curl -4 -s https://ifconfig.me; echo
```

- Нужен OpenSSH **7.8 или новее**: с этой версии поддерживается `permitlisten`.
- Если порты 80 или 443 заняты на **всех** адресах (`0.0.0.0:443`, `*:443`, `[::]:443`) или на
  внешнем IP (nginx, apache, другой Caddy), **остановись** и сообщи, чем они заняты. Владелец
  пришлёт вариант через существующий веб-сервер (раздел «Если 80/443 заняты nginx»).
- Если 80 или 443 заняты только на **другом** конкретном адресе (например, Tailscale слушает 443 на
  своём адресе tailnet), это не помеха: Caddy будет слушать только внешний адрес — директива
  `bind` на шаге 4 («Если 443 занят на другом адресе»). Пришли владельцу вывод `ss` и `ip`.
- `ip -4 -br addr` показывает, назначен ли внешний IPv4 интерфейсу VPS. У некоторых хостеров
  внешний адрес — NAT, и на интерфейсе только частный адрес; сообщи владельцу, какой случай.
- Проверь, разрешены ли входящие 80/tcp и 443/tcp в файрволе сервера и в панели хостера. Если нет,
  открой **только** их.

## Шаг 2. Пользователь туннеля

```bash
sudo useradd --create-home --shell /usr/sbin/nologin feelings-tunnel
sudo usermod -p '*' feelings-tunnel      # см. ниже
sudo install -d -m 700 -o feelings-tunnel -g feelings-tunnel /home/feelings-tunnel/.ssh
sudo install -m 600 -o feelings-tunnel -g feelings-tunnel /dev/null /home/feelings-tunnel/.ssh/authorized_keys
```

`useradd` без пароля ставит в `/etc/shadow` признак блокировки `!`. Если в sshd `UsePAM no`
(Alpine, усиленные образы), sshd отказывает такой учётной записи и при входе по ключу.
`usermod -p '*'` снимает блокировку, но пароль по-прежнему недействителен: вход возможен только по
ключу. Проверка: `sudo passwd -S feelings-tunnel` — статус не `L`.

Ключ добавляется на шаге 5, когда владелец пришлёт публичную часть.

## Шаг 3. Проверка sshd

```bash
sudo sshd -T | grep -Ei '^(allowtcpforwarding|gatewayports|disableforwarding|allowusers|allowgroups|usepam|port) '
```

- Глобальные `AllowTcpForwarding` и `GatewayPorts` **не меняй**, какими бы они ни были: блок
  `Match` ниже задаёт их для `feelings-tunnel` сам, у остальных пользователей всё остаётся как
  было. Пересылку портов для всех не включай.
- `disableforwarding` должен быть `no`. Если он `yes`, **остановись** и сообщи владельцу: эта
  настройка запрещает пересылку всем, и блок `Match` её не отменяет.
- Если задан `AllowUsers` или `AllowGroups`, добавь в него `feelings-tunnel` (в файле
  `/etc/ssh/sshd_config` или в `sshd_config.d/`).
- `usepam no` — убедись, что шаг 2 (`usermod -p '*'`) выполнен.

Сохрани копию: `sudo cp -a /etc/ssh/sshd_config /etc/ssh/sshd_config.before-feelings`. Затем допиши
**в самый конец** `/etc/ssh/sshd_config` блок для пользователя туннеля. Именно в конец
основного файла, не в `sshd_config.d/`: блок `Match` во включаемом файле может захватить общие
параметры, которые идут после него.

```
Match User feelings-tunnel
	AllowTcpForwarding remote
	PermitOpen none
	PermitListen 127.0.0.1:18080
	GatewayPorts no
	PermitTTY no
	X11Forwarding no
	AllowAgentForwarding no
	AllowStreamLocalForwarding no
	PermitTunnel no
	PasswordAuthentication no
	ClientAliveInterval 15
	ClientAliveCountMax 3
	ForceCommand /bin/false
```

Зачем этот блок:
- `AllowTcpForwarding remote` и `PermitOpen none` запрещают прямые пробросы (`-L`). Ограничение
  `port-forwarding` в authorized_keys их бы разрешило. Без блока утёкший ключ позволил бы ходить к
  локальным сервисам VPS или использовать VPS как прокси.
- `ClientAliveInterval` и `ClientAliveCountMax`: при обрыве связи с ПК (сон, смена сети) sshd
  замечает его примерно за 45 секунд и освобождает порт 18080. Без этого старое подключение держит
  порт часами, и новый туннель получает `remote port forwarding failed`.

Проверка и применение:

```bash
sudo sshd -t
sudo sshd -T -C user=feelings-tunnel,host=pc,addr=192.0.2.1 | grep -Ei '^(allowtcpforwarding|disableforwarding|permitopen|permitlisten|gatewayports|clientaliveinterval|forcecommand) '
sudo sshd -T -C user=root,host=pc,addr=192.0.2.1 | grep -Ei '^allowtcpforwarding '   # у остальных — как было
sudo systemctl reload ssh    # на некоторых системах служба называется sshd
```

Другие параметры sshd не меняй.

## Шаг 4. Caddy

Установка из официального репозитория. Это для Debian и Ubuntu; для другой ОС возьми
инструкцию с caddyserver.com/docs/install:

```bash
sudo apt install -y debian-keyring debian-archive-keyring apt-transport-https curl
curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' | sudo gpg --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' | sudo tee /etc/apt/sources.list.d/caddy-stable.list
sudo apt update && sudo apt install -y caddy
caddy version   # нужна 2.10 или новее
```

Запиши `/etc/caddy/Caddyfile`. Вместо `<IP>` подставь внешний IPv4 (в двух местах: `default_sni` и
адрес сайта). Сначала включи **тестовый** центр сертификации Let's Encrypt (staging): так ошибки
настройки не упрутся в лимиты боевого. Переменных окружения в этом файле нет: всё, что позже
меняется (адрес, каталог ACME, порты, `bind`), правится прямо в нём. Справочная копия этого текста
с адресом 203.0.113.10 — `infra/tunnel/vps/Caddyfile` в репозитории проекта.

```caddyfile
{
	# Журнал без адресов запросов и заголовков: в них токены приглашений и секрет вебхука
	# (502 при выключенном ПК пишется в журнал ошибок).
	log default {
		output stderr
		format filter {
			wrap json
			fields {
				request>uri delete
				request>headers delete
				request>remote_ip ip_mask {
					ipv4 24
					ipv6 48
				}
				request>client_ip ip_mask {
					ipv4 24
					ipv6 48
				}
			}
		}
	}
	default_sni <IP>
}

<IP> {
	# Только если 80/443 уже слушает другой процесс на другом адресе (ниже, «Если 443 занят на
	# другом адресе»): раскомментировать и указать адрес из `ip -4 -br addr`.
	# bind <IP>

	# Для IP нужен явный issuer acme: иначе Caddy считает IP внутренним и выдаёт свой
	# недоверенный сертификат.
	tls {
		issuer acme {
			dir https://acme-staging-v02.api.letsencrypt.org/directory
			profile shortlived
		}
	}

	request_body {
		max_size 22MiB
	}
	header -Server

	# Ответ агента идёт потоком (SSE), поэтому без буферизации.
	reverse_proxy 127.0.0.1:18080 {
		flush_interval -1
	}
}
```

Заголовки безопасности и сжатие ставит Caddy на ПК, здесь их не добавляй.

Если на шаге 1 выяснилось, что 80 или 443 заняты на другом конкретном адресе, **до запуска** Caddy
выполни п.1–2 подраздела «Если 443 занят на другом адресе» ниже: без `bind` Caddy попытается
слушать все адреса и не запустится.

Затем:

```bash
sudo caddy validate --config /etc/caddy/Caddyfile
sudo systemctl enable --now caddy
sudo systemctl reload caddy
journalctl -u caddy -n 80 --no-pager | grep -Ei 'certificate|obtain|error'
```

- В журнале должно быть сообщение о выпущенном сертификате staging для IP.
- Если staging выпустил сертификат, замени строку `dir https://acme-staging-…` на
  `dir https://acme-v02.api.letsencrypt.org/directory`, выполни `validate` и `reload` и убедись,
  что выпущен **боевой** сертификат: в `openssl s_client … | openssl x509 -noout -issuer` нет
  слова `STAGING`.
- Если после `reload` Caddy продолжает отдавать staging-сертификат: Caddy берёт из хранилища
  любой ещё действующий сертификат на этот адрес, от какого бы центра он ни был. Удали из
  хранилища только каталог staging (`sudo find /var/lib/caddy -type d -name
  'acme-staging-v02.api.letsencrypt.org-directory'` — проверить путь, затем `sudo rm -rf` его) и
  выполни `sudo systemctl restart caddy`; либо задай боевому выпуску отдельное хранилище
  (`storage file_system /var/lib/caddy/production-storage` в общем блоке, каталог `caddy:caddy`,
  права 700) и перезапусти Caddy. Так проверено на живом VPS с Caddy 2.11.
- Ответ **502** по адресу `https://<IP>/` — это нормально, пока ПК не подключил туннель.
- Если Caddy пишет, что IP-идентификаторы не поддерживаются, пришли владельцу версию Caddy и
  текст ошибки.

Проверка адресов, которые слушает Caddy:

```bash
sudo ss -ltnp | grep caddy      # без bind: *:80 и *:443; 127.0.0.1:2019 — админ-интерфейс
sudo ss -lunp | grep caddy      # 443/udp (HTTP/3)
```

Админ-интерфейс Caddy должен слушать только `127.0.0.1:2019` (или `[::1]:2019`). Если он на
другом адресе, остановись и сообщи владельцу.

### Если 443 занят на другом адресе (Tailscale и т. п.)

Если на шаге 1 порт 80 или 443 занят только на другом конкретном адресе, Caddy не должен слушать
все адреса. Тогда:

1. Убедись, что внешний IPv4 назначен интерфейсу: `ip -4 -br addr | grep -F ' <IP>/'`. Если
   строки нет (внешний адрес — NAT хостера), **остановись** и сообщи владельцу вывод
   `ip -4 -br addr`: в `bind` тогда нужен частный адрес основного интерфейса, и это решает владелец.
2. В `/etc/caddy/Caddyfile` в блоке сайта раскомментируй строку `bind <IP>` (с тем же внешним IP).
3. `sudo caddy validate --config /etc/caddy/Caddyfile`, затем `sudo systemctl reload caddy`.
   Если Caddy уже не мог запуститься из-за занятого порта, вместо `reload` —
   `sudo systemctl restart caddy`.
4. Проверка:

   ```bash
   sudo ss -ltnp | grep caddy   # только <IP>:80, <IP>:443 и 127.0.0.1:2019
   sudo ss -lunp | grep caddy   # только <IP>:443
   ```

   Ни одной строки с `*:80`, `*:443`, `0.0.0.0:`, `[::]:` у Caddy быть не должно. Автоматическая
   переадресация HTTP→HTTPS и проверка Let's Encrypt (http-01) с `bind` тоже слушают только
   `<IP>:80`: это проверено на Caddy 2.10.0. Другой процесс на своём адресе по-прежнему слушает
   свой 443.

## Шаг 5. Ключ туннеля (когда владелец пришлёт публичный ключ)

Владелец пришлёт строку вида `ssh-ed25519 AAAA… feelings-tunnel`. Добавь её в
`/home/feelings-tunnel/.ssh/authorized_keys` **одной строкой**, с ограничениями впереди:

```
restrict,port-forwarding,permitlisten="127.0.0.1:18080",command="/bin/false" ssh-ed25519 AAAA… feelings-tunnel
```

С таким ключом можно только открыть обратный порт `127.0.0.1:18080`. Консоли, других портов,
проброса агента и X11 у него нет.

```bash
sudo chown feelings-tunnel:feelings-tunnel /home/feelings-tunnel/.ssh/authorized_keys
sudo chmod 600 /home/feelings-tunnel/.ssh/authorized_keys
```

## Шаг 6. Что отправить владельцу

Отправь владельцу:

1. Внешний IPv4.
2. Порт SSH.
3. Строку для `known_hosts`:

   ```bash
   ssh-keyscan -t ed25519 -p <порт ssh> <IP>
   ```

   Если вывод пустой (у хостера NAT, и VPS не достаёт до собственного внешнего адреса), возьми
   ключ через локальный адрес и замени в строке `127.0.0.1` на внешний IP:

   ```bash
   ssh-keyscan -t ed25519 -p <порт ssh> 127.0.0.1 2>/dev/null | sed -e 's/^127\.0\.0\.1 /<IP> /' -e 's/^\[127\.0\.0\.1\]:/[<IP>]:/'
   ```

   Строка должна начинаться с `<IP> ssh-ed25519` (порт 22) или с `[<IP>]:<порт> ssh-ed25519`.
   Ключ сервера один и тот же для любого адреса, а отпечаток из п.4 владелец всё равно сверяет.
4. Отпечаток ключа сервера, чтобы владелец сверил его со строкой из п.3: вывод
   `ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub`.
5. Версии ОС, OpenSSH и Caddy.
6. Результат выпуска сертификата: staging и боевого.
7. Что менялось в файрволе и sshd, если менялось.

Приватные ключи, пароли и содержимое `/etc/ssh/*_key` **не отправлять**.

## Шаг 7. Проверка после подключения ПК

```bash
sudo ss -ltnp | grep 18080            # только 127.0.0.1:18080, процесс sshd
curl -sI https://<IP>/ | head -1      # 200, а не 502
journalctl -u ssh -n 20 --no-pager | grep feelings-tunnel
```

С другой машины проверь, что порт 18080 снаружи **недоступен**: `nc -vz <IP> 18080` должен
завершиться ошибкой.

## Откат

```bash
sudo pkill -u feelings-tunnel || true    # оборвать подключение туннеля: иначе userdel откажет
sudo userdel -r feelings-tunnel          # пользователь туннеля и его ключ
sudo systemctl disable --now caddy       # только если Caddy ставился для этого проекта
```

Затем в `/etc/ssh/sshd_config` удали блок, дописанный на шаге 3: от строки
`Match User feelings-tunnel` до конца файла (копия до изменений —
`/etc/ssh/sshd_config.before-feelings`). Если на шаге 3 `feelings-tunnel` добавлялся в
`AllowUsers`/`AllowGroups`, убери его и оттуда. Затем `sudo sshd -t` и `sudo systemctl reload ssh`.
Изменения файрвола верни по записям из шага 6, п.7.

## Переход на домен позже

По указанию владельца, когда DNS-запись `A домен → <IP>` уже действует. В `/etc/caddy/Caddyfile`
замени IP на домен в двух местах: в адресе сайта и в `default_sni`. Строку `bind`, если она
включена, не меняй: в ней адрес интерфейса, а не имя сайта. Блок `tls` можно оставить как есть
(профиль `shortlived` годится и для домена) или убрать: для домена Caddy сам выпустит обычный
сертификат. Затем `sudo caddy validate --config /etc/caddy/Caddyfile` и
`sudo systemctl reload caddy`. Туннель и пользователь остаются как есть.

## Если 80/443 заняты nginx

Только по указанию владельца, на живом VPS этот вариант не проверялся. nginx остаётся на 80/443 и
передаёт в Caddy только проверку Let's Encrypt (http-01 всегда приходит на порт 80); Caddy
принимает HTTPS на 8443 (Telegram разрешает вебхуки на 443, 80, 88 и 8443).

1. В `/etc/caddy/Caddyfile` в общий блок (первый `{ … }`, после `default_sni`) добавь две строки:

   ```
   http_port 8081
   https_port 8443
   ```

2. В `server {}` nginx, который отвечает на порт 80 для этого IP (обычно `default_server`), добавь
   блок `location` из `infra/tunnel/vps/nginx-acme.conf.example` (передача
   `/.well-known/acme-challenge/` на `127.0.0.1:8081`). `sudo nginx -t`, `sudo systemctl reload nginx`.
3. `sudo caddy validate --config /etc/caddy/Caddyfile`, `sudo systemctl reload caddy`.
4. В файрволе открой 8443/tcp. Порт 8081 наружу **не открывать**.

Владелец на ПК укажет адрес `<IP>:8443`.

## Справочные файлы

В репозитории проекта, каталог `infra/tunnel/vps/`: `Caddyfile` (тот же текст, что на шаге 4, с
адресом 203.0.113.10), `sshd_config-feelings-tunnel.conf` (тот же блок, что на шаге 3),
`authorized_keys.example`, `nginx-acme.conf.example`. Если они расходятся с этим документом,
действует этот документ.
