#!/usr/bin/env bash
# steam-host: NVIDIA compartilhada com o GDM do host (sem segundo "dono" da GPU).
#
# Problema: a imagem sobe Xorg com o driver "nvidia", que exige modesetting da
# GPU; o GDM do host ja tem esse controle -> "Failed to acquire modesetting
# permission" e um dos dois fica sem tela.
#
# Solucao (copiado para /etc/cont-init.d/ pelo command do container; roda depois
# do 70-configure_xorg.sh e antes do supervisord):
#   1. Xorg com driver "dummy" (tela virtual, sem tocar na NVIDIA), mas ainda
#      lendo evdev (mouse/teclado/controles do Sunshine e do Remote Play).
#   2. VirtualGL 3.1.5 (backend EGL): o jogo renderiza na NVIDIA sem X da NVIDIA.
#      Opcao de inicializacao do jogo na Steam:  steam-vgl %command%
#   3. Sunshine: captura x11 + encoder nvenc (CUDA, sem modesetting).
#
# Este arquivo e "source"-ado pelo entrypoint: tudo roda num subshell para um
# erro aqui nao derrubar o init do container.
(
set -euo pipefail
log() { echo -e "\e[36m  [steam-host-gpu] $*\e[0m"; }

# ---- 1. Xorg dummy, sem auto-adicionar a NVIDIA ----
log "Escrevendo /etc/X11/xorg.conf (driver dummy, AutoAddGPU off)"
cat > /etc/X11/xorg.conf <<'EOF'
Section "ServerFlags"
    Option "AutoAddGPU"  "off"
    Option "AutoBindGPU" "off"
EndSection

# Entrada: o pod monta /dev/input do host. Ignora tudo (teclado/mouse fisicos
# do i9 sao do GDM) e aceita so os dispositivos virtuais do Sunshine
# ("... passthrough", "Sunshine ... pad") e da Steam (Remote Play / Steam Input).
# Em InputClass, a secao que vem depois sobrescreve a anterior.
Section "InputClass"
    Identifier      "steam-host: ignora dispositivos fisicos do host"
    MatchDevicePath "/dev/input/event*"
    Option          "Ignore" "on"
EndSection

Section "InputClass"
    Identifier   "steam-host: aceita dispositivos virtuais"
    MatchProduct "passthrough|Sunshine|Steam|Microsoft X-Box|virtual"
    Option       "Ignore" "off"
EndSection

Section "Device"
    Identifier "dummy-card"
    Driver     "dummy"
    VideoRam   256000
EndSection

Section "Monitor"
    Identifier  "dummy-monitor"
    HorizSync   5.0 - 1000.0
    VertRefresh 5.0 - 200.0
    Modeline "1920x1080_60" 148.50 1920 2008 2052 2200 1080 1084 1089 1125 +hsync +vsync
    Modeline "1280x720_60"   74.25 1280 1390 1430 1650  720  725  730  750 +hsync +vsync
EndSection

Section "Screen"
    Identifier   "dummy-screen"
    Device       "dummy-card"
    Monitor      "dummy-monitor"
    DefaultDepth 24
    SubSection "Display"
        Depth 24
        Modes "1920x1080_60" "1280x720_60"
    EndSubSection
EndSection
EOF

# ---- 2. VirtualGL (cache no PVC para nao baixar a cada start) ----
VGL_VER=3.1.5
VGL_CACHE="${USER_HOME:?}/.cache/steam-host/virtualgl-${VGL_VER}"
declare -A VGL_SHA=(
  [virtualgl_${VGL_VER}_amd64.deb]=df3f7788ce41b182a47c0d298e5cd6d2d63579522cb41825970b7726e825485e
  [virtualgl32_${VGL_VER}_amd64.deb]=7dc63ecb47d7ab9cb486bb21a9a968dee853380da760cc7f36f616d09ec62b9e
)
mkdir -p "${VGL_CACHE}"
for deb in "${!VGL_SHA[@]}"; do
  f="${VGL_CACHE}/${deb}"
  if ! echo "${VGL_SHA[$deb]}  ${f}" | sha256sum -c --status 2>/dev/null; then
    log "Baixando ${deb}"
    curl -fsSL -o "${f}" "https://github.com/VirtualGL/virtualgl/releases/download/${VGL_VER}/${deb}"
    echo "${VGL_SHA[$deb]}  ${f}" | sha256sum -c --status || { log "ERRO: sha256 invalido em ${deb}"; rm -f "${f}"; exit 1; }
  fi
done
if ! dpkg -s virtualgl 2>/dev/null | grep -q "^Version: ${VGL_VER}"; then
  log "Instalando VirtualGL ${VGL_VER}"
  dpkg -i "${VGL_CACHE}/virtualgl_${VGL_VER}_amd64.deb" "${VGL_CACHE}/virtualgl32_${VGL_VER}_amd64.deb" >/dev/null 2>&1 \
    || { apt-get update -qq && apt-get install -y -qq -f >/dev/null; }
fi
chown -R "${PUID:-1000}:${PGID:-1000}" "${USER_HOME:?}/.cache/steam-host"
command -v vglrun >/dev/null && log "vglrun pronto ($(command -v vglrun))"

# steam-vgl: launch option dos jogos Linux nativos ->  steam-vgl %command%
# "vglrun %command%" NAO funciona: o %command% entra no container do Steam
# Linux Runtime (pressure-vessel) e o libvglfaker precisa de libXv.so.1, que
# nao existe la -> o jogo fecha em 1s.
# O %command% e: steam-launch-wrapper -- reaper SteamLaunch AppId=N -- <runtime>
# ... -- <jogo>. Mantemos wrapper+reaper (sem eles a Steam nao sobe o overlay,
# e sem overlay nao ha convite do Remote Play Together), pulamos so o runtime
# e rodamos o executavel (depois do ultimo "--") com vglrun no Debian do container.
cat > /usr/local/bin/steam-vgl <<'EOS'
#!/bin/bash
args=("$@"); seps=()
for i in "${!args[@]}"; do [ "${args[$i]}" = "--" ] && seps+=("$i"); done
[ "${#seps[@]}" -gt 0 ] || exec vglrun "$@"
last=${seps[-1]}
game=("${args[@]:$((last+1))}")
prefix=()
if [[ " ${args[*]} " == *" SteamLaunch "* ]] && [ "${#seps[@]}" -ge 2 ]; then
  prefix=("${args[@]:0:$((seps[1]+1))}")   # wrapper -- reaper SteamLaunch AppId=N --
fi
cd "$(dirname "${game[0]}")" || exit 1
# vglrun poe libdlfaker/libvglfaker NA FRENTE do gameoverlayrenderer.so; ai o
# glXSwapBuffers do jogo vai direto pro VirtualGL e o overlay da Steam nunca
# engancha (gameoverlayui nao sobe). Reordena: overlay primeiro, VGL depois.
exec "${prefix[@]}" vglrun /bin/bash -c '
  ov=$(tr : "\n" <<<"$LD_PRELOAD" | grep gameoverlayrenderer | paste -sd:)
  rest=$(tr : "\n" <<<"$LD_PRELOAD" | grep -v gameoverlayrenderer | paste -sd:)
  export LD_PRELOAD="${ov}${ov:+:}${rest}"
  exec "$@"' steam-vgl "${game[@]}"
EOS
chmod 0755 /usr/local/bin/steam-vgl
log "steam-vgl instalado (launch option: steam-vgl %command%)"

# ---- 2a. Primeira instalacao da Steam (PVC vazio, ex.: host novo) ----
# O /usr/games/steam do Debian pergunta "Install / Cancel" com
# zenity --default-cancel. Sem ninguem no desktop a Steam nunca instala (e um
# Enter cancela). Este zenity (vem antes de /usr/bin no PATH) responde
# "Install" SO para essa pergunta; o resto vai para o zenity de verdade.
cat > /usr/local/bin/zenity <<'EOS'
#!/bin/sh
for a in "$@"; do
  if [ "$a" = "--title=Steam installer" ]; then
    echo "steam-host: instalacao da Steam confirmada automaticamente" >&2
    exit 0
  fi
done
exec /usr/bin/zenity "$@"
EOS
chmod 0755 /usr/local/bin/zenity
log "zenity: pergunta de instalacao da Steam respondida automaticamente"

# ---- 2b. steam-host-helper (vigia do Big Picture + QR de login p/ o painel) ----
# Ver o proprio steam-host-helper.py. Roda como o usuario da Steam (nao root).
cat > /etc/supervisor.d/steam-host-helper.ini <<'EOS'
[program:steam-host-helper]
priority=60
autostart=true
autorestart=true
startretries=50
user=%(ENV_USER)s
directory=/home/%(ENV_USER)s
command=/usr/bin/python3 /opt/steam-host/steam-host-helper.py
environment=HOME="/home/%(ENV_USER)s",USER="%(ENV_USER)s",DISPLAY="%(ENV_DISPLAY)s"
stopsignal=TERM
stdout_logfile=/dev/stdout
stdout_logfile_maxbytes=0
redirect_stderr=true
EOS
log "steam-host-helper: supervisor configurado (porta ${STEAM_HELPER_PORT:-8084}, token $([ -n "${STEAM_HELPER_TOKEN:-}" ] && echo definido || echo AUSENTE: QR desligado))"

# ---- 3. Sunshine: x11 + nvenc ----
SC="${USER_HOME:?}/.config/sunshine/sunshine.conf"
mkdir -p "$(dirname "${SC}")"
[ -f "${SC}" ] || cp -f /templates/sunshine/sunshine.conf "${SC}"
# Desfaz append antigo grudado num comentario (arquivo sem \n no fim)
sed -i -E 's/^(#.*[^ ])(capture|encoder) = (x11|nvenc)$/\1/' "${SC}"
[ -z "$(tail -c1 "${SC}")" ] || echo >> "${SC}"
# csrf_allowed_origins: o Sunshine 2026.x so aceita localhost por padrao; sem
# isto a web UI pelo IP da LAN da "CSRF Protection Error" (ex.: ao parear PIN).
# Host fixo: hostNetwork no i9 (192.168.15.14). So LAN; nunca no cloudflared.
for kv in "capture = x11" "encoder = nvenc" "csrf_allowed_origins = https://${STEAM_HOST_LAN_IP:-192.168.15.14}:47990"; do
  k="${kv%% =*}"
  if grep -qE "^\s*${k}\s*=" "${SC}"; then
    sed -i -E "s|^\s*${k}\s*=.*|${kv}|" "${SC}"
  else
    echo "${kv}" >> "${SC}"
  fi
done
chown "${PUID:-1000}:${PGID:-1000}" "${SC}"
log "Sunshine: $(grep -E '^(capture|encoder|csrf_allowed_origins)' "${SC}" | tr '\n' ' ')"
) || echo -e "\e[31m  [steam-host-gpu] ERRO na configuracao de GPU compartilhada (ver acima)\e[0m"
