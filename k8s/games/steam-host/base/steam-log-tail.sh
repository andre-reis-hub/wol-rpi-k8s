#!/bin/sh
# steam-log-tail: sidecar do steam-host (busybox, somente leitura no PVC).
#
# A Steam e o Sunshine gravam os eventos que interessam (jogo aberto/fechado,
# sessoes do Steam Link, convidados do Remote Play Together, Moonlight) SO em
# arquivo no PVC; o stdout do container principal so tem o supervisor. Este
# sidecar segue esses arquivos e repete no proprio stdout (-> promtail -> Loki,
# label container="steam-logs") apenas as linhas de evento, com a origem na frente:
#
#   [steam-log]   inicio do sidecar = pod novo: quem le zera jogo e jogadores
#   [console]     ~/.steam/steam/logs/console_log.txt
#                   Game process added : AppID N / Game process removed: AppID N
#                   Client version: N  (a Steam (re)abriu: zera jogo e jogadores)
#                   !! Steam controller device opened for index K.
#                   Controller K disconnected  (fim da sessao dona do controle K)
#   [streaming]   ~/.steam/steam/logs/streaming_log.txt
#                   Streaming started to <dispositivo ou nome do convidado> at ...
#                   Clearing capture only gameID          (proxima sessao = host)
#                   Setting capture only gameID to N      (proxima sessao = convidado RPT)
#                   Game: <nome> (<appid>)
#   [sunshine]    ~/.cache/log/sunshine.log (Moonlight; caminho opcional)
#   [appmanifest] <appid> "<nome>"   nome do jogo, lido do appmanifest quando ele abre
#   [conta]       "<PersonaName>"    conta Steam logada no host (config/loginusers.vdf;
#                                    so o nome publico, nunca login nem SteamID). O
#                                    Steam Link so loga o aparelho; quem le usa este
#                                    nome para a sessao do dono do host.
#
# Comeca do fim de cada arquivo (tail -n 0): nada de reenviar eventos antigos a
# cada reinicio do pod. Arquivo que ainda nao existe (host novo) nao e erro: o
# tail -F espera ele aparecer, e a Steam renomear o log (streaming_log.previous)
# tambem nao. Formato das linhas e regras de estado: docs/steam-host.md (Fase 4).
H=${STEAM_HOME:-/steamhome}
G=${STEAM_GAMES:-/steamgames}
L=$H/.steam/steam/logs

segue() {  # $1=origem  $2=arquivo  $3=regex (ERE do awk) das linhas de evento
  while :; do
    tail -n 0 -F "$2" 2>/dev/null | awk -v o="$1" -v re="$3" -v H="$H" -v G="$G" '
      function nome(id,   c, l, n) {
        # id so tem digitos (vem do regex abaixo): seguro dentro do comando
        n = ""
        c = "cat " H "/.steam/steam/steamapps/appmanifest_" id ".acf " \
            G "/*/steamapps/appmanifest_" id ".acf " \
            G "/*/*/steamapps/appmanifest_" id ".acf 2>/dev/null"
        while ((c | getline l) > 0)
          if (n == "" && l ~ /^[ \t]*"name"[ \t]/) {
            sub(/^[ \t]*"name"[ \t]*"/, "", l); sub(/"[ \t\r]*$/, "", l); n = l
          }
        close(c)
        return n
      }
      { sub(/\r$/, "") }   # algumas linhas da Steam terminam em CRLF
      $0 ~ re {
        print "[" o "] " $0; fflush()
        if (match($0, /Game process added : AppID [0-9]+/)) {
          id = substr($0, RSTART + 27, RLENGTH - 27)
          n = nome(id)
          if (n != "") { print "[appmanifest] " id " \"" n "\""; fflush() }
        }
      }'
    sleep 5  # so chega aqui se o tail morrer
  done
}

conta_atual() {  # PersonaName da conta logada: a com MostRecent=1 ou, sem ela, a de timestamp maior
  awk -F'"' '
    NF < 4 && /[{]/ { d++ }
    NF >= 4 {
      k = tolower($2)
      if (k == "personaname") p = $4
      else if (k == "mostrecent") m = $4
      else if (k == "timestamp") t = $4
    }
    NF < 4 && /[}]/ {
      if (d == 2) {
        s = (m == "1") * 1e12 + t
        if (p != "" && (n == "" || s > melhor)) { melhor = s; n = p }
        p = ""; m = ""; t = ""
      }
      d--
    }
    END { print n }' "$H/.steam/steam/config/loginusers.vdf" 2>/dev/null
}

vigia_conta() {  # repete [conta] no inicio e quando a conta muda (login com QR, troca de conta)
  ultima=""
  while :; do
    c=$(conta_atual)
    if [ -n "$c" ] && [ "$c" != "$ultima" ]; then
      echo "[conta] \"$c\""
      ultima=$c
    fi
    sleep 30
  done
}

echo "[steam-log] iniciado: pod novo, estado de jogo e jogadores zerado"
vigia_conta &

# Sem barra invertida nos regex: o awk -v interpreta escapes (\( vira grupo).
# Literais com classe: [(] [)] []].
segue console "$L/console_log.txt" \
  'Game process (added :|removed:) AppID [0-9]+|[]] Client version: |controller device opened for index [0-9]+|Controller [0-9]+ disconnected' &
segue streaming "$L/streaming_log.txt" \
  'Streaming started to |capture only gameID|[]] Game: .*[(][0-9]+[)]' &
segue sunshine "$H/.cache/log/sunshine.log" \
  'CLIENT CONNECTED|CLIENT DISCONNECTED|Configuration UI available' &

wait
