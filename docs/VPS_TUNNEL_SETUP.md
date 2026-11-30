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
sudo ss -ltnp | grep ':18080\b' || echo "18080 свободен"
sudo ufw status 2>/dev/null; sudo firewall-cmd --list-all 2>/dev/null; sudo nft list ruleset 2>/dev/null | head -50
curl -4 -s https://ifconfig.me; echo
```

- Нужен OpenSSH **7.8 или новее**: с этой версии поддерживается `permitlisten`.
- Если порты 80 или 443 заняты (nginx, apache, другой Caddy), **остановись** и сообщи, чем они
  заняты. Владелец пришлёт вариант через существующий веб-сервер.
- Проверь, разрешены ли входящие 80/tcp и 443/tcp в файрволе сервера и в панели хостера. Если нет,
  открой **только** их.

## Шаг 2. Пользователь туннеля

```bash
sudo useradd --create-home --shell /usr/sbin/nologin feelings-tunnel
sudo install -d -m 700 -o feelings-tunnel -g feelings-tunnel /home/feelings-tunnel/.ssh
sudo install -m 600 -o feelings-tunnel -g feelings-tunnel /dev/null /home/feelings-tunnel/.ssh/authorized_keys
```

Ключ добавляется на шаге 5, когда владелец пришлёт публичную часть.

## Шаг 3. Проверка sshd

```bash
sudo sshd -T | grep -Ei '^(allowtcpforwarding|gatewayports|allowusers|allowgroups|port) '
```

- `allowtcpforwarding` должен быть `yes`, или хотя бы `remote`.
- `gatewayports` должен быть `no`: туннель тогда слушает только 127.0.0.1.
- Если задан `AllowUsers` или `AllowGroups`, добавь в него `feelings-tunnel` (в файле
  `/etc/ssh/sshd_config` или в `sshd_config.d/`).

Допиши **в самый конец** `/etc/ssh/sshd_config` блок для пользователя туннеля. Именно в конец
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
sudo sshd -T -C user=feelings-tunnel,host=pc,addr=192.0.2.1 | grep -Ei '^(allowtcpforwarding|permitopen|permitlisten|gatewayports|clientaliveinterval|forcecommand) '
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

Запиши `/etc/caddy/Caddyfile`. Вместо `<IP>` подставь внешний IPv4. Сначала включи **тестовый**
центр сертификации Let's Encrypt (staging): так ошибки настройки не упрутся в лимиты боевого.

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
  что выпущен **боевой** сертификат.
- Ответ **502** по адресу `https://<IP>/` — это нормально, пока ПК не подключил туннель.
- Если Caddy пишет, что IP-идентификаторы не поддерживаются, пришли владельцу версию Caddy и
  текст ошибки.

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
3. Строку для `known_hosts`: вывод `ssh-keyscan -t ed25519 -p <порт ssh> <IP>`.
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
sudo systemctl disable --now caddy                       # если Caddy ставился только для этого
sudo userdel -r feelings-tunnel                          # пользователь туннеля и его ключ
# изменения sshd и файрвола — вернуть по записям из шага 6, п.7
```

## Переход на домен позже

В `Caddyfile` замени `<IP>` на домен (в адресе сайта и в `default_sni`). Блок `tls` можно
оставить как есть или убрать: для домена Caddy и сам выпустит обычный сертификат. Затем выполни
`validate` и `reload`. Туннель и пользователь остаются как есть.

Справочные шаблоны с переменными — в `infra/tunnel/vps/` (`Caddyfile`,
`sshd_config-feelings-tunnel.conf`, `authorized_keys.example`, вариант для занятых 80/443 —
`nginx-acme.conf.example`).
