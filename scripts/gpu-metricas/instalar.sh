#!/bin/bash
# Instala o coletor de metricas de GPU no i9 (rodar com sudo, do checkout do repo):
#   sudo bash scripts/gpu-metricas/instalar.sh
# - /usr/local/sbin/gpu-metricas + gpu-metricas.service/.timer (a cada 15 s)
# - /var/lib/node_exporter/textfile_collector (lido pelo node-exporter do cluster,
#   flag --collector.textfile.directory, ver k8s/monitoring/values-i9-extra.yml)
# - desliga o gpu-check.timer antigo: o aviso GPU-DOWN no journal passa a vir daqui
# Desfazer: docs/gpu-metricas.md ("Desinstalar").
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "rode com sudo"; exit 1; }
D=$(cd "$(dirname "$0")" && pwd)

install -m 0755 "$D/gpu-metricas.sh" /usr/local/sbin/gpu-metricas
install -m 0644 "$D/gpu-metricas.service" "$D/gpu-metricas.timer" /etc/systemd/system/
install -d -m 0755 /var/lib/node_exporter/textfile_collector
systemctl daemon-reload

if systemctl list-unit-files gpu-check.timer >/dev/null 2>&1; then
  systemctl disable --now gpu-check.timer || true
  echo "gpu-check.timer desligado (substituido pelo gpu-metricas.timer)"
fi

systemctl start gpu-metricas.service
systemctl enable --now gpu-metricas.timer
echo
systemctl --no-pager --lines=0 status gpu-metricas.service || true
echo
F=/var/lib/node_exporter/textfile_collector/gpu.prom
grep -v '^#' "$F" | head -25
# O sandbox do service (ProtectSystem=strict etc.) nao deu para testar sem root:
# se a placa esta no barramento e o nvidia-smi falhou so pelo service, avisa.
if grep -q '^gpu_present{gpu="nvidia"[^}]*} 1' "$F" && grep -q 'motivo="erro"' "$F"; then
  echo
  echo "ATENCAO: GPU presente mas o nvidia-smi falhou dentro do service."
  echo "Teste fora do sandbox: sudo /usr/local/sbin/gpu-metricas && grep motivo $F"
  echo "Se ai der motivo=\"ok\", tire ProtectSystem/ProtectHome/PrivateTmp do service (sudo systemctl edit --full gpu-metricas.service)."
fi
