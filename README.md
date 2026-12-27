# Ponte Legislativa

Monitor contínuo das matérias em tramitação em quatro casas legislativas:

| Casa | Fonte consultada |
|---|---|
| Câmara dos Deputados | API de Dados Abertos v2 — `dadosabertos.camara.leg.br` |
| Senado Federal | API de Dados Abertos (serviço novo `/processo`) — `legis.senado.leg.br` |
| Câmara Municipal de Manaus | SAPL — `sapl.cmm.am.gov.br` |
| Assembleia Legislativa do Amazonas | SAPL — `sapl.al.am.leg.br` |

Acompanha também as edições do **Diário Oficial do Município de Manaus** (`dom.manaus.am.gov.br`).

A cada rodada, a ponte busca as matérias que tramitaram desde a última consulta bem-sucedida e grava tudo em `dados/ponte.db` (SQLite). Cada matéria nova e cada mudança de situação ou tramitação viram um **evento**. A ponte então gera:

- `saida/painel.html`: painel com busca, filtro por casa, destaques por palavra-chave e os últimos eventos;
- `saida/materias.csv`: planilha separada por `;`, que abre direto no Excel;
- `saida/novidades.json`: só o que mudou na última rodada.

Usa apenas Python 3.9+ e nenhuma biblioteca externa.

## Uso

```bash
python3 ponte.py                     # uma rodada
python3 ponte.py --loop 60           # roda sem parar, a cada 60 minutos
python3 ponte.py --fontes cmm aleam  # só algumas casas (camara, senado, cmm, aleam, dom)
python3 ponte.py --painel            # só regenera o painel a partir do banco
```

## Mantendo a ponte sempre ligada

**Opção 1: GitHub Actions (recomendada, gratuita e sem servidor).** Suba esta pasta para um repositório no GitHub. O workflow `.github/workflows/ponte.yml` roda de hora em hora, faz o commit do banco e do painel atualizados e pode ser acionado manualmente em *Actions → Ponte Legislativa → Run workflow*. Em repositório privado, o painel fica visível só para você. Para abrir o painel no navegador, ative o GitHub Pages apontando para a branch principal e acesse `/saida/painel.html`.

**Servidor no Brasil (necessário para Câmara, Senado e ALEAM):** os sites dessas casas não respondem aos servidores do GitHub, que ficam no exterior. Siga o [GUIA-SERVIDOR.md](GUIA-SERVIDOR.md) para instalar um servidor em São Paulo; o GitHub continua agendando e guardando tudo.

**Opção 2: servidor ou computador próprio (cron).**
```
17 * * * * cd /caminho/ponte-legislativa && python3 ponte.py >> dados/ponte.log 2>&1
```

## Configuração (`config.json`)

- `palavras_chave`: matérias cuja ementa, identificação ou autoria contenha algum desses termos aparecem destacadas.
- `tipos`: siglas acompanhadas na Câmara e no Senado (PL, PLP, PEC, MPV, PDL…). Deixe `[]` para acompanhar todas.
- `uf_autor` (Câmara): use `"AM"` para acompanhar só proposições de autoria da bancada do Amazonas.
- `ativo`: `false` desliga uma casa.
- `janela_inicial_dias`: quantos dias para trás buscar na primeira execução.
- `max_materias_por_execucao`: teto de segurança por rodada.

## Avisos (opcional)

Defina a variável `PONTE_WEBHOOK` com uma URL (no GitHub: *Settings → Secrets → Actions*). A cada rodada com novidades, a ponte envia por POST um JSON com a lista de mudanças. Isso serve para integrar com Make, Zapier, n8n, Google Apps Script, Slack ou Teams.

## Observações técnicas

- **Certificado da CMM:** o servidor da Câmara Municipal de Manaus envia o certificado HTTPS sem o certificado intermediário (Sectigo DV R36), e por isso clientes Linux recusam a conexão. A ponte resolve isso sozinha, como fazem os navegadores: lê o endereço do intermediário dentro do próprio certificado, baixa-o e guarda em `dados/certs/`. A verificação de segurança continua ativa, e o intermediário só é aceito se encadear até uma autoridade raiz confiável.
- Se uma casa estiver fora do ar, as outras seguem normalmente. O erro aparece no cartão da casa no painel, e a próxima rodada retoma a partir da última consulta bem-sucedida, sem perder nada.
- A API antiga do Senado (`/materia/...`) foi descontinuada. A ponte já usa o serviço substituto `/processo`.
- **Diário Oficial de Manaus (DOM):** não há API; a ponte lê a lista pública de edições e registra data, número e link do PDF. Ela **não lê o conteúdo dos PDFs**, então as palavras-chave só valem para o título da edição. O acesso é por HTTP simples (sem criptografia). Se o formato da página mudar, o erro aparece no cartão do DOM em vez de parecer que nada foi publicado.
- Testes do DOM: `python3 -m unittest discover -s testes`.
