#!/usr/bin/env bash
# Substitui /usr/bin/start-x11vnc.sh da imagem (steam-headless debian-1.0.3).
# Original: x11vnc em [::]:PORT_VNC SEM senha -> com hostNetwork qualquer
# aparelho da LAN controlaria o desktop (e a conta Steam).
# Aqui: so 127.0.0.1 (o noVNC/websockify do proprio pod conecta via localhost)
# e senha VNC (VNC_PASS do Secret; o protocolo VNC usa so 8 caracteres).
set -e
source /usr/bin/common-functions.sh

_term() {
    kill -TERM "$x11vnc_pid" 2>/dev/null
}
trap _term SIGTERM SIGINT

wait_for_x

PASSFILE="$(mktemp /tmp/.x11vnc-pass.XXXXXX)"
/usr/bin/x11vnc -storepasswd "${VNC_PASS:?VNC_PASS nao definido}" "${PASSFILE}" >/dev/null 2>&1

/usr/bin/x11vnc -display "${DISPLAY}" -rfbport "${PORT_VNC}" \
    -listen 127.0.0.1 -noipv6 -rfbauth "${PASSFILE}" -shared -forever &
x11vnc_pid=$!

wait "$x11vnc_pid"
