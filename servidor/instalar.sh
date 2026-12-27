#!/usr/bin/env bash
# Instala a Ponte Legislativa num servidor Ubuntu no Brasil, como "runner" do GitHub.
# O GitHub continua agendando de hora em hora; as consultas passam a sair deste servidor.
#
# Uso (no servidor, como usuário com sudo):
#   (cole o bloco do GUIA-SERVIDOR.md no terminal do servidor; ele cria este arquivo)
#   bash instalar.sh CODIGO_DE_REGISTRO
set -euo pipefail

REPO_URL="https://github.com/drdalisonnetoadv-debug/ponte-legislativa"
TOKEN="${1:-}"
NOME="${2:-ponte-sp}"
ROTULO="ponte-brasil"
USUARIO="ponte"
DIR="/home/$USUARIO/runner"

if [[ -z "$TOKEN" ]]; then
  echo "Informe o código de registro: bash instalar.sh CODIGO"
  echo "Ele aparece em: $REPO_URL/settings/actions/runners/new (linha que começa com ./config.sh ... --token XXXX)"
  exit 1
fi

echo "==> Atualizando o sistema e instalando dependências"
sudo apt-get update -y
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y python3 git curl tar ca-certificates
sudo timedatectl set-timezone America/Manaus || true

echo "==> Criando usuário de serviço '$USUARIO'"
id "$USUARIO" >/dev/null 2>&1 || sudo useradd -m -s /bin/bash "$USUARIO"

case "$(uname -m)" in
  x86_64)  ARQ="x64" ;;
  aarch64) ARQ="arm64" ;;
  *) echo "Arquitetura não suportada: $(uname -m)"; exit 1 ;;
esac

echo "==> Baixando a versão mais recente do runner do GitHub ($ARQ)"
VER=$(curl -fsSLI -o /dev/null -w '%{url_effective}' https://github.com/actions/runner/releases/latest | sed 's|.*/tag/v||')
if ! [[ "$VER" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
  echo "Não consegui descobrir a versão do runner (resposta: '$VER'). Verifique a internet do servidor."; exit 1
fi
echo "    versão $VER"
sudo -u "$USUARIO" mkdir -p "$DIR"
curl -fsSL -o /tmp/runner.tgz \
  "https://github.com/actions/runner/releases/download/v${VER}/actions-runner-linux-${ARQ}-${VER}.tar.gz"
sudo tar xzf /tmp/runner.tgz -C "$DIR"
sudo chown -R "$USUARIO:$USUARIO" "$DIR"
sudo "$DIR/bin/installdependencies.sh" >/dev/null

echo "==> Registrando o runner no repositório"
sudo -u "$USUARIO" bash -c "cd '$DIR' && ./config.sh --unattended --replace \
  --url '$REPO_URL' --token '$TOKEN' --name '$NOME' --labels '$ROTULO' --work _work"

echo "==> Instalando como serviço (liga sozinho quando o servidor reinicia)"
cd "$DIR"
sudo ./svc.sh install "$USUARIO"
sudo ./svc.sh start

echo "==> Teste rápido de acesso às quatro casas e ao Diário Oficial de Manaus"
for u in https://dadosabertos.camara.leg.br/api/v2/referencias/proposicoes/siglaTipo \
         https://legis.senado.leg.br/dadosabertos/processo/siglas \
         https://sapl.al.am.leg.br/api/ \
         https://sapl.cmm.am.gov.br/api/ \
         http://dom.manaus.am.gov.br/diario-oficial-de-manaus; do
  c=$(curl -s -o /dev/null -m 30 -w "%{http_code}" "$u" || true)
  echo "   $c  $u"
done
echo
echo "Pronto. O runner '$NOME' deve aparecer como 'Idle' em $REPO_URL/settings/actions/runners"
echo "(o código 000 na CMM é normal aqui: o curl não completa a cadeia do certificado; a ponte completa)."
