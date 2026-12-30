# adv-planilhas

Sincroniza publicações do DJEN da OAB/SP 468.111, consulta o DataJud e interpreta
o teor com Ollama. A rotina roda diretamente numa VM Oracle Cloud no Brasil.
O GitHub pode guardar o código. O agendamento e a execução ficam na VM.

## Primeiro teste no Mac

O arquivo `.env` já seleciona a planilha, a conta de serviço e a chave pública
do DataJud. Para autenticar no Mac sem criar chave privada, habilite a API
IAM Service Account Credentials no projeto `adv-lucas` e conceda à sua conta
Google o papel **Service Account Token Creator**
(`roles/iam.serviceAccountTokenCreator`) na conta de serviço indicada no
`.env`. A planilha deve continuar compartilhada com essa conta de serviço
como **Editora**.

Com a [Google Cloud CLI instalada][gcloud], gere as credenciais locais com:

```bash
gcloud auth application-default login \
  --impersonate-service-account=adv-planilhas@adv-lucas.iam.gserviceaccount.com \
  --scopes=https://www.googleapis.com/auth/spreadsheets
```

O script detecta essas credenciais automaticamente se
`GOOGLE_APPLICATION_CREDENTIALS` estiver desconfigurada. Se já existir uma
chave emitida e autorizada pelo administrador, o script também aceita o
caminho dela em `GOOGLE_APPLICATION_CREDENTIALS`. Mantenha as credenciais
fora do repositório. O OIDC do GitHub no `.env` é específico do workflow.

Com Python 3.9 ou superior e o Ollama instalados, execute na raiz do projeto:

```bash
./rodar-local.sh
```

O comando testa o DJEN, prepara o ambiente Python, inicia o Ollama se
necessário, baixa o modelo se estiver ausente e sincroniza o Sheets.
O intervalo padrão é de sete dias. Para testar somente o acesso ao DJEN,
sem precisar de credenciais do Google:

```bash
./rodar-local.sh --testar-djen
```

Para verificar a deduplicação, execute duas vezes com as mesmas datas
(`--inicio AAAA-MM-DD --fim AAAA-MM-DD`) e preencha uma data final manual
entre as rodadas. A segunda deve preservar essa data e inserir zero
publicações repetidas. A coleta gera arquivos temporários novos a cada rodada.

## Implantação opcional na Oracle

## 1. Criar a VM na Oracle

1. No [Oracle Cloud Free Tier][oci-free], confira se a região principal da conta
   é **Brazil East (São Paulo)** ou **Brazil Southeast (Vinhedo)**. As VMs Always
   Free só são elegíveis na região principal. Confira a região antes de
   concluir o cadastro.
2. No Console OCI, abra **Compute → Instances → Create instance**. Escolha
   **Ubuntu 24.04 ARM64**, shape **VM.Standard.A1.Flex**, **2 OCPUs e 12 GB
   de RAM**, se estiver dentro da franquia disponível na conta. Confira o
   selo **Always Free-eligible** e o custo estimado antes de criar. Se aparecer
   **Out of host capacity**, a região está sem capacidade gratuita para essa
   configuração naquele momento.
3. Escolha uma VCN com **sub-rede pública**, rota para o **Internet Gateway**
   e atribua um **IPv4 público**. No grupo de segurança, restrinja o SSH
   (TCP 22) ao seu IP público quando possível. A VM precisa de HTTPS de saída.
   O Ollama escuta localmente, então a porta 11434 pode ficar fechada na rede.
4. Envie **só a chave pública SSH** à Oracle. Quando a instância estiver em
   execução, use o IP público e a chave privada correspondente para entrar.

```bash
ssh -i ~/.ssh/CHAVE_DA_ORACLE ubuntu@IP_PUBLICO_DA_VM
```

[Criação da instância e opções de rede][oci-create] · [Acesso SSH à VM][oci-ssh]

## 2. Testar o DJEN antes de configurar o Google

Na VM, instale as ferramentas básicas e crie a pasta do projeto:

```bash
sudo apt-get update
sudo apt-get install -y ca-certificates curl python3 python3-venv tzdata
sudo install -d -o ubuntu -g ubuntu -m 0750 /opt/adv-planilhas
```

No computador que já tem o repositório, depois de commitar os arquivos desta
migração, copie o código. O `git archive` envia apenas arquivos do commit.
A VM pode executar o código transferido mesmo com o Mac desligado.

```bash
git archive HEAD | ssh -i ~/.ssh/CHAVE_DA_ORACLE ubuntu@IP_PUBLICO_DA_VM \
  'tar -xf - -C /opt/adv-planilhas'
```

De volta na VM, rode **somente o teste do DJEN**. Use, de preferência, o
intervalo das publicações que o Tales já conferiu.

```bash
cd /opt/adv-planilhas
python3 consultar_djen.py --testar-djen
# Opcional: acrescentar --inicio AAAA-MM-DD --fim AAAA-MM-DD
```

O resultado esperado é `DJEN respondeu com JSON válido`. Zero publicações
valida a conectividade. Para validar a busca, use um intervalo com pelo
menos uma publicação conhecida. Se a consulta retornar **403**, guarde o
diagnóstico e confirme o acesso autorizado com o CNJ antes de prosseguir.
Esse teste não escreve CSVs, não consulta o DataJud e não acessa a planilha.

## 3. Instalar o Ollama e preparar a planilha

Na VM, após o teste do DJEN, instale o Ollama conforme o [guia para Linux][ollama]
e baixe o mesmo modelo validado no Mac:

```bash
sudo systemctl enable --now ollama.service
ollama pull qwen3:4b-instruct
curl -fsS http://127.0.0.1:11434/api/tags

cd /opt/adv-planilhas
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
```

1. No Google Cloud, habilite a API do Google Sheets. Use a conta de serviço
   que já tem acesso de **Editora** à planilha ou compartilhe a planilha com
   uma conta dedicada. Crie uma chave JSON para essa conta se a política do
   projeto permitir. A credencial temporária `gha-creds-*.json` do GitHub não
   serve para esta VM. [Credenciais ADC fora do Google Cloud][google-adc]
2. Transfira o JSON para a VM via SCP, para o diretório pessoal de `ubuntu`.
   Use o comando abaixo na VM para instalar a credencial e o arquivo de
   configuração fora do repositório.

```bash
sudo install -d -o root -g ubuntu -m 0750 /etc/adv-planilhas
sudo install -o root -g ubuntu -m 0640 ~/google-sheets.json /etc/adv-planilhas/google-sheets.json
sudo install -o root -g root -m 0600 \
  deploy/systemd/adv-planilhas.env.example /etc/adv-planilhas/adv-planilhas.env
sudoedit /etc/adv-planilhas/adv-planilhas.env
```

Preencha `SPREADSHEET_ID` com o trecho entre `/d/` e `/edit` da URL da
planilha e `DATAJUD_API_KEY` com a [chave pública do DataJud][datajud], sem
o prefixo `APIKey`. Depois de verificar a cópia protegida, remova a cópia
temporária `~/google-sheets.json`. Mantenha o JSON fora do Git.

## 4. Rodar manualmente e só depois agendar

Desative o workflow antigo em **GitHub → Actions → Atualizar publicações DJEN**
se a remoção dele ainda não chegou à branch padrão. Use apenas a VM para escrever
na planilha.

```bash
cd /opt/adv-planilhas
sudo install -m 0644 deploy/systemd/adv-planilhas.service /etc/systemd/system/
sudo install -m 0644 deploy/systemd/adv-planilhas.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl start adv-planilhas.service
sudo journalctl -u adv-planilhas.service -n 60 --no-pager
```

O serviço usa os últimos sete dias. Confira as abas **Publicações**,
**Processos** e **Execuções**. Preencha uma data final manual e rode
`sudo systemctl start adv-planilhas.service` novamente. Confira na aba
**Execuções** que entraram zero publicações antigas duplicadas e que a data
manual continuou igual.

Quando o teste passar, ative o timer:

```bash
sudo systemctl enable --now adv-planilhas.timer
systemctl list-timers adv-planilhas.timer
```

O timer roda diariamente às **10h23 em America/Sao_Paulo** e recupera uma
execução perdida quando a VM volta a ficar online. Para pausar os próximos
agendamentos, use `sudo systemctl disable --now adv-planilhas.timer`.

## Dados da planilha

- **Publicações** mantém uma linha por ID do DJEN. As escritas automáticas
  param na coluna O. A coluna P, **Data final confirmada pelo Tales**, é
  manual. Use visualizações de filtro para ordenar durante a sincronização,
  pois a API atualiza os campos automáticos pelo número da linha.
- **Processos** atualiza por tribunal e número CNJ. Quando o DataJud falha,
  o robô registra a falha e mantém os dados da última consulta bem-sucedida.
  Fonte dos dados processuais: CNJ / DataJud.
- **Execuções** registra os totais e as falhas. Cada rodada tenta interpretar
  até cinco publicações pendentes, das mais antigas às mais novas. Uma rodada
  parcial pode devolver código de saída 1 mesmo após gravar dados úteis.
  Consulte a aba **Execuções** e o journal para verificar o motivo.

A Oracle pode recolher VMs Always Free classificadas como ociosas.
[Limites e regras do Always Free][oci-limits]

[oci-free]: https://www.oracle.com/cloud/free/
[oci-create]: https://docs.oracle.com/en-us/iaas/oracle-linux/oci/gs-create-instance.htm
[oci-ssh]: https://docs.oracle.com/en-us/iaas/Content/Compute/Tasks/connect-to-linux-instance.htm
[oci-limits]: https://docs.oracle.com/pt-br/iaas/Content/FreeTier/freetier_topic-Always_Free_Resources.htm
[ollama]: https://docs.ollama.com/linux
[google-adc]: https://docs.cloud.google.com/docs/authentication/set-up-adc-on-premises
[datajud]: https://datajud-wiki.cnj.jus.br/api-publica/acesso/

[gcloud]: https://docs.cloud.google.com/sdk/docs/install-sdk
