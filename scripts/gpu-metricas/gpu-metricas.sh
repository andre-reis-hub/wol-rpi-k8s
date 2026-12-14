#!/bin/bash
# gpu-metricas: metricas de GPU do i9 para o textfile collector do node-exporter
# (docs/gpu-metricas.md). Roda como root pelo gpu-metricas.timer (a cada 15 s) e
# substitui o antigo gpu-check.timer (mantem o aviso GPU-DOWN no journal).
#
# A GTX 1660 cai do barramento (Xid 79) e ai o nvidia-smi pode travar em estado D
# (nem SIGKILL mata). Por isso, nesta ordem:
#   1. setpci le o vendor no config space (leitura viva; fora do barramento = ffff).
#      So isso decide gpu_present; nao depende do driver.
#   2. so com 10de roda o nvidia-smi, em segundo plano, com prazo proprio e flock:
#      um nvidia-smi travado segura a trava e os runs seguintes nem tentam (nunca
#      empilha processos presos); o script nunca espera um filho travado.
#   3. grava o .prom de forma atomica (tmp + mv), cada familia de metrica junta.
# Nada aqui faz remove/rescan de PCI.
set -u
DIR=${TEXTFILE_DIR:-/var/lib/node_exporter/textfile_collector}
RUN=${GPU_RUN_DIR:-/run/gpu-metricas}
NV_PCI=${NV_PCI:-01:00.0}
INTEL_PCI=0000:00:02.0
PRAZO=15            # segundos ate desistir do nvidia-smi (query + pmon)
AVISO_A_CADA=300    # GPU-DOWN no journal: no maximo a cada 5 min enquanto fora

mkdir -p "$RUN"
tmp=$(mktemp "$DIR/.gpu.prom.XXXXXX") || exit 1
q="$RUN/query.out" p="$RUN/pmon.out"
trap 'rm -f "$tmp"' EXIT
m() { printf '%s\n' "$*" >> "$tmp"; }
fam() { m "# HELP $1 $2"; m "# TYPE $1 gauge"; }

# ---- 1. NVIDIA no barramento? ----
vendor=$(timeout 5 setpci -s "$NV_PCI" 0.w 2>/dev/null)
nv=0; [ "$vendor" = "10de" ] && nv=1
intel=0; [ -e "/sys/bus/pci/devices/$INTEL_PCI" ] && intel=1
fam gpu_present "GPU responde no barramento PCI (setpci le o vendor; fora do barramento = ffff ou vazio)."
m "gpu_present{gpu=\"nvidia\",pci=\"0000:$NV_PCI\"} $nv"
m "gpu_present{gpu=\"intel\",pci=\"$INTEL_PCI\"} $intel"

if [ "$nv" = 0 ]; then
  agora=$(date +%s); ultimo=$(cat "$RUN/aviso" 2>/dev/null || echo 0)
  if [ $((agora - ultimo)) -ge "$AVISO_A_CADA" ]; then
    logger -t GPU-DOWN "GPU fora do barramento: ${vendor:-sem resposta} | ligado desde $(uptime -s) ($(uptime -p))"
    echo "$agora" > "$RUN/aviso"
  fi
else
  rm -f "$RUN/aviso"
fi

# ---- 2. nvidia-smi (so com a placa presente) ----
ok=0; motivo=ausente
CAMPOS=utilization.gpu,utilization.memory,memory.used,memory.total,temperature.gpu,power.draw,power.limit,utilization.encoder,utilization.decoder,encoder.stats.sessionCount,clocks.gr,clocks.mem,fan.speed,pstate,name,driver_version
if [ "$nv" = 1 ]; then
  rm -f "$q" "$p"
  ( flock -n 9 || exit 99
    timeout -k 2 6 nvidia-smi --query-gpu=$CAMPOS --format=csv,noheader,nounits >"$q.tmp" 2>/dev/null || exit 1
    mv -f "$q.tmp" "$q"
    # por processo (melhor esforco: sem pmon, as metricas gerais seguem)
    # -c 2: a 1a amostra as vezes vem sem % ("-"); fica a ultima de cada PID
    timeout -k 2 8 nvidia-smi pmon -c 2 -s um >"$p.tmp" 2>/dev/null && mv -f "$p.tmp" "$p"
    exit 0
  ) 9>"$RUN/nvidia-smi.lock" &
  pid=$!
  for _ in $(seq 1 $((PRAZO * 4))); do kill -0 "$pid" 2>/dev/null || break; sleep 0.25; done
  if kill -0 "$pid" 2>/dev/null; then
    motivo=travado               # nao espera: um filho em estado D nao morre
  else
    wait "$pid"; rc=$?
    if [ "$rc" = 99 ]; then motivo=travado_antes   # um nvidia-smi anterior ainda segura a trava
    elif [ "$rc" = 0 ] && [ -s "$q" ]; then ok=1; motivo=ok
    else motivo=erro; fi
  fi
fi
fam gpu_nvidia_smi_ok "nvidia-smi respondeu nesta coleta (motivo: ok, ausente, travado, travado_antes, erro)."
m "gpu_nvidia_smi_ok{gpu=\"nvidia\",motivo=\"$motivo\"} $ok"

if [ "$ok" = 1 ]; then
  IFS=',' read -r util umem mused mtot temp pw plim enc dec sess cgr cmem fan pst nome drv < "$q"
  limpa() { printf '%s' "$1" | sed 's/^ *//; s/ *$//; s/["\\]//g'; }
  g() {  # metrica help valor [fator]: so publica valor numerico ([N/A] fica de fora)
    local v; v=$(limpa "$3")
    case "$v" in ''|*[!0-9.]*) return 0;; esac
    [ -n "${4:-}" ] && v=$(awk -v a="$v" -v b="$4" 'BEGIN { printf "%.0f", a * b }')
    fam "$1" "$2"; m "$1{gpu=\"nvidia\"} $v"
  }
  g gpu_utilization_percent "Uso do processador grafico (%)." "$util"
  g gpu_memory_controller_utilization_percent "Uso do controlador de memoria (%)." "$umem"
  g gpu_memory_used_bytes "VRAM usada (bytes)." "$mused" 1048576
  g gpu_memory_total_bytes "VRAM total (bytes)." "$mtot" 1048576
  g gpu_temperature_celsius "Temperatura da GPU." "$temp"
  g gpu_power_watts "Potencia atual (W)." "$pw"
  g gpu_power_limit_watts "Limite de potencia (W)." "$plim"
  g gpu_encoder_utilization_percent "Uso do NVENC (%): streaming do Steam Link/Sunshine." "$enc"
  g gpu_decoder_utilization_percent "Uso do NVDEC (%)." "$dec"
  g gpu_encoder_sessions "Sessoes NVENC abertas." "$sess"
  g gpu_clock_graphics_mhz "Clock grafico (MHz)." "$cgr"
  g gpu_clock_memory_mhz "Clock da memoria (MHz)." "$cmem"
  g gpu_fan_percent "Ventoinha (%); 0 em idle e o fan-stop da placa." "$fan"
  g gpu_pstate "Estado de energia (0 = maximo, 8 = idle)." "$(limpa "$pst" | tr -d P)"
  fam gpu_info "Modelo e driver da GPU."
  m "gpu_info{gpu=\"nvidia\",name=\"$(limpa "$nome")\",driver=\"$(limpa "$drv")\"} 1"
  fam gpu_last_success_timestamp_seconds "Ultima coleta completa do nvidia-smi (epoch)."
  m "gpu_last_success_timestamp_seconds{gpu=\"nvidia\"} $(date +%s)"

  # ---- 3. por consumidor: namespace do pod (cgroup -> /var/log/pods) ou "host" ----
  # Na GeForce o pmon so da % de SM/encoder para alguns processos ("-" = sem dado,
  # conta 0); a VRAM (fb) por processo e confiavel.
  if [ -s "$p" ]; then
    awk '
      /^# *gpu/ { for (i = 2; i <= NF; i++) col[$i] = i - 1; next }   # cabecalho: indices pelo nome
      /^#/ || NF < 5 { next }
      { # ultima amostra de cada PID
        pid = $col["pid"]; pids[pid] = 1
        fb[pid] = $col["fb"]; sm[pid] = $col["sm"]; en[pid] = $col["enc"]
      }
      END {
        for (pid in pids) {
          cg = ""; f = "/proc/" pid "/cgroup"
          while ((getline l < f) > 0) cg = cg l
          close(f)
          dono = "host"
          if (match(cg, /pod[0-9a-f_]{36}/)) {
            uid = substr(cg, RSTART + 3, 36); gsub(/_/, "-", uid)
            dono = "pod"   # sem /var/log/pods legivel (nao-root) fica so "pod"
            c = "ls -d /var/log/pods/*_" uid " 2>/dev/null"
            if ((c | getline d) > 0) { sub(/.*\//, "", d); sub(/_.*/, "", d); dono = d }
            close(c)
          }
          n[dono]++
          if (fb[pid] ~ /^[0-9.]+$/) s[dono, "fb"] += fb[pid]
          if (sm[pid] ~ /^[0-9.]+$/) s[dono, "sm"] += sm[pid]
          if (en[pid] ~ /^[0-9.]+$/) s[dono, "enc"] += en[pid]
        }
        print "# HELP gpu_process_memory_bytes VRAM por consumidor (namespace do pod ou host = GDM/Xorg)."
        print "# TYPE gpu_process_memory_bytes gauge"
        for (d in n) printf "gpu_process_memory_bytes{gpu=\"nvidia\",consumidor=\"%s\"} %.0f\n", d, s[d, "fb"] * 1048576
        print "# HELP gpu_process_sm_percent Uso do processador grafico por consumidor (%, quando o pmon informa)."
        print "# TYPE gpu_process_sm_percent gauge"
        for (d in n) printf "gpu_process_sm_percent{gpu=\"nvidia\",consumidor=\"%s\"} %g\n", d, s[d, "sm"] + 0
        print "# HELP gpu_process_encoder_percent Uso do NVENC por consumidor (%, quando o pmon informa)."
        print "# TYPE gpu_process_encoder_percent gauge"
        for (d in n) printf "gpu_process_encoder_percent{gpu=\"nvidia\",consumidor=\"%s\"} %g\n", d, s[d, "enc"] + 0
        print "# HELP gpu_processes Processos usando a GPU por consumidor."
        print "# TYPE gpu_processes gauge"
        for (d in n) printf "gpu_processes{gpu=\"nvidia\",consumidor=\"%s\"} %d\n", d, n[d]
      }' "$p" >> "$tmp"
  fi
fi

chmod 0644 "$tmp"
mv -f "$tmp" "$DIR/gpu.prom"
trap - EXIT
