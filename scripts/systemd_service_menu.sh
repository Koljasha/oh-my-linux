#!/usr/bin/env bash
#
# systemd_service_menu.sh — универсальный пульт для одного systemd-сервиса.
# Требуется bash 4+.
#
# Копируйте файл под каждый сервис и правьте блок «Настройка»:
# SERVICE_TITLE — человекочитаемое имя, SERVICE_NAME — юнит,
# SERVICE_SCOPE — user (systemctl --user) или global (через sudo).
# Для global sudo подставляется сам и спрашивается на старте;
# нужен sudo-пользователь, root не обязателен.
# Управление: нажатие одной цифры сразу выбирает пункт, без Enter;
# 0 или любая другая клавиша — выход.
# После запуска/перезапуска/остановки показывается статус и скрипт выходит; после логов меню возвращается.
#
#   ./systemd_service_menu.sh          # интерактивное меню
#   ./systemd_service_menu.sh --help   # справка
#
# ── Sudoers (только для SERVICE_SCOPE=global) ─────
# Под sudo выполняются ровно эти команды:
#   systemctl start|stop|restart <unit>
#   journalctl -u <unit> -n <LOG_LINES> --no-pager
# show/is-enabled читаются без sudo; sudo -v — проверка кэша, отдельного
# правила в sudoers не требует.
# Пример /etc/sudoers.d/systemd-service-menu (myuser — ваш логин):
#   myuser ALL=(root) NOPASSWD: /usr/bin/systemctl start my-service.service, \
#       /usr/bin/systemctl stop my-service.service, \
#       /usr/bin/systemctl restart my-service.service, \
#       /usr/bin/journalctl -u my-service.service *
# Пути к бинарникам уточните: command -v systemctl journalctl.
# «*» в правиле journalctl покрывает меняющийся -n N и ограничено одним
# юнитом. Правьте через visudo -f /etc/sudoers.d/systemd-service-menu.

set -u

# ── Настройка ─────────────────────────────────────
SERVICE_TITLE="CHANGEME"          # замените на название сервиса для человека
SERVICE_NAME="my-service.service" # полное имя юнита с .service, шаблоны foo@bar.service допустимы
SERVICE_SCOPE="user"              # user | global
LOG_LINES=10                      # сколько строк лога показывать

# ── Цвета и clear (только в интерактивном терминале) ──
INTERACTIVE_TTY=false
if [[ -t 1 ]] && [[ -z "${NO_COLOR:-}" ]] && [[ "${TERM:-}" != dumb ]]; then
    INTERACTIVE_TTY=true
fi

if [[ "$INTERACTIVE_TTY" == true ]]; then
    CLR_RESET=$'\033[0m'
    CLR_GREEN=$'\033[1;32m'
    CLR_RED=$'\033[1;31m'
    CLR_YELLOW=$'\033[1;33m'
    CLR_CYAN=$'\033[1;36m'
    CLR_DIM=$'\033[2m'
else
    CLR_RESET='' CLR_GREEN='' CLR_RED='' CLR_YELLOW='' CLR_CYAN='' CLR_DIM=''
fi

# ── Справка ───────────────────────────────────────
usage() {
    cat <<EOF
Универсальный пульт для systemd-сервиса (bash 4+).

Настройка — в шапке скрипта: SERVICE_TITLE, SERVICE_NAME,
SERVICE_SCOPE (user | global), LOG_LINES.

Управление: нажатие одной цифры сразу выбирает пункт, без Enter;
0 или любая другая клавиша — выход.
После запуска/перезапуска/остановки показывается статус и скрипт выходит; после логов меню возвращается.
Для global: sudo спрашивается на старте; при истечении sudo-таймаута
пароль может быть запрошен снова. Нужен sudo-пользователь, root не обязателен.

Коды возврата: 1 — юнит не найден, 2 — конфиг/использование, 3 — среда/sudo.

Использование:
  ${0##*/}           интерактивное меню
  ${0##*/} --help    эта справка
EOF
}

case "${1:-}" in
-h | --help)
    usage
    exit 0
    ;;
"") ;;
*)
    printf 'Неизвестный аргумент: %s\n\n' "$1" >&2
    usage >&2
    exit 2
    ;;
esac

if [[ -z "$SERVICE_NAME" ]]; then
    echo "Ошибка: в шапке не задан SERVICE_NAME" >&2
    exit 2
fi

if [[ "$SERVICE_NAME" =~ ^- || "$SERVICE_NAME" =~ [[:space:]/] ]]; then
    echo -e "  ${CLR_RED}Ошибка: некорректный SERVICE_NAME в шапке${CLR_RESET}" >&2
    exit 2
fi

if [[ ! "$SERVICE_SCOPE" =~ ^(user|global)$ ]]; then
    printf 'Ошибка: SERVICE_SCOPE=%s, допустимо user или global\n' "$SERVICE_SCOPE" >&2
    exit 2
fi

[[ "$LOG_LINES" =~ ^[0-9]+$ ]] || LOG_LINES=10
((LOG_LINES < 1)) && LOG_LINES=1
((LOG_LINES > 200)) && LOG_LINES=200

if [[ ! -t 0 ]]; then
    echo -e "  ${CLR_RED}Нужен интерактивный терминал (stdin не tty)${CLR_RESET}" >&2
    exit 2
fi

# ── Команды под нужный скоуп ──────────────────────
CTL=(systemctl)
READ=(systemctl)
JOURNAL=(journalctl)
if [[ "$SERVICE_SCOPE" == "global" ]]; then
    if ((EUID != 0)); then
        CTL=(sudo systemctl)
        JOURNAL=(sudo journalctl)
    fi
else
    CTL+=(--user)
    READ+=(--user)
    JOURNAL+=(--user)
fi

# ── Проверки на старте ────────────────────────────
if [[ "$SERVICE_SCOPE" == "global" ]] && ((EUID != 0)) && [[ -z "$(command -v sudo)" ]]; then
    echo -e "  ${CLR_RED}Нужен sudo (или запустите от root)${CLR_RESET}" >&2
    exit 3
fi

load_state=$("${READ[@]}" show "$SERVICE_NAME" --property=LoadState 2>/dev/null | sed -n 's/^LoadState=//p')
if [[ -z "$load_state" ]]; then
    if [[ "$SERVICE_SCOPE" == "user" ]]; then
        echo -e "  ${CLR_RED}Нет пользовательского systemd (сессия не найдена?)${CLR_RESET}" >&2
    else
        echo -e "  ${CLR_RED}systemd недоступен${CLR_RESET}" >&2
    fi
    exit 3
fi
if [[ "$load_state" == "not-found" ]]; then
    echo -e "  ${CLR_RED}Юнит не найден, проверьте SERVICE_NAME в шапке${CLR_RESET}" >&2
    exit 1
fi

if [[ "$SERVICE_SCOPE" == "global" ]] && ((EUID != 0)); then
    echo -e "  ${CLR_DIM}Проверяю sudo…${CLR_RESET}"
    if ! sudo -v; then
        echo -e "  ${CLR_RED}Нужен sudo (пароль не принят)${CLR_RESET}" >&2
        exit 3
    fi
fi

# ── Статус systemd ────────────────────────────────
get_state() {
    "${READ[@]}" show "$SERVICE_NAME" --property=ActiveState 2>/dev/null | sed -n 's/^ActiveState=//p'
}

get_enabled() {
    "${READ[@]}" is-enabled "$SERVICE_NAME" 2>/dev/null
}

state_is_running() {
    case "$1" in
    active | activating | reloading | deactivating) return 0 ;;
    *) return 1 ;;
    esac
}

# ── Показать статус ───────────────────────────────
show_status() {
    local state=$1 enabled=$2 line

    echo ""
    line="  ${CLR_DIM}${SERVICE_SCOPE} · ${SERVICE_NAME}"
    if [[ -n "$enabled" ]]; then
        if [[ "$enabled" == "enabled" ]]; then
            line+=" · автозапуск: ${CLR_GREEN}${enabled}${CLR_DIM}"
        else
            line+=" · автозапуск: ${enabled}"
        fi
    fi
    echo -e "${line}${CLR_RESET}"

    case "$state" in
    active)
        echo -e "  ${CLR_GREEN}● ${SERVICE_TITLE} — Активен${CLR_RESET}"
        ;;
    activating | reloading | deactivating)
        echo -e "  ${CLR_YELLOW}↻ ${SERVICE_TITLE} — ${state}…${CLR_RESET}"
        ;;
    failed)
        echo -e "  ${CLR_RED}✖ ${SERVICE_TITLE} — Ошибка${CLR_RESET}"
        ;;
    inactive)
        echo -e "  ${CLR_RED}○ ${SERVICE_TITLE} — Не активен${CLR_RESET}"
        ;;
    "")
        echo -e "  ${CLR_RED}? ${SERVICE_TITLE} — статус недоступен${CLR_RESET}"
        ;;
    *)
        echo -e "  ${CLR_DIM}? ${SERVICE_TITLE} — ${state}${CLR_RESET}"
        ;;
    esac
    echo ""
}

# ── Логи ──────────────────────────────────────────
show_logs() {
    local out rc
    out=$("${JOURNAL[@]}" -u "$SERVICE_NAME" -n "$LOG_LINES" --no-pager 2>&1)
    rc=$?
    [[ -n "$out" ]] || out="(пусто)"

    echo ""
    echo -e "  ${CLR_DIM}── Последние ${LOG_LINES} строк лога ──${CLR_RESET}"
    printf '%s\n' "$out" | sed 's/^/    /'
    if ((rc != 0)); then
        if [[ "$SERVICE_SCOPE" == "global" ]]; then
            echo -e "  ${CLR_DIM}Нет доступа к журналу: добавьте пользователя в группу systemd-journal или проверьте sudo${CLR_RESET}"
        else
            echo -e "  ${CLR_DIM}Нет доступа к журналу: добавьте пользователя в группу systemd-journal${CLR_RESET}"
        fi
    fi
    echo ""
}

# ── Действие ──────────────────────────────────────
do_action() {
    local label=$1 verb=$2
    echo -e "  ${CLR_CYAN}${label}…${CLR_RESET}"
    if ! "${CTL[@]}" "$verb" "$SERVICE_NAME"; then
        echo -e "  ${CLR_RED}Не удалось: ${CTL[*]} ${verb} ${SERVICE_NAME}${CLR_RESET}"
    fi
}

# ── Меню ──────────────────────────────────────────
show_menu() {
    if state_is_running "$1"; then
        echo "  [1] Перезапустить   [2] Остановить   [3] Логи   [0] Выход"
    else
        echo "  [1] Запустить   [2] Логи   [0] Выход"
    fi
    echo ""
}

# ════════════════════════════════════════════════════
#  ГЛАВНЫЙ ЦИКЛ
# ════════════════════════════════════════════════════

if [[ "$INTERACTIVE_TTY" == true ]]; then
    clear 2>/dev/null || true
fi

while :; do
    current=$(get_state)
    enabled=$(get_enabled)
    show_status "$current" "$enabled"
    show_menu "$current"

    printf '  Выбор: '
    if ! IFS= read -rn1 choice; then
        echo ""
        break
    fi
    echo ""
    [[ -n "$choice" ]] || break

    action_done=false
    case "$choice" in
    1)
        action_done=true
        if state_is_running "$current"; then
            do_action "Перезапускаем" restart
        else
            do_action "Запускаем" start
        fi
        ;;
    2)
        if state_is_running "$current"; then
            action_done=true
            do_action "Останавливаем" stop
        else
            show_logs
        fi
        ;;
    3)
        if state_is_running "$current"; then
            show_logs
        else
            break
        fi
        ;;
    *)
        break
        ;;
    esac

    if [[ "$action_done" == true ]]; then
        current=$(get_state)
        enabled=$(get_enabled)
        show_status "$current" "$enabled"
        break
    fi
done

echo -e "  ${CLR_DIM}Выход${CLR_RESET}"
echo ""
