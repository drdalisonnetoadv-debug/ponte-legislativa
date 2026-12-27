# Colocando a ponte num servidor em São Paulo

Os sites da Câmara dos Deputados, do Senado e da ALEAM não respondem aos servidores do GitHub, que ficam nos Estados Unidos. A solução é um servidor pequeno no Brasil que executa as consultas. O GitHub continua agendando de hora em hora e guardando o banco e o painel; só a origem das consultas muda.

Tempo total: cerca de 20 minutos.

## Passo 1: criar o servidor (AWS Lightsail, São Paulo)

Escolhi o Lightsail porque tem preço fixo e um terminal que abre direto no navegador, sem precisar configurar chaves SSH.

1. Acesse https://lightsail.aws.amazon.com e entre (ou crie uma conta AWS).
2. Clique em **Create instance**.
3. Em **Instance location**, troque a região para **São Paulo (sa-east-1)**.
4. Plataforma **Linux/Unix**, depois **OS Only**, depois **Ubuntu 24.04 LTS**.
5. Em **Network type**, deixe **Dual-stack** (com IPv4). Não escolha "IPv6-only", porque alguns dos sites não têm IPv6.
6. Plano: o menor que tenha **1 GB de memória** (fica na faixa de US$ 5 a 7 por mês).
7. Dê o nome `ponte-sp` e clique em **Create instance**. Espere o status ficar **Running** (cerca de 1 minuto).

## Passo 2: pegar o código de registro no GitHub

1. Abra https://github.com/drdalisonnetoadv-debug/ponte-legislativa/settings/actions/runners/new
2. Selecione **Linux**.
3. Na seção **Configure**, há uma linha assim:
   `./config.sh --url https://github.com/... --token AXXXXXXXXXXXXXXXXXXXX`
   Copie **só o código depois de `--token`**. Ele vale por 1 hora; se expirar, recarregue a página para gerar outro.

Não execute os outros comandos dessa página: o script abaixo faz tudo.

## Passo 3: instalar

1. No Lightsail, clique no ícone de terminal (**Connect using SSH**) da instância `ponte-sp`. Abre uma tela preta no navegador.
2. Copie o bloco inteiro abaixo, cole no terminal (botão direito, Colar) e aperte Enter. Ele só cria o arquivo `instalar.sh`.

```bash
cat > instalar.sh <<'FIM_DO_SCRIPT'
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
FIM_DO_SCRIPT
```

3. Depois rode, trocando `SEU_CODIGO` pelo código do passo 2:

```bash
bash instalar.sh SEU_CODIGO
```

Leva de 2 a 5 minutos. No final aparece um teste com as quatro casas, e o esperado é **200** em Câmara, Senado e ALEAM.

## Passo 4: me avisar

Confira em https://github.com/drdalisonnetoadv-debug/ponte-legislativa/settings/actions/runners se o runner **ponte-sp** aparece como **Idle** (verde). Depois me avise: eu passo o agendamento para rodar nele e disparo a carga completa.

## Manutenção

- O serviço liga sozinho quando o servidor reinicia, e as atualizações do runner são automáticas.
- Para desligar a ponte de vez: apague a instância no Lightsail e remova o runner na página do passo 4.

**Alternativa gratuita:** a Oracle Cloud tem um plano "Always Free" com região em São Paulo. O mesmo script funciona lá, mas a criação do servidor e o acesso por SSH são mais trabalhosos, e no cadastro é preciso escolher São Paulo como região principal, que não pode ser trocada depois.
