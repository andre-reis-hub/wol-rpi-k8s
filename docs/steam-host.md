# Steam host (Steam headless + streaming no Kubernetes)

Um pod com Steam + Sunshine + desktop web (noVNC) rodando na GTX 1660 Super
do i9. Primeiro jogo: **Full Metal Furies** (app 416600, nativo Linux, co-op
ate 4, suporta Remote Play Together).

- O André joga pelo celular (controle Bluetooth) via **Moonlight** -> Sunshine.
- Amigos entram por **Remote Play Together** (link de convite) pelo app
  **Steam Link**, sem precisar ter o jogo.

## Arquitetura

```
celular André --Moonlight (LAN)--> Sunshine (x11 capture + NVENC) --+
                                                                    |  pod steam-host
amigos --Steam Link (internet, relay Valve)--> Steam (Remote Play) -+  (hostNetwork, privileged,
                                                                    |   runtimeClass nvidia,
LAN --http :8083--> noVNC (senha VNC) --> x11vnc (127.0.0.1) -------+   nvidia.com/gpu: 1)
                                                                       Xorg :55 driver DUMMY
jogo --vglrun--> VirtualGL (EGL) --> render na GTX 1660 (sem X da NVIDIA)

host i9: GDM + monitor fisico --> Xorg do host na GTX 1660 (dono do modesetting)

PVC steam-host-home -> /var/lib/rancher/steam-host-01/
                         home/  -> /home/default (Steam, Sunshine, login, cache VirtualGL)
                         games/ -> /mnt/games    (biblioteca de jogos)
```

### Decisao de GPU (2026-12-03): NVIDIA compartilhada, GDM continua dono da tela

- **Problema:** a imagem sobe um Xorg com o driver `nvidia` na mesma GPU do GDM.
  O driver so deixa um X ter o modesetting: o segundo falha com
  `NVIDIA(GPU-0): Failed to acquire modesetting permission`. Na pratica era
  pod **ou** monitor do i9 (foi preciso parar o gdm).
- **Plano original descartado:** usar a Intel UHD (00:02.0) no pod. Essa CPU
  (engineering sample "Genuine Intel CPU 0000", placa HM570) **nao expoe GPU
  integrada**: nao existe 00:02.0 no `lspci`, nem i915/xe, nem `/dev/dri` Intel.
- **Solucao (opcao 2):** `k8s/games/steam-host/base/75-steam-host-gpu.sh`
  (ConfigMap, copiado para `/etc/cont-init.d/` pelo `command` do container):
  1. Xorg do container com driver **`dummy`** e `AutoAddGPU/AutoBindGPU off`:
     tela virtual 1920x1080 que nao toca na NVIDIA, mas ainda le evdev (mouse,
     teclado e controles do Sunshine/Remote Play).
  2. **VirtualGL 3.1.5** (deb do GitHub, sha256 fixo, cache no PVC) com backend
     **EGL** (`VGL_DISPLAY=egl`): `vglrun` faz o jogo renderizar na GTX 1660 sem
     X da NVIDIA. Sem `vglrun` o jogo cai em `llvmpipe` (CPU).
  3. Sunshine com `capture = x11` e `encoder = nvenc` (NVENC via CUDA, sem modesetting).
- **Em cada jogo Linux nativo da Steam:** Propriedades -> Opcoes de inicializacao:
  `steam-vgl %command%`. **Nao** usar `vglrun %command%`: o `%command%` roda o
  jogo dentro do Steam Linux Runtime (pressure-vessel), onde o `libvglfaker`
  nao acha `libXv.so.1` e o jogo fecha em ~1s (visto em 2026-12-03 com o FMF).
  O `steam-vgl` (instalado pelo mesmo script em `/usr/local/bin`) pega so o
  executavel depois do ultimo `--` e roda com `vglrun` direto no Debian do
  container. Validado: FMF com `OpenGL Renderer: NVIDIA GeForce GTX 1660 SUPER`.
  O wrapper mantem `steam-launch-wrapper`/`reaper` e poe o `gameoverlayrenderer.so`
  ANTES do `libvglfaker.so` no `LD_PRELOAD`; sem isso o overlay da Steam nao sobe
  (`gameoverlayui` ausente; webhelper loga "Unexpected navigator type when opening
  Remote Play Together UI") e o convite do Remote Play Together nao abre.
- Mantidos por continuarem em uso: driver 595 do host, `nvidia-container-toolkit`,
  drop-in do containerd, RuntimeClass `nvidia`, device plugin, regra udev anti-D3cold.
- Nao usar `MODE=fb` (Xvfb): o script da imagem testa `[ ... ] | [ ... ]` (pipe
  em vez de `||`) e so `MODE=framebuffer` funcionaria; e o Xvfb nao le evdev.

| Peca | Onde |
|---|---|
| Imagem | `josh5/steam-headless:debian-1.0.3@sha256:b682c3fb...` (tag + digest fixos) |
| Base kustomize | `k8s/games/steam-host/base/` |
| Instancia | `k8s/games/steam-host/overlays/steam-host-01/` (namespace, PV/PVC, nome) |
| ArgoCD | `k8s/argocd-apps/steam-host-01-app.yaml` (ignora `/spec/replicas`) |
| GPU | `k8s/gpu/runtimeclass.yaml` + `k8s/argocd-apps/nvidia-device-plugin-app.yaml` |
| Senhas | Secret `steam-host-secrets` criado a mao (nunca no Git) |

### GPU no cluster (Fase 1)

- Driver do host: `nvidia-driver-595` (595.99.02, em hold). Nao trocar sem planejar.
- `nvidia-container-toolkit` 1.20.1 (repo apt da NVIDIA).
- `nvidia-ctk runtime configure --runtime=containerd` criou
  `/etc/containerd/conf.d/99-nvidia.toml` e adicionou o `imports` no
  `config.toml` (backup em `/etc/containerd/config.toml.bak-pre-nvidia`).
  Runtime padrao continua `runc`; so pods com `runtimeClassName: nvidia` usam o da NVIDIA.
- Device plugin 0.20.1 (chart oficial, Application `nvidia-device-plugin`)
  anuncia `nvidia.com/gpu: 1` no no.
- Teste: pod com `runtimeClassName: nvidia` + `limits: nvidia.com/gpu: 1`
  rodando `nvidia-smi -L` listou a GTX 1660 SUPER.

### Escolha da imagem (linha debian, nao a 2.44)

O Docker Hub tem duas linhas de tag do `josh5/steam-headless`:

- `debian-*` (ex.: `debian-1.0.3`): construida do repo GitHub
  `Steam-Headless/docker-steam-headless`; supervisor, Xorg :55, noVNC na 8083,
  `/home/default`. E o que o README, os compose e o exemplo k8s documentam.
- `2.44.*` (= `stable`/`latest` em 2026-10): outra base (Fedora 44, systemd como
  PID 1, Wayland/KDE, "Steam Headless UI v3" na porta 8483, home
  `/home/steamheadless`, volumes anonimos `/mnt/games` e `/var/lib/steam-headless`).
  Sem codigo/doc publica. **Testada e descartada (2026-12-01)**: no k8s o systemd
  monta um tmpfs novo em `/run` por cima do `/run/steam-headless/environment`
  gravado pelo init, e `shinputd`/`pipewire` falham -> nada sobe. Alem disso
  baixa 423 MB (libs 32-bit NVIDIA) a cada start para um volume anonimo no disco raiz.

### Por que privileged + hostNetwork

- **privileged**: os controles virtuais (Sunshine e Remote Play) sao criados via
  `/dev/uinput` e aparecem como novos `/dev/input/event*` (major 13). Kubernetes
  nao tem `device_cgroup_rules`; sem privileged o Xorg/jogo nao ve os controles.
  Efeito colateral: o pod enxerga a GPU inteira e todos os devices do host.
- **hostNetwork**: Steam Remote Play e Sunshine fazem descoberta por broadcast na
  LAN e usam muitas portas UDP. As portas ficam no IP do no (192.168.15.14):

| Servico | Portas |
|---|---|
| noVNC (desktop web, pede a senha VNC `VNC_PASS`) | 8083/tcp |
| Sunshine | 47984, 47989, 47990 (web admin, https), 48010/tcp; 47998-48000/udp |
| Steam Remote Play | 27031-27036/udp; 27036-27037/tcp |

- `ENABLE_EVDEV_INPUTS=true` faz o Xorg do container ler `/dev/input` do host:
  com o pod ligado, teclado/mouse fisicos do i9 tambem chegam no desktop do container.

### Seguranca

- **x11vnc endurecido**: o `start-x11vnc.sh` original da imagem abre o VNC em
  `*:PORT_VNC` (porta dinamica a partir de 32035) sem senha (com hostNetwork = qualquer aparelho da LAN). A base
  monta por cima `k8s/games/steam-host/base/start-x11vnc.sh` (ConfigMap):
  so `127.0.0.1` + senha `VNC_PASS` (limite do protocolo VNC: 8 caracteres).
  O noVNC (8083) continua na LAN, mas pede essa senha. Verificar depois de
  trocar a imagem: `pgrep -a x11vnc` deve mostrar `-listen 127.0.0.1 ... -rfbauth`.
  (A `[::]:5900` do host e o gnome-remote-desktop do Ubuntu, nao o container.)
- `WEBUI_USER`/`WEBUI_PASS` **nao** protegem o noVNC nesta imagem; so sobrescrevem
  as credenciais do Sunshine. Nao usar.
- Moonlight nao acha o host sozinho (o Avahi do container conflita com o do host
  na 5353): adicionar `192.168.15.14` manualmente.

- O desktop (noVNC) controla uma conta Steam: **so LAN, nunca no cloudflared**.
- Conta Steam dedicada ao servidor, sem cartao salvo. Login feito uma vez pelo
  noVNC; fica salvo no PVC. Nada de credencial Steam no Git nem no Vault.
- Senhas do usuario do container e do Sunshine no Secret `steam-host-secrets`:

```bash
kubectl -n steam-host-01 get secret steam-host-secrets -o jsonpath='{.data.SUNSHINE_PASS}' | base64 -d; echo
kubectl -n steam-host-01 get secret steam-host-secrets -o jsonpath='{.data.USER_PASSWORD}' | base64 -d; echo
kubectl -n steam-host-01 get secret steam-host-secrets -o jsonpath='{.data.VNC_PASS}' | base64 -d; echo
```

## Ligar / desligar

Pelo painel (card "Steam - Full Metal Furies") ou:

```bash
kubectl -n steam-host-01 scale deploy/steam-host --replicas=1   # ligar
kubectl -n steam-host-01 scale deploy/steam-host --replicas=0   # desligar
kubectl -n steam-host-01 logs deploy/steam-host -f
```

Ligue um servidor de jogo por vez (GPU unica e as portas sao do host).

### Painel do RPi (Fase 3)

- `site/app.py`: entrada `steam-host-01` em `GAMES` com `tipo: 'stream'`.
  - **Ligar**: qualquer usuario logado (o gdm/monitor fisico do i9 nao e afetado).
  - **Desligar**: so admin (igual aos outros jogos).
  - **Desligar o PC** (`/shutdown`, admin): escala o steam-host para 0 antes do
    `shutdown`, para nao voltar com a sessao Steam aberta no proximo boot.
  - **Botao "🎮 Jogar"** (`POST /game/<game>/play`, qualquer logado), um clique:
    - PC desligado: manda WoL e grava `play_pending` no `state.json`; quando o PC
      responde ao ping, o proximo refresh do card (a cada 30 s) escala o pod
      para 1 (tenta de novo enquanto o k8s ainda sobe; expira em 15 min).
      So acontece com a pagina aberta: nao ha processo em segundo plano.
    - PC ligado: escala o pod direto.
  - Estados do card: `Ligando o PC...` → `PC ligado, subindo o servidor...` →
    `Iniciando o Steam...` (pod sem Ready) → `Pronto pra jogar` (pod Ready).
  - Card "Pronto" mostra so: abrir o app **Steam Link** + "Jogar com amigos"
    (convite pelo botao Steam). Moonlight e noVNC ficam em "Avançado", so admin.
  - Desligar o PC cancela um `play_pending`.
- O jogo abre sozinho quando o pod sobe: o overlay `steam-host-01` troca
  `STEAM_ARGS` para `-silent steam://rungameid/416600` (a imagem regrava o
  autostart do Steam a cada boot com essa variavel). Outro jogo = trocar o appid;
  so o Steam, sem jogo = voltar para `-silent`. Se o jogo for fechado, abre de
  novo pelo Big Picture no Steam Link.
  - Fica fora de backup/restore/reset por jogo (`GAMES_COM_SAVE`): o save do FMF
    vai no Steam Cloud e a config tera backup proprio (Fase 5).
- `k8s/rbac/rbac.yaml`: Role `game-scaler` + RoleBinding `panel-game-scaler` no
  ns `steam-host-01` (get/patch deployments e scale, get/list pods; sem delete).
  Aplicado com `kubectl apply -f k8s/rbac/rbac.yaml` no i9.

### Roteador

Nada a liberar. O Steam Link (dono e amigos) passa pelo relay da Valve
(Steam Datagram Relay) quando nao ha conexao direta: testado no 4G em
2026-12-04 sem nenhuma porta aberta. Moonlight e so para a rede de casa. **Nao** abrir as portas do Sunshine (47984-48010) na internet:
e um desktop com a conta Steam logada.

## Como entrar

- Desktop web (so LAN): `http://192.168.15.14:8083/`
- Sunshine admin (so LAN): `https://192.168.15.14:47990/` (usuario `admin`, senha no Secret)
- Moonlight (celular): adicionar host `192.168.15.14`, parear com o PIN no Sunshine admin.

## Como convidar (Remote Play Together)

1. Dono: painel → 🎮 Jogar → app **Steam Link** (mesma conta Steam do servidor).
2. No Steam Link: botao *Steam* (topo, centro) ou botao central do controle →
   **Convidar para jogar** → escolha o amigo (lista so amigos online).
3. Amigo: conta Steam gratis + app Steam Link + amizade com o dono na Steam;
   aceita o convite. Nao precisa ter o jogo.
4. Convite por link (sem conta Steam): ainda nao apareceu nos testes, ver
   "Registro de testes".

## Troubleshooting

- **"CSRF Protection Error" na web UI do Sunshine** (ex.: ao digitar o PIN): o
  Sunshine 2026.x so aceita origem localhost por padrao. O `75-steam-host-gpu.sh`
  grava `csrf_allowed_origins = https://192.168.15.14:47990` no sunshine.conf.
  Se o IP do i9 mudar, ajuste (env `STEAM_HOST_LAN_IP`).

- **GPU sumiu (`nvidia-smi`: "Unable to determine the device handle ... Unknown Error",
  pod com "failed to get device handle from UUID")**: a GTX 1660 caiu do barramento
  (Xid 79, `journalctl -k | grep Xid`). Problema de hardware recorrente, anterior a
  este projeto (ver `docs/operacao/gpu-d3cold-note.md`); so volta com reboot. Mitigacao
  instalada em 2026-12-01: `/etc/udev/rules.d/80-nvidia-no-d3cold.rules`
  (`power/control=on`, `d3cold_allowed=0`).
  - 2026-12-09 12:23:54: caiu de novo **com a regra ativa** (idle, P8, nada antes no
    log), 6 s antes de clicarem Jogar. 4a queda (29/11, 30/11, 01/12, 09/12): aponta
    para hardware (encaixe/slot PCIe, cabo de energia da placa, fonte, BIOS).
  - Efeito no k8s: kubelet recusa o pod (`UnexpectedAdmissionError`, "GPU is lost")
    e o ReplicaSet recria sem parar: **4526 pods Failed** em ~12 min. Limpeza:
    `kubectl -n steam-host-01 delete pods --field-selector=status.phase=Failed`.
  - O painel agora detecta isso (pod recusado com "GPU" na mensagem): escala para 0
    e mostra "A placa de video do PC travou" ate o PC reiniciar.
  - **Alerta geral (2026-12-09):** o `agent/agent.py` do i9 manda `gpu_ok` no
    `/api/register` (procura "fallen off the bus" no `journalctl -k -b`; nao chama o
    nvidia-smi, que pode travar). Com `gpu_ok=false` o painel fica com fundo vermelho
    e faixa "A placa de video do PC travou" para todos, e o Jogar nao sobe o pod.
  - **Desligar travado:** com a GPU caida o desligamento termina limpo (sync e
    journal encerrados no log), mas a placa-mae trava no corte de energia (cooler e
    LEDs ligados, nem Caps Lock responde). Receita empirica do dono: 2 WoL com ~1 min
    de intervalo fazem ele apagar, o 3o liga. O painel grava `desligou_travado` ao
    desligar com a GPU caida, e o proximo "Ligar PC" (ou "Jogar") manda WoL a cada
    60 s ate o PC responder ao ping, no maximo 4 (~6 min), numa thread do painel
    (retoma se o wol-panel reiniciar no meio). Admin tem "Ligar (modo placa
    travada)" para quando o PC travou sozinho, sem passar pelo Desligar do painel.
  - `/api/register` agora so atualiza os campos do agente. Antes sobrescrevia o
    `state.json` inteiro a cada minuto e apagava o `play_pending` do Jogar logo que
    o PC ligava.

- **Xorg do container nao sobe ("failed to acquire modesetting permission")**:
  o Xorg do pod tentou usar o driver `nvidia`. Conferir no pod:
  `grep -E "LoadModule|NVIDIA" /var/log/Xorg.55.log` deve mostrar so `dummy`.
  Se nao, o `75-steam-host-gpu.sh` nao rodou (ver log do pod: `[steam-host-gpu]`).
  **Nao** parar o gdm: ele e o dono da GPU.
- **Jogo lento / renderizando na CPU**: faltou `steam-vgl %command%` nas opcoes de
  inicializacao. Testar no pod:
  `su default -c 'DISPLAY=:55 vglrun glxinfo -B | grep renderer'` -> GTX 1660.
- **Sunshine em encoder de software**: `grep -E "Screencasting|Found .* encoder"
  /home/default/.config/sunshine/sunshine.log` deve mostrar `X11` e `h264_nvenc`.
- **Pod Pending com `Insufficient nvidia.com/gpu`**: outra instancia/pod ja tem a GPU.
- **PVC Pending**: a pasta `/var/lib/rancher/steam-host-01` precisa existir
  (`sudo mkdir -p ... && sudo chown 1000:1000 ...`).
- **Flatpak quebrado depois de atualizar a imagem**: desligar, apagar
  `/var/lib/rancher/steam-host-01/.local/share/flatpak`, ligar de novo.

## steam-host-helper (vigia do Big Picture + QR de login)

**Steam que nao abriu (desde 2026-12-18).** O `start-dumb-udev.sh` da imagem
reinicia o Xorg uma vez quando os controles virtuais do Sunshine aparecem
(normalmente 8-10 s apos o start, antes da Steam). Se cai depois de a Steam
comecar a abrir (~18 s, visto em 14/12 12:16 e 18/12 22:27), a Steam morre junto
e o autostart nao roda de novo: pod Ready, painel em "ligando", sem Steam. O
helper, nos primeiros 10 min do pod, abre a Steam com o comando do
`~/.config/autostart/Steam.desktop` se ela estiver ausente por 60 s com o X de pe
(no maximo 2 vezes; log `~/.cache/log/steam-helper-start.log` e no stdout do
container). Correcao manual: `kubectl -n steam-host-0N exec <pod> -c steam-headless
-- supervisorctl -c /etc/supervisord.conf start steam`.

`base/steam-host-helper.py`, no ConfigMap `steam-host-gpu`; o `75-steam-host-gpu.sh`
cria o programa no supervisor (usuario `default`, log no `kubectl logs`).

- **Vigia:** se o Big Picture esta na frente com a tela "iniciando jogo" (>= 90%
  preto, 2 leituras seguidas a cada 2 s) e existe janela de jogo (processo com
  `SteamAppId` > 0), minimiza o Big Picture e ativa o jogo. Medido em 2026-12-10:
  Big Picture na biblioteca = 4,8% preto (nao mexe); preso por cima do jogo = 98,8%.
  Acontece quando o Steam Link conecta (ou abre o atalho do jogo) com o jogo ja aberto.
- **HTTP** em `192.168.15.14:8084` (so o IP da LAN), header `X-Token` =
  `HELPER_TOKEN` do Secret (sem token o HTTP nem sobe):
  - `/status`: `{"steam", "login", "login_titulo", "jogo", "bp_na_frente"}`.
    `steam` = processo `steamwebhelper` de pe; `false` = Steam ainda baixando ou
    atualizando (o card mostra "abrindo a Steam" em vez de "pronto").
    Janela de login (conferido em 2026-12-10): titulo `Sign in to Steam`, 799x502,
    com o QR a direita.
  - `/login.png`: captura **so da janela de login da Steam**; 404 se nao ha login
    pendente (a tela da sessao logada nunca sai por aqui).
- Painel: card mostra "Aberto agora: <jogo>"; com login pendente mostra o QR (so
  admin) atualizando a cada 5 s. Login pelo app Steam do celular (Steam Guard →
  Ler codigo QR): a senha nao passa pelo painel nem pelo Git.
- Token no painel: `STEAM_HELPER_TOKEN` no `site/.env` do RPi (mesmo valor em
  todos os `steam-host-secrets`).

## Jogo aberto e jogadores (sidecar `steam-logs`)

A Steam e o Sunshine gravam os eventos que interessam **so em arquivo** no PVC;
o stdout do container principal (que vai pro Loki) so tem supervisor, init e o
helper. O sidecar `steam-logs` (`base/steam-log-tail.sh`, busybox, PVC montado
somente leitura, usuario 1000) segue esses arquivos e repete no proprio stdout
so as linhas de evento, com a origem na frente. Comeca do fim de cada arquivo
(nao reenvia nada antigo a cada start), espera arquivo que ainda nao existe e
segue a rotacao da Steam (`streaming_log.txt` -> `.previous.txt`).

| Origem | Arquivo (no `/home/default` do pod) | Linhas repassadas |
|---|---|---|
| `[steam-log]` | (o proprio sidecar) | `iniciado` = pod novo: zera jogo e jogadores |
| `[console]` | `.steam/steam/logs/console_log.txt` | `Game process added : AppID N` / `Game process removed: AppID N`; `Client version: N` (a Steam abriu de novo: zera tudo); `!! Steam controller device opened for index K.` / `Controller K disconnected` |
| `[streaming]` | `.steam/steam/logs/streaming_log.txt` | `Streaming started to <dispositivo ou nome do convidado> at ...`; `Clearing capture only gameID` / `Setting capture only gameID to N`; `Game: <nome> (<appid>)` |
| `[sunshine]` | `.cache/log/sunshine.log` | `CLIENT CONNECTED` / `CLIENT DISCONNECTED` (Moonlight); `Configuration UI available` (Sunshine abriu) |
| `[appmanifest]` | `steamapps/appmanifest_N.acf` (home e `/mnt/games`) | `N "<nome do jogo>"`, emitido logo apos o `Game process added` |
| `[conta]` | `.steam/steam/config/loginusers.vdf` (lido a cada 30 s) | `"<PersonaName>"` da conta logada (a com `MostRecent` 1 ou o `timestamp` maior), no inicio do sidecar e quando muda. So o nome publico: login (`AccountName`) e SteamID nao saem do PVC |

Exemplo (nomes ficticios):

```
[steam-log] iniciado: pod novo, estado de jogo e jogadores zerado
[conta] "Jogador Exemplo"
[console] [2026-12-12 15:29:28] Game process added : AppID 416600 "steam-vgl ..."
[appmanifest] 416600 "Full Metal Furies"
[streaming] [2026-12-12 15:31:41][161.6] Clearing capture only gameID
[streaming] [2026-12-12 15:31:43][163.2] Streaming started to Celular Exemplo Android 17 at 192.168.15.50:49897, ...
[console] [2026-12-12 15:31:44] !! Steam controller device opened for index 0.
[streaming] [2026-12-12 15:40:00][700.1] Setting capture only gameID to 416600
[streaming] [2026-12-12 15:40:12][712.3] Streaming started to AmigoExemplo at 0.0.0.0:0, ...
[console] [2026-12-12 15:40:13] !! Steam controller device opened for index 1.
[console] [2026-12-12 15:52:09] Controller 1 disconnected
```

O que os logs da Steam (cliente 1794536281) permitem, visto nos arquivos de
2026-12-01 a 12-12:

- **Jogo aberto/fechado**: confiavel (`Game process added/removed`). Pod morto
  com o jogo aberto nao gera `removed` (31 added x 19 removed no periodo): por
  isso o estado zera no `[steam-log] iniciado` e no `Client version`.
- **Sessao do Steam Link (host)**: `Streaming started to <dispositivo>` precedida
  de `Clearing capture only gameID`. O log so tem o aparelho; quem joga e a conta
  logada no host, entao exporter e painel mostram o `[conta]` (sem ele, o aparelho).
- **Convidado do Remote Play Together**: `Streaming started to <nome Steam do
  convidado>` precedida de `Setting capture only gameID to <appid>`. Visto uma
  vez so (2026-12-10, 1 convidado).
- **Fim de cada sessao**: nao ha linha com o nome. `SessionStats` e `Encoding
  complete` aparecem a cada troca de modo de video (nao servem). O que fecha por
  cliente e o controle virtual: cada sessao abre um (`opened for index K`, ~1 s
  depois do `Streaming started`) e o fim e `Controller K disconnected`.
  Limite: um controle fisico no celular pode abrir um indice extra; esse indice
  fica sem dono e e ignorado.
- **SteamID -> nome sem API**: o `userdata/<id>/config/localconfig.vdf` tem o
  bloco `friends` (accountid -> `name`), mas nao e preciso: o nome do convidado
  ja vem no `Streaming started to`. Nenhum SteamID e usado.

Mudar o `steam-log-tail.sh` muda o hash do ConfigMap gerado
(`steam-host-logs-<hash>`) e reinicia o pod no sync do ArgoCD: fazer o push com
os dois hosts desligados. As Applications nao tem `prune`, entao o ConfigMap
antigo fica `OutOfSync`; depois do sync, apagar o antigo nos dois namespaces
(`kubectl -n steam-host-0N delete cm steam-host-logs-<hash antigo>`).

Loki: `{namespace="steam-host-01", container="steam-logs"}`. Volume baixo
(dezenas de linhas por sessao). Validado em 2026-12-14 no pod real e, antes,
repetindo os logs reais do PVC num busybox local (127/127 linhas do console,
77/77 do streaming, inclusive com arquivo criado depois e rotacao).

### Metricas (game-exporter)

`monitoring/game-exporter/exporter.py`, fonte `steam` (entradas `steam-host-01`
e `steam-host-02` em `GAMES`). A cada 30 s: acha o pod atual do namespace
(`app=steam-host`) e le do Loki `{namespace, container="steam-logs", pod=<atual>}`
dos ultimos 7 dias (`STEAM_LOKI_WINDOW_HOURS`). Filtrar pelo pod ja zera tudo
quando o pod e recriado; dentro do pod zera no `Client version` (Steam reabriu).

| Metrica | Labels | Valor |
|---|---|---|
| `game_server_up` | `game` | 1 se o Deployment tem replicas > 0 |
| `game_players_online` | `game` | host + convidados + Moonlight |
| `game_detection_ok` | `game` | 0 se a API do k8s ou o Loki falharam |
| `steam_running_game` | `instance`, `appid`, `game` | 1 por jogo aberto (some quando fecha) |
| `steam_player_online` | `instance`, `player`, `tipo` | 1 por jogador; `tipo` = `host` (conta logada no host; sem o `[conta]`, o dispositivo do Steam Link), `convidado` (nome Steam no Remote Play Together) ou `moonlight` |

Deteccao falhou: `game_detection_ok=0` e as outras ficam com o ultimo valor
(nunca um zero falso). Host desligado: tudo zera, `ok=1`.

O ServiceMonitor `game-exporter` usa `honorLabels: true`: sem isso o Prometheus
troca o `instance` dessas metricas pelo do alvo (`10.244.x.x:9109`) e guarda o
`steam-host-01` em `exported_instance` (as `game_*` nao tem `instance` e seguem
iguais).

Grafana: dashboard "Homelab — Jogos & Servidores" (`monitoring/dashboards/homelab-jogos.yaml`),
paineis "Steam — jogo aberto agora", "quem está jogando agora" e as linhas do tempo.

Aplicar depois de mudar o exporter:

```bash
kubectl create configmap game-exporter-code --from-file=exporter.py=monitoring/game-exporter/exporter.py \
  -n monitoring --dry-run=client -o yaml | kubectl apply -f -
kubectl -n monitoring rollout restart deploy/game-exporter
kubectl apply -f monitoring/dashboards/homelab-jogos.yaml
```

### Painel (card do host Steam)

`site/app.py`: `steam-host-01/02` com `fonte_players: 'steam'`. A cada refresh
do card (30 s), com o host ligado, `get_steam_estado()` lista o pod atual
(Role `game-scaler` ja da list pods) e le do Loki (`LOKI_URL`, NodePort 31100)
as linhas do sidecar desse pod; `steam_estado_de()` e a mesma logica do
exporter (mudou la, muda aqui). Nao precisa de `pods/log`.

- **🎮 Jogando agora: <jogo>** (nome do appmanifest). Reserva: o titulo da
  janela do jogo dado pelo helper (`/status`).
- **Online agora:** `📱 <conta do host>` (Steam Link; sem o `[conta]`, o aparelho), `👥 <nome Steam>`
  (convidado do Remote Play Together; sem nome -> `Convidado N`), `🌙 Moonlight`.
- Ninguem conectado: "Ninguém conectado agora."; Loki ou API fora: "Não deu
  para ler quem está jogando (logs indisponíveis)".
- Sobrevive a reinicio do painel (nada fica em memoria; tudo vem do Loki).

Aplicar no RPi: `git pull` + `sudo systemctl restart wol-panel` (sem variavel
nova no `.env`; `STEAM_LOKI_WINDOW_HOURS` opcional, padrao 168).

## Varias instancias

`steam-host-02` (2026-12-10): segunda conta Steam do André, sem jogo fixo
(`STEAM_ARGS` da base). PV em `/var/lib/rancher/steam-host-02` (criar a pasta com
sudo antes do primeiro start: PV `local` nao cria). Secret criado a mao igual ao
01 (`SUNSHINE_PASS`, `USER_PASSWORD`, `VNC_PASS`, `HELPER_TOKEN`). Application
`k8s/argocd-apps/steam-host-02-app.yaml` aplicada com `kubectl apply`.
RBAC do painel em `k8s/rbac/rbac.yaml`.

Primeiro start com PVC vazio: o `/usr/games/steam` do Debian pergunta
"Install / Cancel" (`zenity --default-cancel`: um Enter **cancela** e a Steam
fecha). O `75-steam-host-gpu.sh` poe um `zenity` em `/usr/local/bin` que responde
"Install" so para essa pergunta. No 02 a instalacao levou ~5 min (3,1 GB em
`~/.steam`) e parou na janela de login com o QR.

**Um host Steam ligado por vez**, garantido pelo painel (`outro_stream_ligado`):
o card do outro mostra "🔒 <nome> está ligado". Nova instancia = nova pasta em
`overlays/` (namespace, PV, path, nome) + Application + Secret + RBAC + entrada
em `GAMES` no `site/app.py`.

Host para amigo (conta Steam dele): nao feito. Antes precisa isolar o pod
(hoje privileged + hostNetwork + /dev/input do host: quem controla o desktop
esta perto de root no i9) e um login por pessoa (convite do launchpad).

Limites para rodar duas **ao mesmo tempo** (nao feito):

1. **GPU**: o device plugin anuncia 1 GPU; o segundo pod fica Pending. Opcao:
   *time-slicing* no device plugin (`config.sharing.timeSlicing.resources[].replicas: N`)
   anuncia N "GPUs" virtuais na mesma placa (sem isolamento de memoria; a
   1660 Super tem 6 GB e 1 sessao de encode NVENC por processo e limite de
   sessoes simultaneas do driver). Alternativa: MPS (so compute, nao ajuda em render).
   Como o pod e privileged, a "reserva" e so contabil.
2. **Rede**: com hostNetwork as portas fixas da Steam (27036 etc.) colidem.
   Solucao: dar a cada pod um IP proprio na LAN (Multus + macvlan) e tirar o
   hostNetwork. Ate la: uma instancia ligada por vez.

### Plano para ligar os dois juntos (combinado em 2026-12-14, PENDENTE)

Medido com o 01 sozinho (coletor de GPU, `docs/gpu-metricas.md`):

| Situacao | GPU | VRAM | Potencia | NVENC |
|---|---|---|---|---|
| FMF aberto, ninguem conectado | 20-30 % em P8 (clock minimo) | ~480 MB (420 MB do pod) | 12 W | 0 sessoes |
| Fart Together + Steam Link 1080p (celular) | 13 % em P2 | ~790 MB (705 MB do pod) | 43 W | 1 sessao, 2 % |

A GPU nao e o gargalo para dois jogos leves. O que segura sao a contabilidade
do device plugin, as portas do hostNetwork e o /dev/input compartilhado.
Ocupado no host pelo 01 hoje: display `:55`, noVNC 8083, helper 8084, x11vnc
5900, Sunshine 47984/47989/47990/48010 (+ UDP 47998-48000 no stream), Steam
27036 tcp/udp e 57343.

1. **Medir mais:** um jogo 3D e uma sessao de Remote Play Together (2 encodes)
   no 01 sozinho.
2. **Teste barato** (a trava do painel continua):
   - device plugin com time-slicing `replicas: 2` (Application
     `nvidia-device-plugin`; so o pod do plugin reinicia);
   - overlay do 02 com display e portas proprias: `DISPLAY=:56`,
     `PORT_NOVNC_WEB`, `STEAM_HELPER_PORT`, porta do x11vnc (ConfigMap
     `steam-host-x11vnc`), base de portas do Sunshine (`port` no
     `sunshine.conf`); painel e roteador apontando para as portas novas;
   - ligar os dois, Steam Link em cada conta (em casa e pela internet) e
     conferir se o controle de um nao aparece no jogo do outro.
3. **Se as portas fixas da Steam** (27036, 57343; nao configuraveis) derrubarem
   o streaming do segundo: Multus + macvlan (IP proprio por pod, sem
   hostNetwork).
4. So depois de passar: tirar a trava `outro_stream_ligado` do painel.

## Registro de testes

### 2026-12-03 (Fase 2, celular S25 FE no Wi-Fi de casa)

| Item | Resultado |
|---|---|
| gdm + monitor fisico do i9 junto com o pod | ok |
| Pareamento Moonlight (IP manual) | ok, depois do fix de CSRF. No mesmo celular, abrir o PIN em **tela dividida**: se o Moonlight vai pro fundo, o Android corta a conexao e o pareamento nao conclui |
| FMF abre pelo Moonlight renderizando na GTX 1660 | ok com `steam-vgl %command%` (`vglrun %command%` fechava em 1s) |
| Overlay da Steam / dialogo do Remote Play Together | ok depois do fix do `LD_PRELOAD` |
| Convite RPT para amigo | pendente: nenhum amigo online. A opcao de link para qualquer pessoa nao apareceu no dialogo |
| Steam Link com a **propria** conta na LAN | nao e RPT: vira Remote Play normal, abre o Big Picture (tela preta aqui) e disputa a tela com o Moonlight. Sair com `steam steam://close/bigpicture` |

### 2026-12-04 (Steam Link pela internet)

| Item | Resultado |
|---|---|
| Steam Link (app Android, conta do André) no **4G**, sem VPN nem porta aberta | ok. A Valve faz a ponte; encoder `NVENC HEVC` na GTX 1660, 1920x1080, decoder de hardware no celular |
| Big Picture | renderiza normal (a tela preta de 2026-12-03 nao se repetiu) |

Decisao: o fluxo principal passa a ser **painel -> Steam Link** (de qualquer lugar).
Moonlight fica opcional, so em casa. Nao abrir portas no roteador.

Pendente: testar RPT com outra conta (de preferencia no 4G), fluidez dos dois
lados e o link de convidado. Conta Steam atual e a pessoal do André; ele vai
recuperar outra conta para o servidor.


### 2026-12-09 (botao Jogar + jogo abrindo sozinho)

| Item | Resultado |
|---|---|
| 12:24, Jogar pelo painel | falhou: GPU caiu (Xid 79) 6 s antes; 4526 pods Failed. Ver Troubleshooting |
| 20:3x, Jogar pelo painel (PC ja ligado) | ok, pod Ready em ~2 min, FMF abre sozinho na NVIDIA |
| Steam Link conectando com o jogo ja aberto | Big Picture abre **por cima**, preso em "iniciando jogo" (logo girando + ABORT GAME), so a musica do jogo. Contorno: minimizar o Big Picture e ativar a janela do FMF (`xdotool windowminimize` / `windowactivate`) |
| `wmctrl -b add,fullscreen` na janela do FMF | nao serve: o jogo nao reescala, fica no canto. Tela cheia so pelo Options do jogo |
| Fechar e abrir o jogo de novo, e Steam Link no **3G** | ok, fluido |

Pendente: resolver o Big Picture por cima (trazer o jogo para frente sozinho, ou
nao abrir o jogo no boot e dar Play pelo Big Picture); teste com amigos (RPT).


### 2026-12-10 (steam-host-02, host novo)

| Item | Resultado |
|---|---|
| Primeiro start do 02 (PVC vazio) | parou na pergunta "Install / Cancel" do instalador Debian; Enter = Cancel e a Steam fechou. Corrigido com o `zenity` que responde sozinho |
| Segundo start (com a correcao) | instalou sozinho, ~5 min ate a janela `Sign in to Steam` |
| `/status` e `/login.png` do helper, chamados do RPi com o token | ok; captura so da janela de login, com o QR. Sem token: 403 |

Pendente: login de verdade pelo QR (conta 2 do André) e teste com amigos (RPT).


### 2026-12-14 (sidecar steam-logs)

| Item | Resultado |
|---|---|
| Sidecar com os logs reais do PVC (busybox 1.36 local) | ok: todas as linhas de evento, nada antigo reenviado, rotacao e arquivo criado depois ok |
| Apply do Deployment com o sidecar (01 e 02) | **incidente**: apliquei sem `spec.replicas` para "nao mexer"; a anotacao last-applied do ArgoCD tinha `replicas: 0`, o campo foi apagado e voltou ao default 1. Os dois hosts subiram; escalados a 0 em ~15 s (o 02 nem foi agendado; no 01 a Steam chegou a abrir). Aplicar Deployment de jogo a mao sempre com o `replicas` ao vivo |
| Loki com o pod real | ok: stream `container="steam-logs"`, labels `namespace`, `instance`, `pod`; linhas `[steam-log]`, `[sunshine]`, `[console] Client version` |
| Teste ao vivo (steam-host-01 ligado pelo `scale`, FMF abrindo sozinho) | ok: pod 2/2 em 21 s (o sidecar nao atrasa o Ready); `[appmanifest] 416600 "Full Metal Furies"` 26 s depois do `Client version`; exporter `steam_running_game{instance="steam-host-01",appid="416600",game="Full Metal Furies"} 1` e `game_server_up 1`, `game_players_online 0` |
| Prometheus | o `instance` chegava como `exported_instance` (alvo sobrescrevia); corrigido com `honorLabels: true` no ServiceMonitor |
| Jogadores ao vivo (Steam Link do celular) | ok: o celular aparece como host (`📱 <modelo do celular>`) no exporter; 3 reconexoes seguidas pareadas certo (1 jogador, nao 3); troca FMF -> Fart Together (jogo instalado depois, appmanifest achado) detectada. Mesmo caminho do painel conferido com o token da SA `panel-controller` + Loki NodePort. Convidado do Remote Play Together: ainda sem teste ao vivo |
| GPU com o FMF aberto (sem stream) | 29 % de uso, ~500 MB de VRAM (318 MB do jogo), 12 W, P8; por consumidor: `steam-host-01` ~400 MB, host (Xorg + gnome-shell) 62 MB |

