#!/usr/bin/env bash
# Cria (ou atualiza) a policy e o role do snapshot automático do Vault. O André roda UMA vez, em terminal interativo:
#   bash scripts/vault-snapshot-setup.sh
# - Pede o token com `read -s` e passa por stdin para o vault-0: não vai para argumento, log nem git.
# - Policy "vault-snapshot": só read em sys/storage/raft/snapshot (não lê segredos).
# - Role auth/kubernetes/role/vault-snapshot: só a SA vault/vault-snapshot, token de 5 min.
# Depois: kubectl apply -f k8s/backup/vault-snapshot.yaml e um job manual (ver o cabeçalho do manifest).
# Desfazer: vault delete auth/kubernetes/role/vault-snapshot && vault policy delete vault-snapshot
set -euo pipefail
[ -t 0 ] || { echo "precisa de terminal interativo"; exit 2; }
NODE=$(kubectl get nodes -o jsonpath='{.items[0].metadata.name}')
read -r -p "Cluster: node '$NODE'. Continuar? [s/N] " ok; [ "$ok" = s ] || exit 2

read -rs -p "Token do Vault (não aparece): " T; echo
[ -n "$T" ] || { echo "token vazio"; exit 2; }
printf '%s\n' "$T" | kubectl -n vault exec -i vault-0 -- sh -c '
  read -r VAULT_TOKEN; export VAULT_TOKEN
  set -e
  printf "%s\n" "path \"sys/storage/raft/snapshot\" { capabilities = [\"read\"] }" | vault policy write vault-snapshot -
  vault write auth/kubernetes/role/vault-snapshot \
    bound_service_account_names=vault-snapshot bound_service_account_namespaces=vault \
    policies=vault-snapshot ttl=5m >/dev/null
  echo "-- policy:"; vault policy read vault-snapshot
  echo "-- role:"; vault read -format=json auth/kubernetes/role/vault-snapshot | grep -E "bound_service_account_(names|namespaces)|\"policies\"|token_ttl" -A2 | grep -vE "^--$"
'
unset T
echo "✅ policy e role prontos. Próximo: kubectl apply -f k8s/backup/vault-snapshot.yaml"
