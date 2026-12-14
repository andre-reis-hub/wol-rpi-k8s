# Metricas de GPU do i9

Uso, VRAM, temperatura, potencia, NVENC/NVDEC e o indicador "1660 no barramento"
no Prometheus/Grafana e no painel do RPi, ao lado de CPU e RAM.

| Onde | O que |
|---|---|
| Grafana, dashboard "Recursos — CPU, RAM e GPU" (`recursos-homelab`) | gauges de uso e VRAM, "1660 no barramento" verde/vermelho, temperatura/potencia; historicos de uso/NVENC/NVDEC, temperatura/potencia, VRAM e uso por consumidor, linha do tempo do barramento |
| Painel do RPi, "📊 Estatísticas" > Recursos | iframes `panel-8` (uso), `panel-10` (VRAM), `panel-9` (barramento) |
| Journal do i9 | `GPU-DOWN` quando a placa cai (o mesmo aviso do antigo `gpu-check`) |

## Como funciona

```
gpu-metricas.timer (15 s) -> /usr/local/sbin/gpu-metricas (root)
   -> /var/lib/node_exporter/textfile_collector/gpu.prom
      -> node-exporter (--collector.textfile.directory=/host/root/var/lib/...)
         -> Prometheus (scrape 30 s) -> Grafana -> iframes do painel
```

Fonte: `scripts/gpu-metricas/` (script, service, timer, `instalar.sh`).

### Por que assim (e nao um exporter de GPU)

Decidido em 2026-12-14, entre:

- **(a) textfile collector + script no host (escolhido).** Nenhum componente
  novo no cluster: o node-exporter ja existe e ja monta o `/` do host. O script
  le o barramento com `setpci` antes de tocar no driver, entao continua
  respondendo com a placa caida. Custo: um argumento no node-exporter (valores
  do kube-prometheus-stack) e um timer no host.
- **(b) exporter dedicado (ex.: nvidia_gpu_exporter / dcgm-exporter).** Codigo
  de terceiro, chama o `nvidia-smi` a cada scrape sem saber se a placa esta no
  barramento (com a 1660 caida, cada scrape pode deixar um processo preso em
  estado D, e eles se acumulam). Como DaemonSet precisaria de `runtimeClass:
  nvidia` + `NVIDIA_VISIBLE_DEVICES=all` **sem** pedir `nvidia.com/gpu` (a
  unica GPU esta alocada ao steam-host), e nem sobe com a placa caida. Nao da
  o indicador de barramento.

### A 1660 cai do barramento (Xid 79): cuidados no script

1. `setpci -s 01:00.0 0.w` le o vendor no config space (leitura viva).
   `10de` = presente; `ffff` ou vazio = fora. So isso decide `gpu_present`.
2. So com a placa presente roda o `nvidia-smi` (query + `pmon`), **em segundo
   plano**, com `timeout` e `flock`. O script espera no maximo 15 s e segue;
   nunca espera um filho travado. Se um `nvidia-smi` anterior ficou preso (estado
   D, nem SIGKILL mata), ele segura a trava e as coletas seguintes nem tentam
   (`motivo="travado_antes"`): nunca empilha processo preso.
3. O service usa `KillMode=process`: o systemd nao tenta matar o que sobrar.
4. Grava o `.prom` de forma atomica (`mktemp` + `mv`).
5. **Nunca** faz remove/rescan de PCI (ja travou o shell em estado D).

`GPU-DOWN` no journal: no maximo um a cada 5 min enquanto a placa estiver fora
(mesma cadencia do antigo `gpu-check.timer`, que o instalador desliga).
`agent/agent.py` continua lendo o `fallen off the bus` do kernel; nao muda.

## Metricas

Todas `gauge`, label `gpu="nvidia"` (ou `"intel"` no `gpu_present`).

| Metrica | Valor |
|---|---|
| `gpu_present{gpu,pci}` | 1 = responde no barramento, 0 = fora (Xid 79) ou ausente |
| `gpu_nvidia_smi_ok{gpu,motivo}` | 1 = coleta completa. `motivo`: `ok`, `ausente` (placa fora, nem tentou), `travado` (passou de 15 s), `travado_antes` (um anterior ainda preso), `erro` |
| `gpu_utilization_percent` | uso do processador grafico |
| `gpu_memory_controller_utilization_percent` | uso do controlador de memoria |
| `gpu_memory_used_bytes`, `gpu_memory_total_bytes` | VRAM |
| `gpu_temperature_celsius` | temperatura |
| `gpu_power_watts`, `gpu_power_limit_watts` | potencia atual e limite |
| `gpu_encoder_utilization_percent`, `gpu_decoder_utilization_percent` | NVENC (streaming) e NVDEC |
| `gpu_encoder_sessions` | sessoes NVENC abertas |
| `gpu_clock_graphics_mhz`, `gpu_clock_memory_mhz` | clocks |
| `gpu_fan_percent` | ventoinha (0 em idle = fan-stop da placa) |
| `gpu_pstate` | 0 = maximo ... 8 = idle |
| `gpu_info{name,driver}` | 1 |
| `gpu_last_success_timestamp_seconds` | ultima coleta completa |
| `gpu_process_memory_bytes{consumidor}` | VRAM por consumidor |
| `gpu_process_sm_percent{consumidor}`, `gpu_process_encoder_percent{consumidor}` | uso por consumidor (aproximado, ver abaixo) |
| `gpu_processes{consumidor}` | processos usando a GPU |

Com a placa fora so saem `gpu_present` e `gpu_nvidia_smi_ok`: os paineis de uso,
VRAM e temperatura mostram "sem dados" (nunca um zero falso). Os paineis de
"agora" tambem mostram "sem dados" se o arquivo tiver mais de 90 s
(`node_textfile_mtime_seconds`): coletor parado no i9.

### Por consumidor (pod ou host)

`nvidia-smi pmon` da a VRAM (`fb`) e, as vezes, o % de SM/encoder por PID. O
script le `/proc/<pid>/cgroup`; se tem `pod<uid>`, acha o namespace em
`/var/log/pods/<namespace>_<pod>_<uid>` (por isso roda como root). Sem pod =
`host` (Xorg/GDM/gnome-shell: a 1660 e dividida com a tela do i9).

Exemplo (FMF aberto no steam-host-01, sem stream): `steam-host-01` ~400 MB
(jogo, Sunshine, steamwebhelper), `host` 62 MB.

**Limite:** na GeForce o % por processo vem como `-` em varias amostras (o
script pega 2 amostras e fica com a ultima). Tratar `gpu_process_sm_percent`
como indicativo; a VRAM por consumidor e confiavel. Nao existe "GPU por
container" de verdade sem DCGM/MIG (nao suportado na GTX 1660).

### Intel (UHD, 00:02.0)

Ausente do PCI desde o boot de 2026-12-01 (desligada na BIOS ou sem enumerar);
antes aparecia (8086:9a60) mas sem driver `i915` (so `simpledrm`). Hoje sai so
`gpu_present{gpu="intel"} 0`. Para ter render %, video %, frequencia e potencia
seria preciso: religar a iGPU na BIOS, carregar o `i915`, instalar
`igt-gpu-tools` (`intel_gpu_top -J`) e acrescentar ao script. Fora de escopo
por enquanto.

## kube-prometheus-stack (node-exporter)

`k8s/monitoring/values-i9-extra.yml`, aplicado com `--reuse-values` (os valores
ao vivo tem a senha do Grafana: nao vem pro Git):

```bash
helm upgrade monitoring prometheus-community/kube-prometheus-stack -n monitoring \
  --version 86.2.2 --reuse-values -f k8s/monitoring/values-i9-extra.yml
```

Antes de qualquer upgrade, renderizar e comparar com o cluster:

```bash
helm -n monitoring get values monitoring -o yaml > /tmp/vivo.yaml      # nao commitar
helm pull prometheus-community/kube-prometheus-stack --version 86.2.2
helm template monitoring kube-prometheus-stack-86.2.2.tgz -n monitoring \
  -f /tmp/vivo.yaml -f k8s/monitoring/values-i9-extra.yml > /tmp/novo.yaml
# tirar os hooks (helm.sh/hook) e: kubectl diff -f /tmp/novo.yaml
```

Achado em 2026-12-14: o Service do Grafana ao vivo e `NodePort 32593` (mudado a
mao; os iframes do painel dependem dele) e um upgrade sem isso o voltaria a
`ClusterIP`. Ficou fixado no `values-i9-extra.yml`. As variaveis `GF_*` de
embedding/anonimo do Deployment do Grafana tambem tinham sido postas a mao (o
upgrade as preservou); versionadas no mesmo arquivo. Por causa da ordem delas,
o proximo `helm upgrade` reinicia o Grafana uma vez.

Resultado do upgrade (revisao 2): `kubectl diff` so com o argumento novo no
DaemonSet do node-exporter; so ele reiniciou (Prometheus, Grafana e
Alertmanager intactos). Sem o diretorio criado, o node-exporter segue normal e
marca `node_textfile_scrape_error 1`.

## Instalar no i9 (uma vez, com sudo)

```bash
cd ~/Documents/wol-rpi-k8s && git pull
sudo bash scripts/gpu-metricas/instalar.sh
```

Copia o script para `/usr/local/sbin/gpu-metricas`, instala e liga o
`gpu-metricas.timer`, cria o diretorio do textfile e desliga o
`gpu-check.timer`. No fim mostra o `gpu.prom` gerado e avisa se o sandbox do
service (ProtectSystem etc.) estiver atrapalhando o `nvidia-smi`.

Conferir:

```bash
systemctl list-timers gpu-metricas.timer
grep -v '^#' /var/lib/node_exporter/textfile_collector/gpu.prom
journalctl -u gpu-metricas -n 5 --no-pager
kubectl -n monitoring exec prometheus-monitoring-kube-prometheus-prometheus-0 -c prometheus -- \
  promtool query instant http://localhost:9090 'gpu_present'
```

Desinstalar (volta ao `gpu-check`):

```bash
sudo systemctl disable --now gpu-metricas.timer
sudo rm -f /etc/systemd/system/gpu-metricas.service /etc/systemd/system/gpu-metricas.timer \
  /usr/local/sbin/gpu-metricas /var/lib/node_exporter/textfile_collector/gpu.prom
sudo systemctl daemon-reload && sudo systemctl enable --now gpu-check.timer
```

## Troubleshooting

| Sintoma | Causa provavel |
|---|---|
| "1660 no barramento" vermelho | Xid 79: so volta com reboot. Ver `journalctl -t GPU-DOWN` e `journalctl -k -g "fallen off"`. **Nao** fazer remove/rescan de PCI |
| Paineis "sem dados" e barramento cinza | coletor parado: `systemctl status gpu-metricas.timer` |
| `motivo="travado"` / `"travado_antes"` | `nvidia-smi` preso (normalmente a placa caindo). Nao matar: fica em estado D ate o reboot; o script ja nao chama outro |
| `motivo="erro"` com a placa presente | driver/`nvidia-smi` com problema, ou sandbox do service (ver aviso do `instalar.sh`) |
| `node_textfile_scrape_error 1` | diretorio nao existe (falta o `instalar.sh`) ou `.prom` invalido; testar com `promtool check metrics < gpu.prom` (o pod do Prometheus tem o `promtool`) |

## Registro de testes

### 2026-12-14

| Item | Resultado |
|---|---|
| Coleta normal (FMF aberto no steam-host-01) | ok em 1,3 s: 29 % de uso, 475 MB de VRAM, 54 °C, 12,5 W, P8 |
| Placa fora (PCI inexistente simulado) | `gpu_present 0`, `motivo="ausente"`, `nvidia-smi` nem chamado; `GPU-DOWN` uma vez so em duas coletas seguidas |
| Trava segurada por outro processo | `motivo="travado_antes"` na hora, sem chamar o `nvidia-smi` |
| `nvidia-smi` que nao morre (simulado, ignora o timeout) | script sai em 15 s com `motivo="travado"`; a coleta seguinte da `travado_antes`; nada empilhado |
| `promtool check metrics` (normal e placa fora) | sem erro nem aviso |
| Sandbox do service | nao testavel sem root (`systemd-run --user` ignora ProtectSystem); o `instalar.sh` confere na primeira coleta |
| helm upgrade (revisao 2) | so o node-exporter reiniciou; Service do Grafana mantido em NodePort 32593 |
| Dashboard | ids fixos 1-16 conferidos na API do Grafana; todas as consultas validas no Prometheus |
